#!/usr/bin/env python3
"""Migrate schema v19 -> v20: change projmodules PK to (projname, name),
add ast_projparams.module FK, add ast_projparams.is_parsed.

This script:
1. Checks current user_version == 19 (refuses otherwise)
2. Backs up the DB to migration/backups/
3. Recreates projmodules with composite PK
4. Copies data, adding projname from projpaths
5. Recreates ast_projparams with module FK and is_parsed
6. Sets user_version = 20

Usage:
    uv run python migration/migrate_19_to_20.py <db_path>
"""
from __future__ import annotations

import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
BACKUPS = HERE / "backups"


def main() -> int:
    if len(sys.argv) < 2:
        print(f"Usage: {sys.argv[0]} <db_path>", file=sys.stderr)
        return 1

    db_path = Path(sys.argv[1]).resolve()
    if not db_path.is_file():
        print(f"ERROR: {db_path} not found", file=sys.stderr)
        return 1

    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    ver = con.execute("PRAGMA user_version").fetchone()[0]
    if ver != 19:
        print(f"ERROR: expected schema v19, got v{ver}; "
              f"this script only migrates v19 -> v20", file=sys.stderr)
        con.close()
        return 1

    # Backup
    BACKUPS.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup = BACKUPS / f"{db_path.stem}_v19_{ts}{db_path.suffix}"
    shutil.copy2(db_path, backup)
    print(f"[migrate] backup: {backup}", file=sys.stderr)

    # Get the single projpaths.name (assuming one scan root per DB)
    projname = con.execute("SELECT name FROM projpaths LIMIT 1").fetchone()
    if not projname:
        print("[migrate] ERROR: projpaths is empty; cannot migrate",
              file=sys.stderr)
        con.close()
        return 1
    projname = projname["name"]

    # Recreate projmodules with composite PK
    con.execute("DROP TABLE IF EXISTS projmodules_new")
    con.execute("""
        CREATE TABLE projmodules_new (
            projname      TEXT NOT NULL,
            name          TEXT NOT NULL DEFAULT '.',
            relativepath  TEXT NOT NULL DEFAULT '.',
            descr         TEXT NOT NULL DEFAULT '',
            del           INTEGER NOT NULL DEFAULT 0,
            excl          INTEGER NOT NULL DEFAULT 0,
            dt            TEXT NOT NULL DEFAULT (datetime('now')),
            PRIMARY KEY (projname, name)
        )
    """)
    
    # Copy data from old projmodules
    old_rows = con.execute(
        "SELECT name, relativepath, descr, del, excl, dt FROM projmodules"
    ).fetchall()
    for r in old_rows:
        con.execute(
            "INSERT INTO projmodules_new "
            "(projname, name, relativepath, descr, del, excl, dt) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (projname, r["name"], r["relativepath"], r["descr"],
             r["del"], r["excl"], r["dt"]))
    
    con.execute("DROP TABLE projmodules")
    con.execute("ALTER TABLE projmodules_new RENAME TO projmodules")
    con.execute("CREATE INDEX IF NOT EXISTS ix_projmodules_relativepath "
                "ON projmodules(relativepath)")
    print(f"[migrate] recreated projmodules with PK (projname, name), "
          f"copied {len(old_rows)} row(s)", file=sys.stderr)

    # Recreate ast_projparams with module FK and is_parsed
    con.execute("DROP TABLE IF EXISTS ast_projparams_new")
    con.execute("""
        CREATE TABLE ast_projparams_new (
            projname      TEXT NOT NULL,
            module        TEXT NOT NULL DEFAULT '.',
            name          TEXT NOT NULL,
            value         TEXT NOT NULL DEFAULT '',
            default_value TEXT NOT NULL DEFAULT '',
            is_parsed     INTEGER NOT NULL DEFAULT 0,
            descr         TEXT NOT NULL DEFAULT '',
            dt            TEXT NOT NULL DEFAULT (datetime('now')),
            PRIMARY KEY (projname, module, name),
            FOREIGN KEY (projname, module) REFERENCES projmodules(projname, name)
        )
    """)
    
    # Copy data from old ast_projparams (if exists)
    try:
        old_ast = con.execute(
            "SELECT projname, name, value, default_value, descr, dt "
            "FROM ast_projparams"
        ).fetchall()
        for r in old_ast:
            con.execute(
                "INSERT INTO ast_projparams_new "
                "(projname, module, name, value, default_value, is_parsed, descr, dt) "
                "VALUES (?, '.', ?, ?, ?, 0, ?, ?)",
                (r["projname"], r["name"], r["value"], r["default_value"],
                 r["descr"], r["dt"]))
        print(f"[migrate] recreated ast_projparams with module FK, "
              f"copied {len(old_ast)} row(s)", file=sys.stderr)
    except sqlite3.OperationalError:
        # Table didn't exist in v19
        print("[migrate] ast_projparams did not exist in v19, created empty",
              file=sys.stderr)
    
    con.execute("DROP TABLE IF EXISTS ast_projparams")
    con.execute("ALTER TABLE ast_projparams_new RENAME TO ast_projparams")

    # Bump version
    con.execute("PRAGMA user_version = 20")
    con.commit()
    con.close()
    print("[migrate] done: schema v19 -> v20", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
