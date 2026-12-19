#!/usr/bin/env python3
"""Migrate schema v22 -> v23: report.project -> module, -excluded_dirs, +engine.

Why: unify report table around (module, engine, run_id) and backfill
    report.engine from existing issue rows.

Fix: recreate report as report_new with UNIQUE (module, engine, run_id),
    copy data, swap tables, and verify foreign keys.

Usage:
    uv run python migration/22_to_23_2026.12.19.py runsdata/check-ngutils.db
"""
from __future__ import annotations

import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
BACKUPS = HERE / "backups"

DDL_REPORT_NEW = """
CREATE TABLE report_new (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    module          TEXT NOT NULL,
    engine          TEXT NOT NULL DEFAULT 'chunk',
    run_id          INTEGER REFERENCES llmruns(runid),
    base_sha        TEXT REFERENCES base_commit(sha),
    model           TEXT,
    kind            TEXT NOT NULL DEFAULT 'full',
    started         TEXT,
    duration_s      REAL,
    baseline_branch TEXT,
    dt              TEXT NOT NULL,
    path            TEXT,
    UNIQUE (module, engine, run_id)
);
"""


def fail(msg: str) -> int:
    print(f"ERROR: {msg}", file=sys.stderr)
    return 1


def main() -> int:
    if len(sys.argv) < 2:
        print(f"Usage: {sys.argv[0]} <db_path>", file=sys.stderr)
        return 1
    db_path = Path(sys.argv[1]).resolve()
    if not db_path.is_file():
        return fail(f"{db_path} not found")

    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    con.isolation_level = None

    ver = con.execute("PRAGMA user_version").fetchone()[0]
    if ver != 22:
        con.close()
        return fail(f"expected schema v22, got v{ver}; "
                    f"this script only migrates v22 -> v23")

    # Backup BEFORE any change.
    BACKUPS.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup = BACKUPS / f"{db_path.stem}_v22_{ts}{db_path.suffix}"
    shutil.copy2(db_path, backup)
    print(f"[migrate] backup: {backup}", file=sys.stderr)

    before_cnt = con.execute("SELECT COUNT(*) FROM report").fetchone()[0]
    print(f"[migrate] report rows before: {before_cnt}", file=sys.stderr)

    con.execute("PRAGMA foreign_keys = OFF")
    con.execute("BEGIN IMMEDIATE")
    try:
        con.execute("DROP VIEW IF EXISTS issue_history_full")
        con.execute("DROP TABLE IF EXISTS report_new")
        con.execute(DDL_REPORT_NEW)
        con.execute("""
            INSERT INTO report_new (
                id, module, engine, run_id, base_sha, model, kind,
                started, duration_s, baseline_branch, dt, path
            )
            SELECT
                r.id,
                r.project,
                COALESCE((
                    SELECT i.engine FROM issue i
                    WHERE i.report_id = r.id
                      AND i.engine IS NOT NULL AND i.engine != ''
                    ORDER BY i.id DESC LIMIT 1
                ), 'chunk'),
                r.run_id,
                r.base_sha,
                r.model,
                r.kind,
                r.started,
                r.duration_s,
                r.baseline_branch,
                r.dt,
                r.path
            FROM report r
        """)
        con.execute("DROP TABLE report")
        con.execute("ALTER TABLE report_new RENAME TO report")
        con.execute("""
            CREATE VIEW issue_history_full AS
            SELECT h.id, h.dt, r.module,
                   i.runid || '/' || i.chunk_id || '/' || i.local_id AS key,
                   h.old_status, h.new_status,
                   h.old_fix_branch, h.new_fix_branch,
                   h.old_fix_commit, h.new_fix_commit,
                   h.merge_commit, h.reason
            FROM issue_history h
            JOIN issue  i ON i.id = h.issue_id
            JOIN report r ON r.id = i.report_id
        """)
        con.execute("COMMIT")

    except sqlite3.Error as exc:
        con.execute("ROLLBACK")
        con.close()
        return fail(f"migration transaction rolled back: {exc}")

    con.execute("PRAGMA foreign_keys = ON")

    after_cnt = con.execute("SELECT COUNT(*) FROM report").fetchone()[0]
    if after_cnt != before_cnt:
        con.close()
        return fail(f"row count mismatch: before={before_cnt}, after={after_cnt}")

    violations = con.execute("PRAGMA foreign_key_check").fetchall()
    if violations:
        for v in violations[:5]:
            print(f"  FK violation: {dict(v)}", file=sys.stderr)
        con.close()
        return fail(f"{len(violations)} FK violation(s) after migration; "
                    f"user_version left at 22")

    con.execute("PRAGMA user_version = 23")
    con.close()
    print(f"[migrate] done: schema v22 -> v23 ({after_cnt} rows preserved)",
          file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


