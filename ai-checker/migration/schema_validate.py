#!/usr/bin/env python3
"""Validate a target SQLite DB against config/check.sql via db_diff.py --no-params.

Usage:
    uv run python migration/schema_validate.py <target.db> [--sql config/check.sql] [--ddl-only]
"""
from __future__ import annotations

import argparse
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
AI_ROOT = HERE.parent
DEFAULT_SQL = AI_ROOT / "config" / "check.sql"


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Validate target SQLite DB against config/check.sql."
    )
    ap.add_argument("target", help="target DB path or project name (e.g. ngutils)")
    ap.add_argument("--sql", default=str(DEFAULT_SQL),
                    help="reference schema SQL (default: config/check.sql)")
    ap.add_argument("--ddl-only", action="store_true",
                    help="check DDL only, skip reference data tables")
    args = ap.parse_args()

    sql_path = Path(args.sql).resolve()
    if not sql_path.is_file():
        sys.exit(f"ERROR: schema SQL not found: {sql_path}")

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_db = Path(tmpdir) / "check_from_sql.db"
        con = sqlite3.connect(tmp_db)
        con.executescript(sql_path.read_text(encoding="utf-8"))
        con.close()

        cmd = [
            sys.executable, str(HERE / "db_diff.py"),
            args.target, str(tmp_db), "--no-params",
        ]
        if args.ddl_only:
            cmd.append("--ddl-only")
        return subprocess.run(cmd, check=False).returncode


if __name__ == "__main__":
    raise SystemExit(main())
