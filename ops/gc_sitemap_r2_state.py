from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import hmac
import json
import os
import random
import socket
import subprocess
import time
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable
from urllib.parse import quote, urlsplit
from xml.sax.saxutils import escape

import httpx
import psycopg
from dotenv import dotenv_values

_S3_XML_NS = "{http://s3.amazonaws.com/doc/2006-03-01/}"
_DEFAULT_SHARDS = tuple(f"state/site_{digit}" for digit in "0123456789abcdef")
_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})


@dataclass(frozen=True, slots=True)
class ListedObject:
    key: str
    size: int
    last_modified: datetime


@dataclass(frozen=True, slots=True)
class ListObjectsPage:
    objects: tuple[ListedObject, ...]
    common_prefixes: tuple[str, ...]
    is_truncated: bool
    next_continuation_token: str | None


@dataclass(frozen=True, slots=True)
class DeleteBatchError:
    key: str
    code: str
    message: str


@dataclass(slots=True)
class ShardStats:
    prefix: str
    scanned_objects: int = 0
    scanned_bytes: int = 0
    kept_allowlisted_objects: int = 0
    kept_allowlisted_bytes: int = 0
    kept_recent_objects: int = 0
    kept_recent_bytes: int = 0
    candidate_orphan_objects: int = 0
    candidate_orphan_bytes: int = 0
    deleted_objects: int = 0
    deleted_bytes: int = 0
    delete_errors: int = 0
    sample_error_details: list[dict[str, str]] = field(default_factory=list)


def _aws_quote(value: str, *, safe: str = "-_.~") -> str:
    return quote(value, safe=safe)


def _canonical_query(params: Iterable[tuple[str, str]]) -> str:
    encoded = sorted(
        (_aws_quote(k), _aws_quote(v))
        for k, v in params
    )
    return "&".join(f"{k}={v}" for k, v in encoded)


def _parse_iso_timestamp(raw: str) -> datetime:
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _xml_text(parent: ET.Element, tag: str) -> str | None:
    node = parent.find(f"{_S3_XML_NS}{tag}")
    if node is None:
        node = parent.find(tag)
    if node is None or node.text is None:
        return None
    return node.text


def _xml_findall(parent: ET.Element, tag: str) -> list[ET.Element]:
    nodes = parent.findall(f"{_S3_XML_NS}{tag}")
    if not nodes:
        nodes = parent.findall(tag)
    return nodes


def parse_list_objects_v2_xml(payload: bytes) -> ListObjectsPage:
    root = ET.fromstring(payload)
    objects: list[ListedObject] = []
    for item in _xml_findall(root, "Contents"):
        key = _xml_text(item, "Key")
        size_raw = _xml_text(item, "Size")
        modified_raw = _xml_text(item, "LastModified")
        if key is None or size_raw is None or modified_raw is None:
            raise ValueError("Malformed ListObjectsV2 Contents element.")
        objects.append(
            ListedObject(
                key=key,
                size=int(size_raw),
                last_modified=_parse_iso_timestamp(modified_raw),
            )
        )
    prefixes: list[str] = []
    for cp in _xml_findall(root, "CommonPrefixes"):
        prefix = _xml_text(cp, "Prefix")
        if prefix is not None:
            prefixes.append(prefix)
    is_truncated = (_xml_text(root, "IsTruncated") or "").strip().lower() == "true"
    token = _xml_text(root, "NextContinuationToken")
    return ListObjectsPage(
        objects=tuple(objects),
        common_prefixes=tuple(prefixes),
        is_truncated=is_truncated,
        next_continuation_token=token,
    )


def build_delete_objects_xml(keys: Iterable[str]) -> bytes:
    parts = ['<?xml version="1.0" encoding="UTF-8"?><Delete><Quiet>true</Quiet>']
    for key in keys:
        parts.append(f"<Object><Key>{escape(key)}</Key></Object>")
    parts.append("</Delete>")
    return "".join(parts).encode("utf-8")


def parse_delete_objects_xml(payload: bytes) -> tuple[DeleteBatchError, ...]:
    if not payload or not payload.strip():
        return ()
    root = ET.fromstring(payload)
    errors: list[DeleteBatchError] = []
    for err in _xml_findall(root, "Error"):
        errors.append(
            DeleteBatchError(
                key=_xml_text(err, "Key") or "",
                code=_xml_text(err, "Code") or "Unknown",
                message=_xml_text(err, "Message") or "",
            )
        )
    return tuple(errors)


class R2S3Client:
    """Minimal async S3 SigV4 client for Cloudflare R2 list/head/bulk-delete."""

    def __init__(
        self,
        *,
        account_id: str,
        access_key_id: str,
        secret_access_key: str,
        bucket: str,
        timeout_seconds: float = 120.0,
        max_retries: int = 5,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        if not account_id or not access_key_id or not secret_access_key or not bucket:
            raise ValueError("R2 account_id, credentials, and bucket are required.")
        self.account_id = account_id
        self.access_key_id = access_key_id
        self.secret_access_key = secret_access_key
        self.bucket = bucket
        self.max_retries = max_retries
        self.host = f"{account_id}.r2.cloudflarestorage.com"
        self.client = httpx.AsyncClient(
            timeout=httpx.Timeout(timeout_seconds, connect=30.0),
            transport=transport,
        )

    async def close(self) -> None:
        await self.client.aclose()

    def _signing_key(self, date_stamp: str) -> bytes:
        key = ("AWS4" + self.secret_access_key).encode("utf-8")
        for part in (date_stamp, "auto", "s3", "aws4_request"):
            key = hmac.new(key, part.encode("utf-8"), hashlib.sha256).digest()
        return key

    def _sign(
        self,
        method: str,
        key_path: str,
        *,
        query_params: list[tuple[str, str]] | None = None,
        body: bytes = b"",
        extra_headers: dict[str, str] | None = None,
        now: datetime | None = None,
    ) -> tuple[str, dict[str, str]]:
        utc_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        amz_date = utc_now.strftime("%Y%m%dT%H%M%SZ")
        date_stamp = utc_now.strftime("%Y%m%d")
        payload_hash = hashlib.sha256(body).hexdigest()

        bucket_seg = _aws_quote(self.bucket, safe="")
        if key_path:
            clean_key = key_path.lstrip("/")
            canonical_uri = f"/{bucket_seg}/{_aws_quote(clean_key, safe='/-_.~')}"
        else:
            canonical_uri = f"/{bucket_seg}"

        canonical_querystring = _canonical_query(query_params or ())
        headers: dict[str, str] = {
            "host": self.host,
            "x-amz-content-sha256": payload_hash,
            "x-amz-date": amz_date,
        }
        if extra_headers:
            for k, v in extra_headers.items():
                headers[k.lower()] = v

        signed_headers = ";".join(sorted(headers))
        canonical_headers = "".join(
            f"{name}:{headers[name]}\n" for name in sorted(headers)
        )
        canonical_request = "\n".join(
            [
                method,
                canonical_uri,
                canonical_querystring,
                canonical_headers,
                signed_headers,
                payload_hash,
            ]
        )
        credential_scope = f"{date_stamp}/auto/s3/aws4_request"
        string_to_sign = "\n".join(
            [
                "AWS4-HMAC-SHA256",
                amz_date,
                credential_scope,
                hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
            ]
        )
        signature = hmac.new(
            self._signing_key(date_stamp),
            string_to_sign.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        headers["authorization"] = (
            "AWS4-HMAC-SHA256 "
            f"Credential={self.access_key_id}/{credential_scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        )
        url = f"https://{self.host}{canonical_uri}"
        if canonical_querystring:
            url = f"{url}?{canonical_querystring}"
        return url, headers

    async def _request(
        self,
        method: str,
        key_path: str,
        *,
        query_params: list[tuple[str, str]] | None = None,
        body: bytes = b"",
        extra_headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        last_exc: Exception | None = None
        for attempt in range(self.max_retries):
            url, headers = self._sign(
                method,
                key_path,
                query_params=query_params,
                body=body,
                extra_headers=extra_headers,
            )
            try:
                response = await self.client.request(
                    method,
                    url,
                    headers=headers,
                    content=body if body else None,
                )
            except httpx.RequestError as exc:
                last_exc = exc
                if attempt + 1 < self.max_retries:
                    await asyncio.sleep(min(16.0, 0.5 * (2**attempt)))
                    continue
                raise RuntimeError(f"R2 {method} request error: {exc}") from exc

            if response.status_code in _RETRYABLE_STATUS_CODES:
                last_exc = RuntimeError(f"R2 {method} transient HTTP {response.status_code}")
                if attempt + 1 < self.max_retries:
                    await asyncio.sleep(min(16.0, 0.5 * (2**attempt)))
                    continue
                raise RuntimeError(
                    f"R2 {method} failed after retries with HTTP {response.status_code}"
                )
            return response
        raise RuntimeError(f"R2 {method} failed: {last_exc}")

    async def list_objects_v2(
        self,
        *,
        prefix: str,
        continuation_token: str | None = None,
        delimiter: str | None = None,
        max_keys: int = 1000,
    ) -> ListObjectsPage:
        params: list[tuple[str, str]] = [
            ("list-type", "2"),
            ("max-keys", str(max_keys)),
            ("prefix", prefix),
        ]
        if delimiter:
            params.append(("delimiter", delimiter))
        if continuation_token:
            params.append(("continuation-token", continuation_token))
        response = await self._request("GET", "", query_params=params)
        if response.status_code < 200 or response.status_code >= 300:
            raise RuntimeError(
                f"R2 ListObjectsV2 failed with HTTP {response.status_code}: {response.text[:300]}"
            )
        return parse_list_objects_v2_xml(response.content)

    async def head_object(self, key: str) -> int:
        response = await self._request("HEAD", key)
        return response.status_code

    async def delete_objects(self, keys: list[str]) -> tuple[DeleteBatchError, ...]:
        if not keys:
            return ()
        if len(keys) > 1000:
            raise ValueError("DeleteObjects supports at most 1000 keys per batch.")
        body = build_delete_objects_xml(keys)
        content_md5 = base64.b64encode(hashlib.md5(body).digest()).decode("ascii")
        try:
            response = await self._request(
                "POST",
                "",
                query_params=[("delete", "")],
                body=body,
                extra_headers={
                    "content-md5": content_md5,
                    "content-type": "application/xml",
                },
            )
        except (RuntimeError, httpx.TimeoutException) as exc:
            is_timeout = isinstance(exc, httpx.TimeoutException) or isinstance(
                exc.__cause__, httpx.TimeoutException
            )
            if is_timeout and len(keys) > 50:
                mid = len(keys) // 2
                left = await self.delete_objects(keys[:mid])
                right = await self.delete_objects(keys[mid:])
                return left + right
            raise
        if response.status_code < 200 or response.status_code >= 300:
            raise RuntimeError(
                f"R2 DeleteObjects failed with HTTP {response.status_code}: {response.text[:300]}"
            )
        return parse_delete_objects_xml(response.content)


def _port_open(host: str, port: int, timeout: float = 0.8) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _load_allowlist_from_postgres(
    database_url: str,
    *,
    min_allowlist: int,
) -> set[str]:
    parsed = urlsplit(database_url)
    tunnel_proc: subprocess.Popen[bytes] | None = None
    try:
        if (
            parsed.hostname in {"127.0.0.1", "localhost"}
            and parsed.port == 15432
            and not _port_open("127.0.0.1", 15432)
        ):
            tunnel_proc = subprocess.Popen(
                [
                    "ssh",
                    "-N",
                    "-o",
                    "BatchMode=yes",
                    "-o",
                    "ExitOnForwardFailure=yes",
                    "-o",
                    "ConnectTimeout=10",
                    "sigpik-dev-tunnel",
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                if _port_open("127.0.0.1", 15432):
                    break
                if tunnel_proc.poll() is not None:
                    raise RuntimeError("sigpik-dev-tunnel exited before opening port 15432.")
                time.sleep(0.25)
            else:
                raise RuntimeError("Timed out waiting for sigpik-dev-tunnel on 127.0.0.1:15432.")

        with psycopg.connect(database_url) as conn:
            with conn.cursor() as cur:
                cur.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY")
                cur.execute(
                    "SELECT current_state_key FROM sitemap_resources "
                    "WHERE current_state_key IS NOT NULL"
                )
                allowlist = {str(row[0]) for row in cur.fetchall() if row[0]}
    finally:
        if tunnel_proc is not None:
            tunnel_proc.terminate()
            try:
                tunnel_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                tunnel_proc.kill()

    if len(allowlist) < min_allowlist:
        raise RuntimeError(
            f"Safety gate tripped: PostgreSQL returned {len(allowlist)} allowlist keys "
            f"(minimum required: {min_allowlist})."
        )
    non_state = [key for key in allowlist if not key.startswith("state/")]
    if non_state:
        raise RuntimeError(
            f"Safety gate tripped: found {len(non_state)} allowlist keys outside state/."
        )
    return allowlist


def _validate_prefixes(prefixes: list[str] | None) -> tuple[str, ...]:
    if not prefixes:
        return _DEFAULT_SHARDS
    validated: list[str] = []
    for prefix in prefixes:
        if not prefix.startswith("state/"):
            raise ValueError(f"Refusing non-state prefix: {prefix!r}")
        validated.append(prefix)
    return tuple(dict.fromkeys(validated))


def is_deletable_orphan_state(
    obj: ListedObject,
    *,
    allowlist: set[str],
    cutoff_utc: datetime,
) -> tuple[bool, str]:
    if not obj.key.startswith("state/"):
        raise RuntimeError(f"Refusing to touch non-state object: {obj.key!r}")
    if obj.key in allowlist:
        return False, "allowlisted"
    if obj.last_modified >= cutoff_utc:
        return False, "recent"
    return True, "orphan"


async def _check_state_boundary(client: R2S3Client) -> dict[str, object]:
    """Verify whether any objects under state/ live outside state/site_[0-9a-f]."""
    non_hex_prefixes: list[str] = []
    direct_keys: list[str] = []
    token: str | None = None
    pages = 0
    while True:
        page = await client.list_objects_v2(
            prefix="state/",
            delimiter="/",
            continuation_token=token,
            max_keys=1000,
        )
        pages += 1
        for obj in page.objects:
            direct_keys.append(obj.key)
        for cp in page.common_prefixes:
            if not (cp.startswith("state/site_") and len(cp) > len("state/site_") and cp[11] in "0123456789abcdef"):
                non_hex_prefixes.append(cp)
        if not page.is_truncated or not page.next_continuation_token:
            break
        token = page.next_continuation_token
    return {
        "boundary_list_pages": pages,
        "direct_state_objects": direct_keys[:50],
        "direct_state_object_count": len(direct_keys),
        "non_hex_site_prefixes": non_hex_prefixes[:50],
        "non_hex_site_prefix_count": len(non_hex_prefixes),
    }


async def _process_prefix(
    client: R2S3Client,
    prefix: str,
    *,
    allowlist: set[str],
    cutoff_utc: datetime,
    apply: bool,
    delete_batch_size: int = 200,
) -> ShardStats:
    if not 1 <= delete_batch_size <= 1000:
        raise ValueError("delete_batch_size must be between 1 and 1000.")
    stats = ShardStats(prefix=prefix)
    batch: list[ListedObject] = []
    token: str | None = None

    async def flush_batch() -> None:
        if not batch:
            return
        keys_to_delete: list[str] = []
        size_by_key: dict[str, int] = {}
        for item in batch:
            if not item.key.startswith("state/"):
                raise RuntimeError(f"Refusing to delete non-state object: {item.key!r}")
            if item.key in allowlist:
                raise RuntimeError(f"Refusing to delete allowlisted object: {item.key!r}")
            if item.last_modified >= cutoff_utc:
                raise RuntimeError(f"Refusing to delete recent object: {item.key!r}")
            keys_to_delete.append(item.key)
            size_by_key[item.key] = item.size
        errors = await client.delete_objects(keys_to_delete)
        failed_keys = {err.key for err in errors}
        stats.delete_errors += len(errors)
        for err in errors:
            if len(stats.sample_error_details) < 10:
                stats.sample_error_details.append(
                    {"key": err.key, "code": err.code, "message": err.message}
                )
        for item in batch:
            if item.key not in failed_keys:
                stats.deleted_objects += 1
                stats.deleted_bytes += size_by_key[item.key]
        batch.clear()

    while True:
        page = await client.list_objects_v2(
            prefix=prefix,
            continuation_token=token,
            max_keys=1000,
        )
        for obj in page.objects:
            stats.scanned_objects += 1
            stats.scanned_bytes += obj.size
            deletable, reason = is_deletable_orphan_state(
                obj, allowlist=allowlist, cutoff_utc=cutoff_utc
            )
            if reason == "allowlisted":
                stats.kept_allowlisted_objects += 1
                stats.kept_allowlisted_bytes += obj.size
            elif reason == "recent":
                stats.kept_recent_objects += 1
                stats.kept_recent_bytes += obj.size
            elif deletable:
                stats.candidate_orphan_objects += 1
                stats.candidate_orphan_bytes += obj.size
                if apply:
                    batch.append(obj)
                    if len(batch) >= delete_batch_size:
                        await flush_batch()
        if not page.is_truncated or not page.next_continuation_token:
            break
        token = page.next_continuation_token

    if apply and batch:
        await flush_batch()
    return stats


async def _verify_allowlist_head(
    client: R2S3Client,
    allowlist: set[str],
    *,
    sample_size: int,
    concurrency: int,
) -> tuple[int, int, list[dict[str, object]]]:
    if sample_size <= 0 or not allowlist:
        return 0, 0, []
    ordered = sorted(allowlist)
    chosen = (
        ordered
        if len(ordered) <= sample_size
        else random.Random(20261130).sample(ordered, sample_size)
    )
    sem = asyncio.Semaphore(max(1, concurrency))
    failures: list[dict[str, object]] = []
    ok_count = 0

    async def check_one(key: str) -> None:
        nonlocal ok_count
        async with sem:
            status = await client.head_object(key)
        if status == 200:
            ok_count += 1
        else:
            failures.append({"key": key, "status": status})

    await asyncio.gather(*(check_one(key) for key in chosen))
    return len(chosen), ok_count, failures


async def run_gc(
    *,
    client: R2S3Client,
    allowlist: set[str],
    prefixes: tuple[str, ...],
    min_age_hours: float,
    apply: bool,
    concurrency: int,
    post_check_sample: int,
    delete_batch_size: int = 200,
    check_boundary: bool = True,
    now_utc: datetime | None = None,
) -> dict[str, object]:
    if min_age_hours < 1.0:
        raise ValueError("--min-age-hours must be at least 1.0 for safety.")
    if not 1 <= delete_batch_size <= 1000:
        raise ValueError("--delete-batch-size must be between 1 and 1000.")
    run_started = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    cutoff_utc = run_started - timedelta(hours=min_age_hours)

    boundary_info: dict[str, object] | None = None
    if check_boundary:
        boundary_info = await _check_state_boundary(client)

    sem = asyncio.Semaphore(max(1, concurrency))

    async def run_shard(prefix: str) -> ShardStats:
        async with sem:
            return await _process_prefix(
                client,
                prefix,
                allowlist=allowlist,
                cutoff_utc=cutoff_utc,
                apply=apply,
                delete_batch_size=delete_batch_size,
            )

    shard_results = await asyncio.gather(*(run_shard(prefix) for prefix in prefixes))

    post_sample_size = 0
    post_ok = 0
    post_failures: list[dict[str, object]] = []
    if apply and post_check_sample > 0:
        post_sample_size, post_ok, post_failures = await _verify_allowlist_head(
            client,
            allowlist,
            sample_size=post_check_sample,
            concurrency=concurrency,
        )

    totals = {
        "mode": "apply" if apply else "dry_run",
        "bucket": client.bucket,
        "started_at_utc": run_started.isoformat(),
        "finished_at_utc": datetime.now(timezone.utc).isoformat(),
        "cutoff_utc": cutoff_utc.isoformat(),
        "min_age_hours": min_age_hours,
        "allowlist_count": len(allowlist),
        "prefixes": list(prefixes),
        "scanned_objects": sum(s.scanned_objects for s in shard_results),
        "scanned_bytes": sum(s.scanned_bytes for s in shard_results),
        "kept_allowlisted_objects": sum(s.kept_allowlisted_objects for s in shard_results),
        "kept_allowlisted_bytes": sum(s.kept_allowlisted_bytes for s in shard_results),
        "kept_recent_objects": sum(s.kept_recent_objects for s in shard_results),
        "kept_recent_bytes": sum(s.kept_recent_bytes for s in shard_results),
        "candidate_orphan_objects": sum(s.candidate_orphan_objects for s in shard_results),
        "candidate_orphan_bytes": sum(s.candidate_orphan_bytes for s in shard_results),
        "deleted_objects": sum(s.deleted_objects for s in shard_results),
        "deleted_bytes": sum(s.deleted_bytes for s in shard_results),
        "delete_errors": sum(s.delete_errors for s in shard_results),
        "post_check_sample_size": post_sample_size,
        "post_check_ok": post_ok,
        "post_check_failures": post_failures,
        "boundary_check": boundary_info,
        "shards": [asdict(s) for s in shard_results],
    }
    return totals


def _resolve_env(env_file: Path | None, dev_vars: Path | None) -> dict[str, str]:
    merged: dict[str, str] = {}
    if env_file and env_file.is_file():
        for k, v in dotenv_values(env_file).items():
            if v is not None:
                merged[k] = v
    if dev_vars and dev_vars.is_file():
        for k, v in dotenv_values(dev_vars).items():
            if v is not None and k not in merged:
                merged[k] = v
    for k, v in os.environ.items():
        if v:
            merged[k] = v
    return merged


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Whitelist-safe GC for orphaned state/ objects in sitemap-monitor R2."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="List and count orphans only (default)")
    mode.add_argument("--apply", action="store_true", help="Delete verified orphan state/ objects")
    parser.add_argument("--bucket", default="", help="R2 bucket name (default: SITEMAP_MONITOR_R2_BUCKET or sitemap-monitor)")
    parser.add_argument("--env-file", default=".env", help="Path to .env with R2 credentials")
    parser.add_argument("--dev-vars", default="", help="Optional .dev.vars fallback for SIGPIK_DEV_DATABASE_URL")
    parser.add_argument("--database-url", default="", help="Explicit PostgreSQL connection URL")
    parser.add_argument("--min-age-hours", type=float, default=24.0, help="Only delete orphans older than this (min 1.0h)")
    parser.add_argument("--min-allowlist", type=int, default=40_000, help="Safety floor for PG current_state_key count")
    parser.add_argument("--concurrency", type=int, default=8, help="Concurrent R2 shard workers")
    parser.add_argument("--delete-batch-size", type=int, default=200, help="Keys per DeleteObjects call (1-1000)")
    parser.add_argument("--timeout-seconds", type=float, default=120.0, help="HTTP request timeout in seconds")
    parser.add_argument("--prefix", action="append", default=[], help="Specific state/ prefix to scan (repeatable)")
    parser.add_argument("--post-check-sample", type=int, default=100, help="Live allowlist HEAD check sample size after --apply")
    parser.add_argument("--report-out", default="", help="Write JSON receipt to this file")
    args = parser.parse_args(argv)
    if args.min_age_hours < 1.0:
        parser.error("--min-age-hours must be >= 1.0")
    if args.min_allowlist < 0:
        parser.error("--min-allowlist must be >= 0")
    if args.concurrency <= 0:
        parser.error("--concurrency must be positive")
    if not 1 <= args.delete_batch_size <= 1000:
        parser.error("--delete-batch-size must be between 1 and 1000")
    if args.timeout_seconds <= 0:
        parser.error("--timeout-seconds must be positive")
    return args


async def _async_main(args: argparse.Namespace) -> int:
    env_path = Path(args.env_file).expanduser() if args.env_file else None
    dev_vars_path = Path(args.dev_vars).expanduser() if args.dev_vars else None
    cfg = _resolve_env(env_path, dev_vars_path)

    bucket = (
        args.bucket.strip()
        or cfg.get("SITEMAP_MONITOR_R2_BUCKET", "").strip()
        or "sitemap-monitor"
    )
    database_url = (
        args.database_url.strip()
        or cfg.get("DATABASE_URL", "").strip()
        or cfg.get("SIGPIK_DATABASE_URL", "").strip()
        or cfg.get("SIGPIK_DEV_DATABASE_URL", "").strip()
    )
    if not database_url:
        raise SystemExit("Missing PostgreSQL URL (provide --database-url, DATABASE_URL, or --dev-vars).")

    account_id = cfg.get("CLOUDFLARE_ACCOUNT_ID", "").strip()
    access_key = cfg.get("FOR_ALL_APP_R2_ACCESS_KEY_ID", "").strip()
    secret_key = cfg.get("FOR_ALL_APP_R2_SECRET_ACCESS_KEY", "").strip()
    if not account_id or not access_key or not secret_key:
        raise SystemExit("Missing CLOUDFLARE_ACCOUNT_ID / FOR_ALL_APP_R2_* credentials.")

    prefixes = _validate_prefixes(args.prefix)
    allowlist = _load_allowlist_from_postgres(database_url, min_allowlist=args.min_allowlist)

    client = R2S3Client(
        account_id=account_id,
        access_key_id=access_key,
        secret_access_key=secret_key,
        bucket=bucket,
        timeout_seconds=args.timeout_seconds,
    )
    try:
        receipt = await run_gc(
            client=client,
            allowlist=allowlist,
            prefixes=prefixes,
            min_age_hours=args.min_age_hours,
            apply=bool(args.apply),
            concurrency=args.concurrency,
            post_check_sample=args.post_check_sample,
            delete_batch_size=args.delete_batch_size,
            check_boundary=not bool(args.prefix),
        )
    finally:
        await client.close()

    if args.report_out:
        out_path = Path(args.report_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            json.dumps(receipt, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    compact_summary = {
        k: v for k, v in receipt.items() if k != "shards"
    }
    print(json.dumps(compact_summary, ensure_ascii=False, indent=2))

    if receipt["delete_errors"] > 0:
        return 2
    if args.apply and receipt["post_check_ok"] != receipt["post_check_sample_size"]:
        return 3
    return 0


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(_async_main(parse_args(argv)))


if __name__ == "__main__":
    raise SystemExit(main())
