#!/usr/bin/env python3
"""Refill a SQLite DB into a fresh schema built from config/check.sql.

Preserves all rows and primary keys across common columns, disables triggers
during copy (so audit triggers like issue_history_insert do not duplicate rows),
validates foreign keys + schema_validate.py, and atomically replaces the target
DB after taking a timestamped backup in migration/backups/.

Usage:
    uv run python migration/refill.py <target.db> [--sql config/check.sql] [--dry-run]
"""
from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
AI_ROOT = HERE.parent
RUNS = AI_ROOT / "runsdata"
BACKUPS = HERE / "backups"
DEFAULT_SQL = AI_ROOT / "config" / "check.sql"


def resolve_target(arg: str) -> Path:
    for cand in (Path(arg), RUNS / arg, RUNS / f"check-{arg}.db", RUNS / f"{arg}.db"):
        if cand.is_file():
            return cand.resolve()
    sys.exit(f"ERROR: target db not found: {arg}")


def _tables(con: sqlite3.Connection) -> list[str]:
    rows = con.execute(
        "SELECT name FROM sqlite_master "
        "WHERE type='table' AND name NOT LIKE 'sqlite_%' "
        "ORDER BY name"
    ).fetchall()
    return [r[0] for r in rows]


def _cols(con: sqlite3.Connection, table: str) -> list[str]:
    return [r[1] for r in con.execute(f'PRAGMA table_info("{table}")')]


def refill_db(target: Path, sql_path: Path, *, dry_run: bool = False) -> int:
    sql_text = sql_path.read_text(encoding="utf-8")

    # 1. Свернуть WAL исходной БД и снять бэкап (если не dry-run)
    src_con = sqlite3.connect(target)
    src_con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    src_tables = set(_tables(src_con))
    src_cols_map = {t: set(_cols(src_con, t)) for t in src_tables}
    src_counts = {
        t: src_con.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
        for t in src_tables
    }
    src_con.close()

    if not dry_run:
        BACKUPS.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup = BACKUPS / f"{target.stem}_refill_{ts}{target.suffix}"
        shutil.copy2(target, backup)
        print(f"[refill] backup: {backup}")

    # 2. Создаём временную чистую БД рядом с целевой (одна ФС для os.replace)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.stem}_refill_", suffix=".db", dir=target.parent
    )
    os.close(fd)
    tmp_path = Path(tmp_name)

    try:
        dst = sqlite3.connect(tmp_path)
        dst.isolation_level = None
        dst.executescript(sql_text)
        dst_tables = _tables(dst)

        # Отключаем триггеры (чтобы не дублировать issue_history) и FK на время перелива
        triggers = dst.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='trigger'"
        ).fetchall()
        for tname, _ in triggers:
            dst.execute(f'DROP TRIGGER "{tname}"')

        dst.execute("PRAGMA foreign_keys = OFF")
        dst.execute("ATTACH DATABASE ? AS src", (str(target),))
        dst.execute("BEGIN IMMEDIATE")

        copied_tables = 0
        for table in dst_tables:
            if table not in src_tables:
                print(f"  [skip] {table}: new table in schema")
                continue
            d_cols = _cols(dst, table)
            common = [c for c in d_cols if c in src_cols_map[table]]
            if not common:
                print(f"  [skip] {table}: no common columns")
                continue
            cols_sql = ", ".join(f'"{c}"' for c in common)
            dst.execute(
                f'INSERT INTO main."{table}" ({cols_sql}) '
                f'SELECT {cols_sql} FROM src."{table}"'
            )
            n_dst = dst.execute(f'SELECT COUNT(*) FROM main."{table}"').fetchone()[0]
            n_src = src_counts[table]
            if n_dst != n_src:
                raise RuntimeError(
                    f"row count mismatch in {table}: src={n_src}, dst={n_dst}"
                )
            print(f"  [ok]   {table:<24} {n_dst} row(s)")
            copied_tables += 1

        # Переносим счётчики AUTOINCREMENT (sqlite_sequence), если есть
        has_seq_src = dst.execute(
            "SELECT 1 FROM src.sqlite_master WHERE type='table' AND name='sqlite_sequence'"
        ).fetchone()
        has_seq_dst = dst.execute(
            "SELECT 1 FROM main.sqlite_master WHERE type='table' AND name='sqlite_sequence'"
        ).fetchone()
        if has_seq_src and has_seq_dst:
            dst.execute("DELETE FROM main.sqlite_sequence")
            dst.execute(
                "INSERT INTO main.sqlite_sequence (name, seq) "
                "SELECT name, seq FROM src.sqlite_sequence"
            )

        dst.execute("COMMIT")
        dst.execute("DETACH DATABASE src")

        # Возвращаем триггеры на место
        for _, tsql in triggers:
            if tsql:
                dst.execute(tsql)

        # Проверяем целостность и FK
        dst.execute("PRAGMA foreign_keys = ON")
        fk_err = dst.execute("PRAGMA foreign_key_check").fetchall()
        if fk_err:
            for row in fk_err[:10]:
                print(f"  FK violation: {tuple(row)}", file=sys.stderr)
            raise RuntimeError(f"{len(fk_err)} foreign key violation(s) after refill")

        ic = dst.execute("PRAGMA integrity_check").fetchone()[0]
        if ic != "ok":
            raise RuntimeError(f"integrity_check failed: {ic}")

        dst.close()

        # 3. Приёмка через schema_validate.py --ddl-only
        val = subprocess.run(
            [sys.executable, str(HERE / "schema_validate.py"),
             str(tmp_path), "--sql", str(sql_path), "--ddl-only"],
            check=False,
        )
        if val.returncode != 0:
            raise RuntimeError("schema_validate.py failed on refilled DB")

        if dry_run:
            print(f"[refill] dry-run succeeded ({copied_tables} tables verified), target untouched")
            tmp_path.unlink(missing_ok=True)
            return 0

        # 4. Атомарная замена целевой БД + чистка старых -wal/-shm
        for suffix in ("-wal", "-shm"):
            Path(f"{target}{suffix}").unlink(missing_ok=True)
        os.replace(tmp_path, target)
        print(f"[refill] done: {target} ({copied_tables} tables)")
        return 0

    except Exception as exc:  # noqa: BLE001
        tmp_path.unlink(missing_ok=True)
        print(f"ERROR: refill aborted: {exc}", file=sys.stderr)
        return 1


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Refill a SQLite DB into clean DDL from config/check.sql."
    )
    ap.add_argument("target", help="target DB path or project name (e.g. ngutils)")
    ap.add_argument("--sql", default=str(DEFAULT_SQL),
                    help="reference schema SQL (default: config/check.sql)")
    ap.add_argument("--dry-run", action="store_true",
                    help="build and validate refilled DB without replacing target")
    args = ap.parse_args()

    target = resolve_target(args.target)
    sql_path = Path(args.sql).resolve()
    if not sql_path.is_file():
        sys.exit(f"ERROR: schema SQL not found: {sql_path}")

    return refill_db(target, sql_path, dry_run=args.dry_run)


if __name__ == "__main__":
    raise SystemExit(main())
