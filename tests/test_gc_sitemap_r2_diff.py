from __future__ import annotations

import unittest
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import httpx

from ops.gc_sitemap_r2_diff import (
    _load_diff_allowlist_from_postgres,
    _validate_diff_prefixes,
    classify_diff_object,
    run_diff_gc,
)
from ops.gc_sitemap_r2_state import ListedObject, R2S3Client


def _list_xml(items: list[tuple[str, int, str]]) -> bytes:
    parts = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">',
        "<IsTruncated>false</IsTruncated>",
    ]
    for key, size, modified in items:
        parts.append(
            f"<Contents><Key>{key}</Key><Size>{size}</Size><LastModified>{modified}</LastModified></Contents>"
        )
    parts.append("</ListBucketResult>")
    return "".join(parts).encode("utf-8")


class GcSitemapR2DiffTests(unittest.IsolatedAsyncioTestCase):
    def test_validates_prefix_and_classification(self) -> None:
        with self.assertRaises(ValueError):
            _validate_diff_prefixes(["state/"])
        with self.assertRaises(ValueError):
            _validate_diff_prefixes(["diff/site_0", "other/x"])
        self.assertEqual(_validate_diff_prefixes(["diff/site_0"]), ("diff/site_0",))

        now = datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc)
        cutoff = now - timedelta(days=14)
        allowlist = {
            "diff/site_0/smr_1/keep.json.gz",
            "diff/site_0/smr_1/oversized.json.gz",
        }

        with self.assertRaises(RuntimeError):
            classify_diff_object(
                ListedObject("state/site_0/smr_1/s.jsonl.gz", 100, cutoff - timedelta(days=30)),
                allowlist=allowlist,
                cutoff_utc=cutoff,
            )

        self.assertEqual(
            classify_diff_object(
                ListedObject("diff/site_0/smr_1/recent.json.gz", 100, cutoff + timedelta(minutes=1)),
                allowlist=allowlist,
                cutoff_utc=cutoff,
            ),
            (False, "recent"),
        )
        self.assertEqual(
            classify_diff_object(
                ListedObject("diff/site_0/smr_1/keep.json.gz", 2_000_000, cutoff - timedelta(days=20)),
                allowlist=allowlist,
                cutoff_utc=cutoff,
            ),
            (False, "allowlisted"),
        )
        self.assertEqual(
            classify_diff_object(
                ListedObject("diff/site_0/smr_1/oversized.json.gz", 4_500_000, cutoff - timedelta(days=20)),
                allowlist=allowlist,
                cutoff_utc=cutoff,
            ),
            (True, "oversized_allowlisted"),
        )
        self.assertEqual(
            classify_diff_object(
                ListedObject("diff/site_0/smr_1/unref.json.gz", 1000, cutoff - timedelta(days=20)),
                allowlist=allowlist,
                cutoff_utc=cutoff,
            ),
            (True, "unreferenced_old"),
        )

    def test_allowlist_safety_floor_refuses_low_count(self) -> None:
        class FakeCursor:
            def execute(self, sql: str) -> None:
                del sql

            def fetchall(self) -> list[tuple[str]]:
                return [("diff/site_0/smr_1/a.json.gz",)]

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

        with patch("ops.gc_sitemap_r2_diff.psycopg.connect", return_value=FakeConn()):
            with self.assertRaises(RuntimeError):
                _load_diff_allowlist_from_postgres("postgresql://user@db.example/sigpik", min_allowlist=100_000)

    async def test_dry_run_and_apply_protects_recent_and_small_allowlist(self) -> None:
        now = datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc)
        old_ts = "2026-10-01T00:00:00.000Z"
        recent_ts = "2026-11-25T00:00:00.000Z"
        keep_key = "diff/site_0/smr_1/keep.json.gz"
        recent_key = "diff/site_0/smr_1/recent.json.gz"
        oversized_key = "diff/site_0/smr_1/oversized.json.gz"
        unref_key = "diff/site_0/smr_1/unref.json.gz"

        deleted_batches: list[list[str]] = []
        head_paths: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "GET":
                return httpx.Response(
                    200,
                    content=_list_xml(
                        [
                            (keep_key, 1024, old_ts),
                            (recent_key, 2048, recent_ts),
                            (oversized_key, 5_000_000, old_ts),
                            (unref_key, 4096, old_ts),
                        ]
                    ),
                )
            if request.method == "POST" and "delete" in request.url.params:
                root = ET.fromstring(request.content)
                deleted_batches.append([elem.text or "" for elem in root.findall("./Object/Key")])
                return httpx.Response(200, content=b"<DeleteResult/>")
            if request.method == "HEAD":
                head_paths.append(request.url.path)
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
            allowlist = {keep_key, oversized_key}
            with self.assertRaises(ValueError):
                await run_diff_gc(
                    client=client,
                    allowlist=allowlist,
                    prefixes=("diff/site_0",),
                    min_age_days=3.0,
                    max_keep_bytes=4_000_000,
                    apply=False,
                    concurrency=1,
                    check_boundary=False,
                    now_utc=now,
                )

            dry = await run_diff_gc(
                client=client,
                allowlist=allowlist,
                prefixes=("diff/site_0",),
                min_age_days=14.0,
                max_keep_bytes=4_000_000,
                apply=False,
                concurrency=1,
                check_boundary=False,
                now_utc=now,
            )
            self.assertEqual(deleted_batches, [])
            self.assertEqual(dry["kept_recent_objects"], 1)
            self.assertEqual(dry["kept_allowlisted_objects"], 1)
            self.assertEqual(dry["candidate_oversized_objects"], 1)
            self.assertEqual(dry["candidate_unreferenced_objects"], 1)
            self.assertEqual(dry["candidate_delete_objects"], 2)

            applied = await run_diff_gc(
                client=client,
                allowlist=allowlist,
                prefixes=("diff/site_0",),
                min_age_days=14.0,
                max_keep_bytes=4_000_000,
                apply=True,
                concurrency=1,
                delete_batch_size=10,
                post_check_sample=10,
                check_boundary=False,
                now_utc=now,
            )
            self.assertEqual(deleted_batches, [[oversized_key, unref_key]])
            self.assertEqual(applied["deleted_objects"], 2)
            self.assertEqual(applied["deleted_bytes"], 5_004_096)
            self.assertEqual(applied["delete_errors"], 0)
            self.assertEqual(applied["post_check_sample_size"], 1)
            self.assertEqual(applied["post_check_ok"], 1)
            self.assertEqual(head_paths, [f"/sitemap-monitor/{keep_key}"])
        finally:
            await client.close()


if __name__ == "__main__":
    unittest.main()
