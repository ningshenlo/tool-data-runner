from __future__ import annotations

import unittest

from ops.prune_sitemap_pg_history import parse_args, run_pg_prune


class _FakeCursor:
    def __init__(self, state: dict[str, object]) -> None:
        self.state = state
        self.rowcount = 0
        self._rows: list[tuple[object, ...]] = []

    def __enter__(self) -> _FakeCursor:
        return self

    def __exit__(self, *args: object) -> None:
        del args

    def execute(self, sql: str, params: tuple[object, ...] | list[object] = ()) -> None:
        normalized = " ".join(sql.split())
        self.state["executed"].append((normalized, params))
        if "FROM pg_stat_user_tables" in normalized:
            self._rows = [("sitemap_runs", 10, 0, 1024, "1024 bytes")]
            return
        if "FROM sitemap_runs WHERE created_at <" in normalized and normalized.startswith("SELECT COUNT(*)"):
            self._rows = [(int(self.state["runs_remaining"]),)]
            return
        if normalized.startswith("DELETE FROM sitemap_runs"):
            rem = int(self.state["runs_remaining"])
            take = min(rem, int(params[1]))
            self.state["runs_remaining"] = rem - take
            self.rowcount = take
            self._rows = []
            return
        if normalized.startswith("SELECT scan.id"):
            cursor_ts = int(params[2])
            cursor_id = str(params[4])
            limit = int(params[5])
            page = [
                row
                for row in self.state["scan_rows"]
                if (row[1] > cursor_ts or (row[1] == cursor_ts and row[0] > cursor_id))
            ][:limit]
            self._rows = page
            return
        if normalized.startswith("DELETE FROM sitemap_site_scans"):
            ids = set(params[0])  # type: ignore[arg-type]
            self.state["scan_rows"] = [r for r in self.state["scan_rows"] if r[0] not in ids]
            self.rowcount = len(ids)
            return
        if normalized.startswith("SELECT job.id"):
            cursor_ts = int(params[1])
            cursor_id = str(params[3])
            limit = int(params[4])
            page = [
                row
                for row in self.state["job_rows"]
                if (row[1] > cursor_ts or (row[1] == cursor_ts and row[0] > cursor_id))
            ][:limit]
            self._rows = page
            return
        if normalized.startswith("DELETE FROM sitemap_jobs"):
            ids = set(params[0])  # type: ignore[arg-type]
            self.state["job_rows"] = [r for r in self.state["job_rows"] if r[0] not in ids]
            self.rowcount = len(ids)
            return
        if "COUNT(*) FILTER (WHERE s.status = 'paused')" in normalized:
            self._rows = [(int(self.state["paused_stale"]), int(self.state["active_stale"]))]
            return
        if normalized.startswith("UPDATE sitemap_resources SET current_state_key = NULL"):
            total = int(self.state["paused_stale"]) + int(self.state["active_stale"])
            take = min(total, int(params[2]))
            self.state["paused_stale"] = 0
            self.state["active_stale"] = max(0, total - take)
            self.rowcount = take
            return
        raise AssertionError(f"Unexpected SQL in fake cursor: {normalized}")

    def fetchall(self) -> list[tuple[object, ...]]:
        return self._rows

    def fetchone(self) -> tuple[object, ...] | None:
        return self._rows[0] if self._rows else None


class _FakeConn:
    def __init__(self, state: dict[str, object]) -> None:
        self.state = state
        self.commits = 0
        self.rollbacks = 0

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self.state)

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1


class PruneSitemapPgHistoryTests(unittest.TestCase):
    def test_cli_validation(self) -> None:
        with self.assertRaises(SystemExit):
            parse_args(["--run-retention-days", "0"])
        with self.assertRaises(SystemExit):
            parse_args(["--sleep-ms", "-1"])
        args = parse_args(["--apply", "--null-stale-state-keys", "--run-batch-size", "1000"])
        self.assertTrue(args.apply)
        self.assertTrue(args.null_stale_state_keys)
        self.assertEqual(args.run_batch_size, 1000)

    def test_dry_run_makes_zero_mutations_and_apply_uses_keyset_and_updates_only(self) -> None:
        base_state = {
            "runs_remaining": 3,
            "scan_rows": [
                ("scan_1", 100, True),
                ("scan_2", 100, False),
                ("scan_3", 200, True),
            ],
            "job_rows": [
                ("job_1", 100, True),
                ("job_2", 200, False),
            ],
            "paused_stale": 2,
            "active_stale": 3,
            "executed": [],
        }

        dry_conn = _FakeConn(
            {
                **base_state,
                "scan_rows": list(base_state["scan_rows"]),
                "job_rows": list(base_state["job_rows"]),
                "executed": [],
            }
        )
        dry = run_pg_prune(
            dry_conn,
            apply=False,
            run_retention_days=7,
            scan_retention_days=30,
            job_retention_days=30,
            stale_resource_days=45,
            null_stale_state_keys=True,
            run_batch_size=2,
            scan_batch_size=2,
            job_batch_size=2,
            sleep_ms=0,
            now_ms=10_000_000_000,
        )
        self.assertEqual(dry_conn.commits, 0)
        self.assertEqual(dry["sitemap_runs"]["eligible"], 3)
        self.assertEqual(dry["sitemap_runs"]["deleted"], 0)
        self.assertEqual(dry["sitemap_site_scans"]["candidates_scanned"], 3)
        self.assertEqual(dry["sitemap_site_scans"]["eligible"], 2)
        self.assertEqual(dry["sitemap_jobs"]["eligible_currently_unreferenced"], 1)
        self.assertEqual(dry["stale_state_keys"]["nulled"], 0)
        self.assertFalse(
            any(
                sql.startswith(("DELETE ", "UPDATE "))
                for sql, _ in dry_conn.state["executed"]
            )
        )

        apply_conn = _FakeConn(
            {
                **base_state,
                "scan_rows": list(base_state["scan_rows"]),
                "job_rows": list(base_state["job_rows"]),
                "executed": [],
            }
        )
        applied = run_pg_prune(
            apply_conn,
            apply=True,
            run_retention_days=7,
            scan_retention_days=30,
            job_retention_days=30,
            stale_resource_days=45,
            null_stale_state_keys=True,
            run_batch_size=2,
            scan_batch_size=2,
            job_batch_size=2,
            sleep_ms=0,
            now_ms=10_000_000_000,
        )
        self.assertEqual(applied["sitemap_runs"]["deleted"], 3)
        self.assertEqual(applied["sitemap_site_scans"]["deleted"], 2)
        self.assertEqual(applied["sitemap_jobs"]["deleted"], 1)
        self.assertEqual(applied["stale_state_keys"]["nulled"], 5)
        self.assertFalse(
            any("DELETE FROM sitemap_resources" in sql for sql, _ in apply_conn.state["executed"])
        )


if __name__ == "__main__":
    unittest.main()
