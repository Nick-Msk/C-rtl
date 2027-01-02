#!/usr/bin/env python3
"""Migrate schema v26 -> v27: languages, projfilelanguage,
normalize projfiletypes + add lang column.

Usage:
    uv run python migration/26_to_27_2027.01.02.py runsdata/check-ngutils.db
"""
from __future__ import annotations

import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
BACKUPS = HERE / "backups"

# Язык по расширению: что не попало — NULL (определяется по имени/дефолту)
EXT_LANG = {
    ".c": "c", ".h": "c",
    ".cc": "cpp", ".cpp": "cpp", ".cxx": "cpp",
    ".hpp": "cpp", ".hxx": "cpp", ".inl": "cpp",
    ".mk": "make", "GNUmakefile": "make", "Makefile": "make",
    "Makefile.common": "make", "makefile": "make",
}

LANGS = [
    ("c",    "C (ISO C11/C23)"),
    ("cpp",  "C++ (ISO C++17/20/23)"),
    ("make", "GNU Make build scripts"),
    ("python", "Python 3"),
    ("markdown", "Markdown documentation"),
    ("text", "Plain text"),
]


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
    if ver != 26:
        con.close()
        return fail(f"expected schema v26, got v{ver}")

    # ── preflight ───────────────────────────────────────────────
    if con.execute("SELECT 1 FROM sqlite_master WHERE name='languages'").fetchone():
        con.close()
        return fail("languages already exists — nothing to migrate")

    BACKUPS.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup = BACKUPS / f"{db_path.stem}_v26_{ts}{db_path.suffix}"
    shutil.copy2(db_path, backup)
    print(f"[migrate] backup: {backup}", file=sys.stderr)

    con.execute("PRAGMA foreign_keys = ON")
    con.execute("BEGIN IMMEDIATE")
    try:
        now = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")

        # 1. languages
        con.execute("""
            CREATE TABLE languages (
                name  TEXT PRIMARY KEY,
                descr TEXT,
                dt    TEXT NOT NULL
            )
        """)
        for name, descr in LANGS:
            con.execute("INSERT INTO languages (name, descr, dt) VALUES (?,?,?)",
                        (name, descr, now))

        # 2. Нормализуем projfiletypes: разбиваем запятые, добавляем lang
        old_rows = con.execute(
            "SELECT type, extension, descr, dt FROM projfiletypes").fetchall()
        con.execute("DROP TABLE projfiletypes")
        con.execute("""
            CREATE TABLE projfiletypes (
                type      TEXT NOT NULL,
                extension TEXT NOT NULL,
                lang      TEXT REFERENCES languages(name),
                descr     TEXT,
                dt        TEXT NOT NULL,
                UNIQUE(type, extension)
            )
        """)
        for r in old_rows:
            for ext in (e.strip() for e in r["extension"].split(",") if e.strip()):
                lang = EXT_LANG.get(ext)
                con.execute(
                    "INSERT INTO projfiletypes (type, extension, lang, descr, dt) "
                    "VALUES (?,?,?,?,?)",
                    (r["type"], ext, lang, r["descr"], r["dt"]))

        # 3. projfilelanguage — переопределение на уровне файла
        con.execute("""
            CREATE TABLE projfilelanguage (
                projname TEXT NOT NULL,
                module   TEXT NOT NULL,
                name     TEXT NOT NULL,
                lang     TEXT NOT NULL REFERENCES languages(name),
                descr    TEXT,
                dt       TEXT NOT NULL,
                PRIMARY KEY (projname, module, name)
            )
        """)

        con.execute("COMMIT")
    except sqlite3.Error as exc:
        con.execute("ROLLBACK")
        con.close()
        return fail(f"migration rolled back: {exc}")

    violations = con.execute("PRAGMA foreign_key_check").fetchall()
    if violations:
        for v in violations[:5]:
            print(f"  FK violation: {tuple(v)}", file=sys.stderr)
        con.close()
        return fail(f"{len(violations)} FK violation(s)")

    con.execute("PRAGMA user_version = 27")
    n = con.execute("SELECT COUNT(*) FROM projfiletypes").fetchone()[0]
    con.close()
    print(f"[migrate] done: v26 -> v27 ({n} normalized ext rows)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())