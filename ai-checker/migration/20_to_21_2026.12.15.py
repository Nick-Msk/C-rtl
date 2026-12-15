#!/usr/bin/env python3
"""Migrate schema v20 -> v21: make projmodules.name UNIQUE.

Why: v19->v20 changed projmodules PK to (projname, name). That left
    projfiles.module REFERENCES projmodules(name)
pointing at a non-unique parent key, so SQLite raises 'foreign key
mismatch' on any projfiles DML with PRAGMA foreign_keys=ON.

Fix: a UNIQUE index on projmodules(name). SQLite accepts a UNIQUE index
as a FK parent key, so NO table recreation is needed — same pattern the
schema already uses for projpaths.name (ux_projpaths_name).

Refuses to run when duplicate names exist: they need a human decision.

Usage:
    uv run python migration/20_to_21_2026.12.15.py runsdata/check-ngutils.db
"""
from __future__ import annotations

import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
BACKUPS = HERE / "backups"
INDEX = "ux_projmodules_name"


def fail(msg: str) -> int:
    print(f"ERROR: {msg}", file=sys.stderr)
    return 1


def probe_fk(con: sqlite3.Connection) -> str | None:
    """Insert+rollback a projfiles row: the only reliable way to see
    'foreign key mismatch' (PRAGMA foreign_key_check reports violations,
    not schema validity). Returns an error string, or None when valid."""
    row = con.execute("SELECT type, module, dt FROM projfiles LIMIT 1").fetchone()
    if row is None:
        return None                      # empty table: nothing to probe
    con.execute("BEGIN IMMEDIATE")
    try:
        con.execute(
            "INSERT INTO projfiles (name, type, module, dt) "
            "VALUES ('__fk_probe__', ?, ?, ?)",
            (row["type"], row["module"], row["dt"]))
    except sqlite3.Error as exc:
        return str(exc)
    finally:
        con.execute("ROLLBACK")
    return None


def main() -> int:
    if len(sys.argv) < 2:
        print(f"Usage: {sys.argv[0]} <db_path>", file=sys.stderr)
        return 1
    db_path = Path(sys.argv[1]).resolve()
    if not db_path.is_file():
        return fail(f"{db_path} not found")

    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    con.isolation_level = None           # explicit transaction control
    con.execute("PRAGMA foreign_keys = ON")

    ver = con.execute("PRAGMA user_version").fetchone()[0]
    if ver != 20:
        con.close()
        return fail(f"expected schema v20, got v{ver}; "
                    f"this script only migrates v20 -> v21")

    # Backup BEFORE any change.
    BACKUPS.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup = BACKUPS / f"{db_path.stem}_v20_{ts}{db_path.suffix}"
    shutil.copy2(db_path, backup)
    print(f"[migrate] backup: {backup}", file=sys.stderr)

    # Duplicates would make the index impossible — refuse, list them.
    dups = con.execute(
        "SELECT name, count(*) AS n, group_concat(projname) AS roots "
        "FROM projmodules GROUP BY name HAVING n > 1").fetchall()
    if dups:
        con.close()
        for r in dups:
            print(f"  duplicate module name {r['name']!r} ×{r['n']} "
                  f"in roots: {r['roots']}", file=sys.stderr)
        return fail(f"{len(dups)} duplicate name(s) in projmodules; "
                    f"resolve by hand (rename or merge), then re-run")

    # Show the defect we are about to fix, for the audit trail.
    before = probe_fk(con)
    if before:
        print(f"[migrate] before: projfiles FK broken — {before}",
              file=sys.stderr)

    con.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS {INDEX} "
                f"ON projmodules(name)")
    uniq = {r["name"]: r["unique"]
            for r in con.execute("PRAGMA index_list(projmodules)")}
    if not uniq.get(INDEX):
        con.close()
        return fail(f"{INDEX} exists but is NOT unique — drop it and re-run")
    print(f"[migrate] created UNIQUE index {INDEX} on projmodules(name)",
          file=sys.stderr)

    after = probe_fk(con)
    if after:
        con.close()
        return fail(f"projfiles FK still broken after the index: {after}; "
                    f"user_version left at 20 (index is idempotent, re-run safe)")
    print("[migrate] after: projfiles FK valid", file=sys.stderr)

    violations = con.execute("PRAGMA foreign_key_check").fetchall()
    if violations:
        print(f"[migrate] WARN: {len(violations)} existing FK violation(s) "
              f"— inspect with PRAGMA foreign_key_check", file=sys.stderr)

    con.execute("PRAGMA user_version = 21")
    con.close()
    print("[migrate] done: schema v20 -> v21", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

