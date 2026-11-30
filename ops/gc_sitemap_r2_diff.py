from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

import psycopg

from ops.gc_sitemap_r2_state import (
    ListedObject,
    R2S3Client,
    _port_open,
    _resolve_env,
    _verify_allowlist_head,
)

_DEFAULT_DIFF_SHARDS = tuple(f"diff/site_{digit}" for digit in "0123456789abcdef")
_DEFAULT_MAX_KEEP_BYTES = 4_000_000

PUBLISHED_SIGNAL_DIFF_ALLOWLIST_SQL = """
SELECT DISTINCT run.diff_key
FROM signals signal
JOIN signal_evidence_links link
  ON link.signal_id = signal.id AND link.relationship = 'supports'
JOIN signal_evidence evidence
  ON evidence.id = link.evidence_id
 AND evidence.source_record_type = 'signal_source_changes'
JOIN signal_source_changes change
  ON change.id = evidence.source_record_id
JOIN sitemap_runs run
  ON run.site_scan_id = change.source_record_id
 AND run.result = 'changed'
 AND run.diff_key IS NOT NULL
JOIN sitemap_resources resource
  ON resource.id = run.resource_id
 AND resource.type <> 'sitemap_index'
WHERE signal.publication_status = 'published'
  AND signal.confirmation_status = 'confirmed'
"""


@dataclass(slots=True)
class DiffShardStats:
    prefix: str
    scanned_objects: int = 0
    scanned_bytes: int = 0
    kept_recent_objects: int = 0
    kept_recent_bytes: int = 0
    kept_allowlisted_objects: int = 0
    kept_allowlisted_bytes: int = 0
    candidate_unreferenced_objects: int = 0
    candidate_unreferenced_bytes: int = 0
    candidate_oversized_objects: int = 0
    candidate_oversized_bytes: int = 0
    deleted_objects: int = 0
    deleted_bytes: int = 0
    delete_errors: int = 0
    sample_error_details: list[dict[str, str]] = field(default_factory=list)


def _validate_diff_prefixes(prefixes: list[str] | None) -> tuple[str, ...]:
    if not prefixes:
        return _DEFAULT_DIFF_SHARDS
    validated: list[str] = []
    for prefix in prefixes:
        if not prefix.startswith("diff/"):
            raise ValueError(f"Refusing non-diff prefix: {prefix!r}")
        validated.append(prefix)
    return tuple(dict.fromkeys(validated))


def classify_diff_object(
    obj: ListedObject,
    *,
    allowlist: set[str],
    cutoff_utc: datetime,
    max_keep_bytes: int = _DEFAULT_MAX_KEEP_BYTES,
) -> tuple[bool, str]:
    if not obj.key.startswith("diff/"):
        raise RuntimeError(f"Refusing to touch non-diff object: {obj.key!r}")
    if obj.last_modified >= cutoff_utc:
        return False, "recent"
    if obj.key in allowlist:
        if obj.size <= max_keep_bytes:
            return False, "allowlisted"
        return True, "oversized_allowlisted"
    return True, "unreferenced_old"


def _load_diff_allowlist_from_postgres(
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
                cur.execute(PUBLISHED_SIGNAL_DIFF_ALLOWLIST_SQL)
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
            f"Safety gate tripped: PostgreSQL returned {len(allowlist)} diff allowlist keys "
            f"(minimum required: {min_allowlist})."
        )
    non_diff = [key for key in allowlist if not key.startswith("diff/")]
    if non_diff:
        raise RuntimeError(
            f"Safety gate tripped: found {len(non_diff)} allowlist keys outside diff/."
        )
    return allowlist


async def _check_diff_boundary(client: R2S3Client) -> dict[str, object]:
    """Verify whether any objects under diff/ live outside diff/site_[0-9a-f]."""
    non_hex_prefixes: list[str] = []
    direct_keys: list[str] = []
    token: str | None = None
    pages = 0
    while True:
        page = await client.list_objects_v2(
            prefix="diff/",
            delimiter="/",
            continuation_token=token,
            max_keys=1000,
        )
        pages += 1
        for obj in page.objects:
            direct_keys.append(obj.key)
        for cp in page.common_prefixes:
            if not (
                cp.startswith("diff/site_")
                and len(cp) > len("diff/site_")
                and cp[10] in "0123456789abcdef"
            ):
                non_hex_prefixes.append(cp)
        if not page.is_truncated or not page.next_continuation_token:
            break
        token = page.next_continuation_token
    return {
        "boundary_list_pages": pages,
        "direct_diff_objects": direct_keys[:50],
        "direct_diff_object_count": len(direct_keys),
        "non_hex_site_prefixes": non_hex_prefixes[:50],
        "non_hex_site_prefix_count": len(non_hex_prefixes),
    }


async def _process_diff_prefix(
    client: R2S3Client,
    prefix: str,
    *,
    allowlist: set[str],
    cutoff_utc: datetime,
    max_keep_bytes: int,
    apply: bool,
    delete_batch_size: int,
    kept_allowlisted_keys: set[str],
) -> DiffShardStats:
    if not 1 <= delete_batch_size <= 1000:
        raise ValueError("delete_batch_size must be between 1 and 1000.")
    stats = DiffShardStats(prefix=prefix)
    batch: list[ListedObject] = []
    token: str | None = None

    async def flush_batch() -> None:
        if not batch:
            return
        keys_to_delete: list[str] = []
        size_by_key: dict[str, int] = {}
        for item in batch:
            if not item.key.startswith("diff/"):
                raise RuntimeError(f"Refusing to delete non-diff object: {item.key!r}")
            if item.last_modified >= cutoff_utc:
                raise RuntimeError(f"Refusing to delete recent diff object: {item.key!r}")
            if item.key in allowlist and item.size <= max_keep_bytes:
                raise RuntimeError(f"Refusing to delete allowlisted diff object: {item.key!r}")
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
            deletable, reason = classify_diff_object(
                obj,
                allowlist=allowlist,
                cutoff_utc=cutoff_utc,
                max_keep_bytes=max_keep_bytes,
            )
            if reason == "recent":
                stats.kept_recent_objects += 1
                stats.kept_recent_bytes += obj.size
            elif reason == "allowlisted":
                stats.kept_allowlisted_objects += 1
                stats.kept_allowlisted_bytes += obj.size
                kept_allowlisted_keys.add(obj.key)
            elif deletable:
                if reason == "oversized_allowlisted":
                    stats.candidate_oversized_objects += 1
                    stats.candidate_oversized_bytes += obj.size
                else:
                    stats.candidate_unreferenced_objects += 1
                    stats.candidate_unreferenced_bytes += obj.size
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


async def run_diff_gc(
    *,
    client: R2S3Client,
    allowlist: set[str],
    prefixes: tuple[str, ...],
    min_age_days: float,
    max_keep_bytes: int,
    apply: bool,
    concurrency: int,
    delete_batch_size: int = 200,
    post_check_sample: int = 100,
    check_boundary: bool = True,
    now_utc: datetime | None = None,
) -> dict[str, object]:
    if min_age_days < 7.0:
        raise ValueError("--min-age-days must be at least 7.0 for safety.")
    if max_keep_bytes <= 0:
        raise ValueError("--max-keep-bytes must be positive.")
    if not 1 <= delete_batch_size <= 1000:
        raise ValueError("--delete-batch-size must be between 1 and 1000.")

    run_started = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    cutoff_utc = run_started - timedelta(days=min_age_days)

    boundary_info: dict[str, object] | None = None
    if check_boundary:
        boundary_info = await _check_diff_boundary(client)

    kept_allowlisted_keys: set[str] = set()
    sem = asyncio.Semaphore(max(1, concurrency))

    async def run_shard(prefix: str) -> DiffShardStats:
        async with sem:
            return await _process_diff_prefix(
                client,
                prefix,
                allowlist=allowlist,
                cutoff_utc=cutoff_utc,
                max_keep_bytes=max_keep_bytes,
                apply=apply,
                delete_batch_size=delete_batch_size,
                kept_allowlisted_keys=kept_allowlisted_keys,
            )

    shard_results = await asyncio.gather(*(run_shard(prefix) for prefix in prefixes))

    post_sample_size = 0
    post_ok = 0
    post_failures: list[dict[str, object]] = []
    if apply and post_check_sample > 0 and kept_allowlisted_keys:
        post_sample_size, post_ok, post_failures = await _verify_allowlist_head(
            client,
            kept_allowlisted_keys,
            sample_size=post_check_sample,
            concurrency=concurrency,
        )

    candidate_delete_objects = sum(
        s.candidate_unreferenced_objects + s.candidate_oversized_objects
        for s in shard_results
    )
    candidate_delete_bytes = sum(
        s.candidate_unreferenced_bytes + s.candidate_oversized_bytes
        for s in shard_results
    )

    return {
        "mode": "apply" if apply else "dry_run",
        "bucket": client.bucket,
        "started_at_utc": run_started.isoformat(),
        "finished_at_utc": datetime.now(timezone.utc).isoformat(),
        "cutoff_utc": cutoff_utc.isoformat(),
        "min_age_days": min_age_days,
        "max_keep_bytes": max_keep_bytes,
        "allowlist_count": len(allowlist),
        "prefixes": list(prefixes),
        "scanned_objects": sum(s.scanned_objects for s in shard_results),
        "scanned_bytes": sum(s.scanned_bytes for s in shard_results),
        "kept_recent_objects": sum(s.kept_recent_objects for s in shard_results),
        "kept_recent_bytes": sum(s.kept_recent_bytes for s in shard_results),
        "kept_allowlisted_objects": sum(s.kept_allowlisted_objects for s in shard_results),
        "kept_allowlisted_bytes": sum(s.kept_allowlisted_bytes for s in shard_results),
        "candidate_unreferenced_objects": sum(
            s.candidate_unreferenced_objects for s in shard_results
        ),
        "candidate_unreferenced_bytes": sum(
            s.candidate_unreferenced_bytes for s in shard_results
        ),
        "candidate_oversized_objects": sum(
            s.candidate_oversized_objects for s in shard_results
        ),
        "candidate_oversized_bytes": sum(
            s.candidate_oversized_bytes for s in shard_results
        ),
        "candidate_delete_objects": candidate_delete_objects,
        "candidate_delete_bytes": candidate_delete_bytes,
        "deleted_objects": sum(s.deleted_objects for s in shard_results),
        "deleted_bytes": sum(s.deleted_bytes for s in shard_results),
        "delete_errors": sum(s.delete_errors for s in shard_results),
        "post_check_sample_size": post_sample_size,
        "post_check_ok": post_ok,
        "post_check_failures": post_failures,
        "boundary_check": boundary_info,
        "shards": [asdict(s) for s in shard_results],
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Whitelist-safe GC for unreferenced/oversized diff/ objects in sitemap-monitor R2."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="List and classify diff/ objects only (default)")
    mode.add_argument("--apply", action="store_true", help="Delete unreferenced/oversized diff/ objects")
    parser.add_argument("--bucket", default="", help="R2 bucket name (default: SITEMAP_MONITOR_R2_BUCKET or sitemap-monitor)")
    parser.add_argument("--env-file", default=".env", help="Path to .env with R2 credentials")
    parser.add_argument("--dev-vars", default="", help="Optional .dev.vars fallback for SIGPIK_DEV_DATABASE_URL")
    parser.add_argument("--database-url", default="", help="Explicit PostgreSQL connection URL")
    parser.add_argument("--min-age-days", type=float, default=14.0, help="Keep all diff/ newer than this many days (min 7.0)")
    parser.add_argument("--max-keep-bytes", type=int, default=_DEFAULT_MAX_KEEP_BYTES, help="Max compressed size of allowlisted diff/ to keep")
    parser.add_argument("--min-allowlist", type=int, default=100_000, help="Safety floor for PG published-signal diff_key count")
    parser.add_argument("--concurrency", type=int, default=4, help="Concurrent R2 shard workers")
    parser.add_argument("--delete-batch-size", type=int, default=200, help="Keys per DeleteObjects call (1-1000)")
    parser.add_argument("--timeout-seconds", type=float, default=120.0, help="HTTP request timeout in seconds")
    parser.add_argument("--prefix", action="append", default=[], help="Specific diff/ prefix to scan (repeatable)")
    parser.add_argument("--post-check-sample", type=int, default=100, help="Live kept allowlist HEAD check sample size after --apply")
    parser.add_argument("--report-out", default="", help="Write JSON receipt to this file")
    args = parser.parse_args(argv)
    if args.min_age_days < 7.0:
        parser.error("--min-age-days must be >= 7.0")
    if args.max_keep_bytes <= 0:
        parser.error("--max-keep-bytes must be positive")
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

    prefixes = _validate_diff_prefixes(args.prefix)
    allowlist = _load_diff_allowlist_from_postgres(database_url, min_allowlist=args.min_allowlist)

    client = R2S3Client(
        account_id=account_id,
        access_key_id=access_key,
        secret_access_key=secret_key,
        bucket=bucket,
        timeout_seconds=args.timeout_seconds,
    )
    try:
        receipt = await run_diff_gc(
            client=client,
            allowlist=allowlist,
            prefixes=prefixes,
            min_age_days=args.min_age_days,
            max_keep_bytes=args.max_keep_bytes,
            apply=bool(args.apply),
            concurrency=args.concurrency,
            delete_batch_size=args.delete_batch_size,
            post_check_sample=args.post_check_sample,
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

    compact_summary = {k: v for k, v in receipt.items() if k != "shards"}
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
