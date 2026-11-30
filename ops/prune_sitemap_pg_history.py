from __future__ import annotations

import argparse
import json
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import psycopg

from ops.gc_sitemap_r2_state import _port_open, _resolve_env

_TARGET_TABLES = (
    "sitemap_runs",
    "sitemap_site_scans",
    "sitemap_jobs",
    "sitemap_resources",
)

TABLE_STATS_SQL = """
SELECT relname,
       n_live_tup,
       n_dead_tup,
       pg_total_relation_size(relid) AS total_bytes,
       pg_size_pretty(pg_total_relation_size(relid)) AS total_size
FROM pg_stat_user_tables
WHERE relname = ANY(%s)
ORDER BY relname
"""

PRUNABLE_RUNS_COUNT_SQL = """
SELECT COUNT(*)
FROM sitemap_runs
WHERE created_at < %s
  AND result IN ('failed', 'not_modified', 'semantic_unchanged')
"""

PRUNABLE_RUNS_DELETE_BATCH_SQL = """
DELETE FROM sitemap_runs
WHERE id IN (
    SELECT id
    FROM sitemap_runs
    WHERE created_at < %s
      AND result IN ('failed', 'not_modified', 'semantic_unchanged')
    ORDER BY created_at, id
    LIMIT %s
)
"""

SCAN_KEYSET_CANDIDATE_SQL = """
SELECT scan.id,
       scan.created_at,
       (
           NOT (
               scan.promoted_semantic_baseline = 1
               AND scan.comparability_status = 'baseline_invalid'
           )
           AND NOT EXISTS (
               SELECT 1
               FROM sitemap_sites site
               WHERE site.semantic_baseline_scan_id = scan.id
           )
           AND NOT EXISTS (
               SELECT 1
               FROM sitemap_runs run
               WHERE run.site_scan_id = scan.id
                 AND run.result IN ('baseline', 'changed')
           )
           AND NOT EXISTS (
               SELECT 1
               FROM sitemap_site_scans dependent
               WHERE dependent.baseline_scan_id = scan.id
                 AND dependent.created_at >= %s
           )
       ) AS eligible
FROM sitemap_site_scans scan
WHERE scan.created_at < %s
  AND scan.comparability_status NOT IN ('resource_set_changed', 'possible_migration')
  AND (
      scan.created_at > %s
      OR (scan.created_at = %s AND scan.id > %s)
  )
ORDER BY scan.created_at, scan.id
LIMIT %s
"""

JOB_KEYSET_CANDIDATE_SQL = """
SELECT job.id,
       job.updated_at,
       NOT EXISTS (
           SELECT 1
           FROM sitemap_site_scans scan
           WHERE scan.job_id = job.id
       ) AS eligible
FROM sitemap_jobs job
WHERE job.status IN ('succeeded', 'dead')
  AND job.updated_at < %s
  AND (
      job.updated_at > %s
      OR (job.updated_at = %s AND job.id > %s)
  )
ORDER BY job.updated_at, job.id
LIMIT %s
"""

STALE_STATE_COUNT_SQL = """
SELECT
    COUNT(*) FILTER (WHERE s.status = 'paused') AS paused_resources,
    COUNT(*) FILTER (
        WHERE s.status = 'active'
          AND (r.last_checked_at IS NULL OR r.last_checked_at < %s)
    ) AS stale_active_resources
FROM sitemap_resources r
JOIN sitemap_sites s ON s.id = r.site_id
WHERE r.current_state_key IS NOT NULL
  AND (
      s.status = 'paused'
      OR (s.status = 'active' AND (r.last_checked_at IS NULL OR r.last_checked_at < %s))
  )
"""

NULL_STALE_STATE_BATCH_SQL = """
UPDATE sitemap_resources
SET current_state_key = NULL,
    updated_at = %s
WHERE id IN (
    SELECT r.id
    FROM sitemap_resources r
    JOIN sitemap_sites s ON s.id = r.site_id
    WHERE r.current_state_key IS NOT NULL
      AND (
          s.status = 'paused'
          OR (s.status = 'active' AND (r.last_checked_at IS NULL OR r.last_checked_at < %s))
      )
    ORDER BY r.id
    LIMIT %s
)
"""


def collect_table_stats(conn: Any) -> list[dict[str, object]]:
    with conn.cursor() as cur:
        cur.execute(TABLE_STATS_SQL, (list(_TARGET_TABLES),))
        rows = cur.fetchall()
    return [
        {
            "table": str(row[0]),
            "n_live_tup": int(row[1]),
            "n_dead_tup": int(row[2]),
            "total_bytes": int(row[3]),
            "total_size": str(row[4]),
        }
        for row in rows
    ]


def _keyset_walk_and_delete(
    conn: Any,
    *,
    select_sql: str,
    table_name: str,
    cutoff_ms: int,
    batch_size: int,
    apply: bool,
    sleep_sec: float,
    extra_select_params: tuple[object, ...] = (),
) -> tuple[int, int, int]:
    """Walk an index-backed keyset window once; optionally delete eligible rows per batch."""
    if table_name not in {"sitemap_site_scans", "sitemap_jobs"}:
        raise ValueError(f"Unsupported table for keyset prune: {table_name}")
    scanned = 0
    eligible_total = 0
    deleted_total = 0
    cursor_ts = -1
    cursor_id = ""
    delete_sql = f"DELETE FROM {table_name} WHERE id = ANY(%s)"

    while True:
        with conn.cursor() as cur:
            cur.execute(
                select_sql,
                (*extra_select_params, cutoff_ms, cursor_ts, cursor_ts, cursor_id, batch_size),
            )
            rows = cur.fetchall()
        if not rows:
            if not apply:
                conn.rollback()
            break
        scanned += len(rows)
        cursor_ts = int(rows[-1][1])
        cursor_id = str(rows[-1][0])
        eligible_ids = [str(row[0]) for row in rows if bool(row[2])]
        eligible_total += len(eligible_ids)
        if apply and eligible_ids:
            with conn.cursor() as cur:
                cur.execute(delete_sql, (eligible_ids,))
                deleted_total += int(cur.rowcount or 0)
            conn.commit()
            if sleep_sec > 0:
                time.sleep(sleep_sec)
        elif not apply:
            conn.rollback()
        if len(rows) < batch_size:
            break

    return scanned, eligible_total, deleted_total


def run_pg_prune(
    conn: Any,
    *,
    apply: bool,
    run_retention_days: int,
    scan_retention_days: int,
    job_retention_days: int,
    stale_resource_days: int,
    null_stale_state_keys: bool,
    run_batch_size: int,
    scan_batch_size: int,
    job_batch_size: int,
    sleep_ms: int,
    now_ms: int | None = None,
) -> dict[str, object]:
    if min(run_retention_days, scan_retention_days, job_retention_days, stale_resource_days) <= 0:
        raise ValueError("Retention days must be positive.")
    if min(run_batch_size, scan_batch_size, job_batch_size) <= 0:
        raise ValueError("Batch sizes must be positive.")
    if sleep_ms < 0:
        raise ValueError("sleep_ms cannot be negative.")

    started_utc = datetime.now(timezone.utc)
    now_epoch_ms = int(started_utc.timestamp() * 1000) if now_ms is None else now_ms
    run_cutoff_ms = max(0, now_epoch_ms - run_retention_days * 86_400_000)
    scan_cutoff_ms = max(0, now_epoch_ms - scan_retention_days * 86_400_000)
    job_cutoff_ms = max(0, now_epoch_ms - job_retention_days * 86_400_000)
    stale_cutoff_ms = max(0, now_epoch_ms - stale_resource_days * 86_400_000)
    sleep_sec = sleep_ms / 1000.0

    before_stats = collect_table_stats(conn)
    conn.rollback()

    # 1. sitemap_runs
    runs_deleted = 0
    runs_batches = 0
    with conn.cursor() as cur:
        cur.execute(PRUNABLE_RUNS_COUNT_SQL, (run_cutoff_ms,))
        runs_eligible = int(cur.fetchone()[0])
    conn.rollback()

    if apply and runs_eligible > 0:
        while True:
            with conn.cursor() as cur:
                cur.execute(PRUNABLE_RUNS_DELETE_BATCH_SQL, (run_cutoff_ms, run_batch_size))
                affected = int(cur.rowcount or 0)
            conn.commit()
            if affected == 0:
                break
            runs_deleted += affected
            runs_batches += 1
            if sleep_sec > 0:
                time.sleep(sleep_sec)

    # 2. sitemap_site_scans (keyset walk breaks >30d baseline_scan_id chains)
    scans_scanned, scans_eligible, scans_deleted = _keyset_walk_and_delete(
        conn,
        select_sql=SCAN_KEYSET_CANDIDATE_SQL,
        table_name="sitemap_site_scans",
        cutoff_ms=scan_cutoff_ms,
        batch_size=scan_batch_size,
        apply=apply,
        sleep_sec=sleep_sec,
        extra_select_params=(scan_cutoff_ms,),
    )

    # 3. sitemap_jobs (run after scans so freshly unreferenced jobs are eligible)
    jobs_scanned, jobs_eligible, jobs_deleted = _keyset_walk_and_delete(
        conn,
        select_sql=JOB_KEYSET_CANDIDATE_SQL,
        table_name="sitemap_jobs",
        cutoff_ms=job_cutoff_ms,
        batch_size=job_batch_size,
        apply=apply,
        sleep_sec=sleep_sec,
    )

    # 4. Optional stale/paused resource current_state_key nulling
    paused_state_eligible = 0
    stale_active_state_eligible = 0
    stale_state_nulled = 0
    if null_stale_state_keys:
        with conn.cursor() as cur:
            cur.execute(STALE_STATE_COUNT_SQL, (stale_cutoff_ms, stale_cutoff_ms))
            row = cur.fetchone()
            paused_state_eligible = int(row[0] or 0)
            stale_active_state_eligible = int(row[1] or 0)
        conn.rollback()
        if apply and (paused_state_eligible + stale_active_state_eligible) > 0:
            while True:
                with conn.cursor() as cur:
                    cur.execute(
                        NULL_STALE_STATE_BATCH_SQL,
                        (now_epoch_ms, stale_cutoff_ms, 1000),
                    )
                    affected = int(cur.rowcount or 0)
                conn.commit()
                if affected == 0:
                    break
                stale_state_nulled += affected
                if sleep_sec > 0:
                    time.sleep(sleep_sec)

    after_stats = collect_table_stats(conn)
    conn.rollback()

    return {
        "mode": "apply" if apply else "dry_run",
        "started_at_utc": started_utc.isoformat(),
        "finished_at_utc": datetime.now(timezone.utc).isoformat(),
        "cutoffs_ms": {
            "run_cutoff_ms": run_cutoff_ms,
            "scan_cutoff_ms": scan_cutoff_ms,
            "job_cutoff_ms": job_cutoff_ms,
            "stale_cutoff_ms": stale_cutoff_ms,
        },
        "retention_days": {
            "runs": run_retention_days,
            "scans": scan_retention_days,
            "jobs": job_retention_days,
            "stale_resources": stale_resource_days,
        },
        "sitemap_runs": {
            "eligible": runs_eligible,
            "deleted": runs_deleted,
            "batches": runs_batches,
        },
        "sitemap_site_scans": {
            "candidates_scanned": scans_scanned,
            "eligible": scans_eligible,
            "deleted": scans_deleted,
        },
        "sitemap_jobs": {
            "candidates_scanned": jobs_scanned,
            "eligible_currently_unreferenced": jobs_eligible,
            "deleted": jobs_deleted,
        },
        "stale_state_keys": {
            "enabled": null_stale_state_keys,
            "paused_eligible": paused_state_eligible,
            "stale_active_eligible": stale_active_state_eligible,
            "nulled": stale_state_nulled,
        },
        "table_stats_before": before_stats,
        "table_stats_after": after_stats,
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Batched PostgreSQL history maintenance for sitemap_* tables."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Count eligible rows only (default)")
    mode.add_argument("--apply", action="store_true", help="Execute batched deletes/updates")
    parser.add_argument("--env-file", default=".env", help="Path to .env file")
    parser.add_argument("--dev-vars", default="", help="Optional .dev.vars fallback for SIGPIK_DEV_DATABASE_URL")
    parser.add_argument("--database-url", default="", help="Explicit PostgreSQL connection URL")
    parser.add_argument("--run-retention-days", type=int, default=7)
    parser.add_argument("--scan-retention-days", type=int, default=30)
    parser.add_argument("--job-retention-days", type=int, default=30)
    parser.add_argument("--stale-resource-days", type=int, default=45)
    parser.add_argument(
        "--null-stale-state-keys",
        action="store_true",
        help="Set current_state_key=NULL on paused sites and unchecked active resources older than --stale-resource-days",
    )
    parser.add_argument("--run-batch-size", type=int, default=5000)
    parser.add_argument("--scan-batch-size", type=int, default=2000)
    parser.add_argument("--job-batch-size", type=int, default=2000)
    parser.add_argument("--sleep-ms", type=int, default=50)
    parser.add_argument("--report-out", default="", help="Write JSON receipt to this file")
    args = parser.parse_args(argv)
    if min(args.run_retention_days, args.scan_retention_days, args.job_retention_days, args.stale_resource_days) <= 0:
        parser.error("retention days must be positive")
    if min(args.run_batch_size, args.scan_batch_size, args.job_batch_size) <= 0:
        parser.error("batch sizes must be positive")
    if args.sleep_ms < 0:
        parser.error("--sleep-ms cannot be negative")
    return args


def _execute_with_optional_tunnel(args: argparse.Namespace) -> dict[str, object]:
    env_path = Path(args.env_file).expanduser() if args.env_file else None
    dev_vars_path = Path(args.dev_vars).expanduser() if args.dev_vars else None
    cfg = _resolve_env(env_path, dev_vars_path)

    database_url = (
        args.database_url.strip()
        or cfg.get("DATABASE_URL", "").strip()
        or cfg.get("SIGPIK_DATABASE_URL", "").strip()
        or cfg.get("SIGPIK_DEV_DATABASE_URL", "").strip()
    )
    if not database_url:
        raise SystemExit("Missing PostgreSQL URL (provide --database-url, DATABASE_URL, or --dev-vars).")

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
            return run_pg_prune(
                conn,
                apply=bool(args.apply),
                run_retention_days=args.run_retention_days,
                scan_retention_days=args.scan_retention_days,
                job_retention_days=args.job_retention_days,
                stale_resource_days=args.stale_resource_days,
                null_stale_state_keys=bool(args.null_stale_state_keys),
                run_batch_size=args.run_batch_size,
                scan_batch_size=args.scan_batch_size,
                job_batch_size=args.job_batch_size,
                sleep_ms=args.sleep_ms,
            )
    finally:
        if tunnel_proc is not None:
            tunnel_proc.terminate()
            try:
                tunnel_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                tunnel_proc.kill()


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    receipt = _execute_with_optional_tunnel(args)
    if args.report_out:
        out_path = Path(args.report_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            json.dumps(receipt, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    print(json.dumps(receipt, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
