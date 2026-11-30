from __future__ import annotations

import base64
import hashlib
import unittest
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import httpx

from ops.gc_sitemap_r2_state import (
    ListedObject,
    R2S3Client,
    _load_allowlist_from_postgres,
    _validate_prefixes,
    is_deletable_orphan_state,
    parse_delete_objects_xml,
    run_gc,
)


def _list_xml(
    items: list[tuple[str, int, str]],
    *,
    common_prefixes: list[str] | None = None,
    is_truncated: bool = False,
    next_token: str | None = None,
) -> bytes:
    parts = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">',
        f"<IsTruncated>{'true' if is_truncated else 'false'}</IsTruncated>",
    ]
    if next_token:
        parts.append(f"<NextContinuationToken>{next_token}</NextContinuationToken>")
    for key, size, modified in items:
        parts.append(
            f"<Contents><Key>{key}</Key><Size>{size}</Size><LastModified>{modified}</LastModified></Contents>"
        )
    for cp in common_prefixes or []:
        parts.append(f"<CommonPrefixes><Prefix>{cp}</Prefix></CommonPrefixes>")
    parts.append("</ListBucketResult>")
    return "".join(parts).encode("utf-8")


class GcSitemapR2StateTests(unittest.IsolatedAsyncioTestCase):
    def test_sigv4_query_signing_and_delete_content_md5(self) -> None:
        client = R2S3Client(
            account_id="acc123",
            access_key_id="key123",
            secret_access_key="secret123",
            bucket="sitemap-monitor",
        )
        fixed_now = datetime(2026, 11, 30, 8, 0, 0, tzinfo=timezone.utc)
        url, headers = client._sign(
            "GET",
            "",
            query_params=[
                ("prefix", "state/site_0"),
                ("list-type", "2"),
                ("max-keys", "1000"),
            ],
            now=fixed_now,
        )
        self.assertEqual(
            url,
            "https://acc123.r2.cloudflarestorage.com/sitemap-monitor?list-type=2&max-keys=1000&prefix=state%2Fsite_0",
        )
        self.assertIn("authorization", headers)

        body = b'<?xml version="1.0" encoding="UTF-8"?><Delete><Quiet>true</Quiet><Object><Key>state/a</Key></Object></Delete>'
        md5_b64 = base64.b64encode(hashlib.md5(body).digest()).decode("ascii")
        del_url, del_headers = client._sign(
            "POST",
            "",
            query_params=[("delete", "")],
            body=body,
            extra_headers={"content-md5": md5_b64, "content-type": "application/xml"},
            now=fixed_now,
        )
        self.assertEqual(
            del_url,
            "https://acc123.r2.cloudflarestorage.com/sitemap-monitor?delete=",
        )
        self.assertIn("SignedHeaders=content-md5;content-type;host;x-amz-content-sha256;x-amz-date", del_headers["authorization"])

    def test_refuses_non_state_prefixes_and_protects_allowlist_and_recent(self) -> None:
        with self.assertRaises(ValueError):
            _validate_prefixes(["diff/"])
        with self.assertRaises(ValueError):
            _validate_prefixes(["state/site_0", "other/key"])
        self.assertEqual(_validate_prefixes(["state/site_0"]), ("state/site_0",))

        now = datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc)
        cutoff = now - timedelta(hours=24)
        allowlist = {"state/site_0/smr_1/live.jsonl.gz"}

        with self.assertRaises(RuntimeError):
            is_deletable_orphan_state(
                ListedObject("diff/site_0/smr_1/d.json.gz", 10, cutoff - timedelta(days=5)),
                allowlist=allowlist,
                cutoff_utc=cutoff,
            )

        self.assertEqual(
            is_deletable_orphan_state(
                ListedObject("state/site_0/smr_1/live.jsonl.gz", 100, cutoff - timedelta(days=30)),
                allowlist=allowlist,
                cutoff_utc=cutoff,
            ),
            (False, "allowlisted"),
        )
        self.assertEqual(
            is_deletable_orphan_state(
                ListedObject("state/site_0/smr_1/new.jsonl.gz", 100, cutoff + timedelta(minutes=1)),
                allowlist=allowlist,
                cutoff_utc=cutoff,
            ),
            (False, "recent"),
        )
        self.assertEqual(
            is_deletable_orphan_state(
                ListedObject("state/site_0/smr_1/old.jsonl.gz", 100, cutoff - timedelta(seconds=1)),
                allowlist=allowlist,
                cutoff_utc=cutoff,
            ),
            (True, "orphan"),
        )

    def test_allowlist_safety_floor_refuses_low_count(self) -> None:
        class FakeCursor:
            def execute(self, sql: str) -> None:
                del sql

            def fetchall(self) -> list[tuple[str]]:
                return [("state/site_0/smr_1/a.jsonl.gz",)]

            def __enter__(self) -> FakeCursor:
                return self

            def __exit__(self, *args: object) -> None:
                del args

        class FakeConn:
            def cursor(self) -> FakeCursor:
                return FakeCursor()

            def __enter__(self) -> FakeConn:
                return self

            def __exit__(self, *args: object) -> None:
                del args

        with patch("ops.gc_sitemap_r2_state.psycopg.connect", return_value=FakeConn()):
            with self.assertRaises(RuntimeError):
                _load_allowlist_from_postgres("postgresql://user@db.example/sigpik", min_allowlist=40_000)

    def test_parse_delete_objects_xml_errors(self) -> None:
        payload = (
            b'<?xml version="1.0" encoding="UTF-8"?>'
            b'<DeleteResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
            b"<Error><Key>state/site_0/smr_1/bad.jsonl.gz</Key><Code>AccessDenied</Code><Message>Denied</Message></Error>"
            b"</DeleteResult>"
        )
        errors = parse_delete_objects_xml(payload)
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0].key, "state/site_0/smr_1/bad.jsonl.gz")
        self.assertEqual(errors[0].code, "AccessDenied")

    async def test_dry_run_and_apply_with_mock_r2_transport(self) -> None:
        now = datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc)
        old_ts = "2026-10-01T00:00:00.000Z"
        recent_ts = "2026-11-30T10:00:00.000Z"
        live_key = "state/site_0/smr_1/live.jsonl.gz"
        recent_key = "state/site_0/smr_1/recent.jsonl.gz"
        orphan_1 = "state/site_0/smr_1/orphan1.jsonl.gz"
        orphan_2 = "state/site_0/smr_1/orphan2.jsonl.gz"

        deleted_requests: list[list[str]] = []
        head_keys: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "GET":
                prefix = request.url.params.get("prefix", "")
                self.assertEqual(prefix, "state/site_0")
                return httpx.Response(
                    200,
                    content=_list_xml(
                        [
                            (live_key, 1000, old_ts),
                            (recent_key, 500, recent_ts),
                            (orphan_1, 2000, old_ts),
                            (orphan_2, 3000, old_ts),
                        ]
                    ),
                )
            if request.method == "POST" and "delete" in request.url.params:
                self.assertTrue(request.headers.get("content-md5"))
                root = ET.fromstring(request.content)
                keys = [elem.text or "" for elem in root.findall("./Object/Key")]
                deleted_requests.append(keys)
                return httpx.Response(
                    200,
                    content=(
                        b'<?xml version="1.0" encoding="UTF-8"?>'
                        b'<DeleteResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
                        b"<Error><Key>state/site_0/smr_1/orphan2.jsonl.gz</Key><Code>InternalError</Code><Message>fail</Message></Error>"
                        b"</DeleteResult>"
                    ),
                )
            if request.method == "HEAD":
                head_keys.append(request.url.path)
                return httpx.Response(200)
            return httpx.Response(404)

        client = R2S3Client(
            account_id="acc123",
            access_key_id="key123",
            secret_access_key="secret123",
            bucket="sitemap-monitor",
            transport=httpx.MockTransport(handler),
        )
        try:
            dry = await run_gc(
                client=client,
                allowlist={live_key},
                prefixes=("state/site_0",),
                min_age_hours=24.0,
                apply=False,
                concurrency=2,
                post_check_sample=10,
                check_boundary=False,
                now_utc=now,
            )
            self.assertEqual(deleted_requests, [])
            self.assertEqual(dry["scanned_objects"], 4)
            self.assertEqual(dry["kept_allowlisted_objects"], 1)
            self.assertEqual(dry["kept_recent_objects"], 1)
            self.assertEqual(dry["candidate_orphan_objects"], 2)
            self.assertEqual(dry["candidate_orphan_bytes"], 5000)
            self.assertEqual(dry["deleted_objects"], 0)

            applied = await run_gc(
                client=client,
                allowlist={live_key},
                prefixes=("state/site_0",),
                min_age_hours=24.0,
                apply=True,
                concurrency=2,
                post_check_sample=10,
                check_boundary=False,
                now_utc=now,
            )
            self.assertEqual(deleted_requests, [[orphan_1, orphan_2]])
            self.assertEqual(applied["deleted_objects"], 1)
            self.assertEqual(applied["deleted_bytes"], 2000)
            self.assertEqual(applied["delete_errors"], 1)
            self.assertEqual(applied["post_check_sample_size"], 1)
            self.assertEqual(applied["post_check_ok"], 1)
            self.assertEqual(head_keys, [f"/sitemap-monitor/{live_key}"])
        finally:
            await client.close()

    async def test_custom_delete_batch_size_and_timeout_batch_splitting(self) -> None:
        now = datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc)
        old_ts = "2026-10-01T00:00:00.000Z"
        items = [(f"state/site_0/smr_1/o{i}.jsonl.gz", 100, old_ts) for i in range(5)]
        deleted_batches: list[list[str]] = []

        def batch_handler(request: httpx.Request) -> httpx.Response:
            if request.method == "GET":
                return httpx.Response(200, content=_list_xml(items))
            if request.method == "POST" and "delete" in request.url.params:
                root = ET.fromstring(request.content)
                deleted_batches.append([elem.text or "" for elem in root.findall("./Object/Key")])
                return httpx.Response(200, content=b"<DeleteResult/>")
            return httpx.Response(200)

        client = R2S3Client(
            account_id="acc123",
            access_key_id="key123",
            secret_access_key="secret123",
            bucket="sitemap-monitor",
            transport=httpx.MockTransport(batch_handler),
        )
        try:
            res = await run_gc(
                client=client,
                allowlist=set(),
                prefixes=("state/site_0",),
                min_age_hours=24.0,
                apply=True,
                concurrency=1,
                post_check_sample=0,
                delete_batch_size=2,
                check_boundary=False,
                now_utc=now,
            )
            self.assertEqual([len(b) for b in deleted_batches], [2, 2, 1])
            self.assertEqual(res["deleted_objects"], 5)
        finally:
            await client.close()

        split_attempts: list[int] = []

        def split_handler(request: httpx.Request) -> httpx.Response:
            root = ET.fromstring(request.content)
            keys = [elem.text or "" for elem in root.findall("./Object/Key")]
            split_attempts.append(len(keys))
            if len(keys) > 50:
                raise httpx.ReadTimeout("simulated R2 DeleteObjects timeout")
            return httpx.Response(200, content=b"<DeleteResult/>")

        split_client = R2S3Client(
            account_id="acc123",
            access_key_id="key123",
            secret_access_key="secret123",
            bucket="sitemap-monitor",
            max_retries=1,
            transport=httpx.MockTransport(split_handler),
        )
        try:
            errs = await split_client.delete_objects(
                [f"state/site_0/smr_1/k{i}.jsonl.gz" for i in range(80)]
            )
            self.assertEqual(errs, ())
            self.assertEqual(split_attempts, [80, 40, 40])
        finally:
            await split_client.close()


if __name__ == "__main__":
    unittest.main()
