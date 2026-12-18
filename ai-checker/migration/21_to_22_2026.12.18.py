#!/usr/bin/env python3
"""Migrate schema v21 -> v22: allow kind='doxy' in llmruns.

Why: llmruns had CHECK (kind IN ('check','fix')), which blocks
    doxy.py from recording runs via db.llmrun_start(kind='doxy').

Fix: recreate llmruns with CHECK (kind IN ('check','fix','doxy'))
    and rebuild idx_llmruns_start.

Usage:
    uv run python migration/21_to_22_2026.12.18.py runsdata/check-ngutils.db
"""
from __future__ import annotations

import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
BACKUPS = HERE / "backups"

DDL_LLMRUNS_NEW = """
CREATE TABLE llmruns_new (
    runid           INTEGER PRIMARY KEY AUTOINCREMENT,
    kind            TEXT NOT NULL CHECK (kind IN ('check','fix','doxy')),
    actor           TEXT REFERENCES actors(name),
    url             TEXT NOT NULL,
    name            TEXT,
    start_time      TEXT NOT NULL,
    end_time        TEXT,
    status          TEXT NOT NULL DEFAULT 'running'
                    CHECK (status IN ('running','ok','failed')),
    in_tokens       INTEGER NOT NULL DEFAULT 0,
    out_tokens      INTEGER NOT NULL DEFAULT 0,
    requests        INTEGER NOT NULL DEFAULT 0,
    origin_chars    INTEGER NOT NULL DEFAULT 0,
    origin_lines    INTEGER NOT NULL DEFAULT 0,
    processed_chars INTEGER NOT NULL DEFAULT 0,
    processed_lines INTEGER NOT NULL DEFAULT 0,
    baseline_runid  INTEGER REFERENCES llmruns(runid)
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
    if ver != 21:
        con.close()
        return fail(f"expected schema v21, got v{ver}; "
                    f"this script only migrates v21 -> v22")

    # Backup BEFORE any change.
    BACKUPS.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup = BACKUPS / f"{db_path.stem}_v21_{ts}{db_path.suffix}"
    shutil.copy2(db_path, backup)
    print(f"[migrate] backup: {backup}", file=sys.stderr)

    before_cnt = con.execute("SELECT COUNT(*) FROM llmruns").fetchone()[0]
    print(f"[migrate] llmruns rows before: {before_cnt}", file=sys.stderr)

    con.execute("PRAGMA foreign_keys = OFF")
    con.execute("BEGIN IMMEDIATE")
    try:
        con.execute("DROP TABLE IF EXISTS llmruns_new")
        con.execute(DDL_LLMRUNS_NEW)
        con.execute("""
            INSERT INTO llmruns_new (
                runid, kind, actor, url, name, start_time, end_time, status,
                in_tokens, out_tokens, requests,
                origin_chars, origin_lines, processed_chars, processed_lines,
                baseline_runid
            )
            SELECT
                runid, kind, actor, url, name, start_time, end_time, status,
                in_tokens, out_tokens, requests,
                origin_chars, origin_lines, processed_chars, processed_lines,
                baseline_runid
            FROM llmruns
        """)
        con.execute("DROP TABLE llmruns")
        con.execute("ALTER TABLE llmruns_new RENAME TO llmruns")
        con.execute("CREATE INDEX IF NOT EXISTS idx_llmruns_start ON llmruns(start_time)")
        con.execute("COMMIT")
    except sqlite3.Error as exc:
        con.execute("ROLLBACK")
        con.close()
        return fail(f"migration transaction rolled back: {exc}")

    con.execute("PRAGMA foreign_keys = ON")

    after_cnt = con.execute("SELECT COUNT(*) FROM llmruns").fetchone()[0]
    if after_cnt != before_cnt:
        con.close()
        return fail(f"row count mismatch: before={before_cnt}, after={after_cnt}")

    violations = con.execute("PRAGMA foreign_key_check").fetchall()
    if violations:
        for v in violations[:5]:
            print(f"  FK violation: {dict(v)}", file=sys.stderr)
        con.close()
        return fail(f"{len(violations)} FK violation(s) after migration; "
                    f"user_version left at 21")

    con.execute("PRAGMA user_version = 22")
    con.close()
    print(f"[migrate] done: schema v21 -> v22 ({after_cnt} rows preserved)",
          file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


