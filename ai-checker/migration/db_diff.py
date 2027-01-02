#!/usr/bin/env python3
"""Compare a project DB against a reference DB (schema DDL + reference data).

Usage:
    uv run python migration/db_diff.py <target.db> [template.db] [--no-params] [--ddl-only]

Read-only. Compares:
  1. Full DDL structure: user_version, tables, columns (type, notnull, default, pk),
     foreign keys, indexes, triggers, plus PRAGMA foreign_key_check & integrity_check.
  2. Reference data: `params` (unless --no-params) plus every table listed in
     the template's `data_transfer` (unless --ddl-only).

Exit code: 0 = identical, 2 = differences found, 1 = error.
"""
from __future__ import annotations

import argparse
import re
import sqlite3
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
AI_ROOT = HERE.parent
RUNS = AI_ROOT / "runsdata"
DEFAULT_TEMPLATE = RUNS / "check.db"


def connect_ro(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def resolve_target(arg: str) -> Path:
    for cand in (Path(arg), RUNS / arg, RUNS / f"check-{arg}.db", RUNS / f"{arg}.db"):
        if cand.is_file():
            return cand
    sys.exit(f"ERROR: target db not found: {arg} "
             f"(also tried {RUNS / arg}, {RUNS / ('check-' + arg + '.db')}, {RUNS / (arg + '.db')})")


def _norm_sql(sql: str | None) -> str:
    if not sql:
        return ""
    s = re.sub(r"--[^\n]*", "", sql)
    return re.sub(r"\s+", " ", s).strip()


def _tables(con: sqlite3.Connection) -> set[str]:
    rows = con.execute(
        "SELECT name FROM sqlite_master "
        "WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    return {r[0] for r in rows}


def _col_info(con: sqlite3.Connection, table: str) -> dict[str, tuple]:
    out: dict[str, tuple] = {}
    for r in con.execute(f'PRAGMA table_info("{table}")'):
        out[r[1]] = (r[2].upper(), r[3], r[4], r[5])
    return out


def _fk_info(con: sqlite3.Connection, table: str) -> set[tuple]:
    out: set[tuple] = set()
    for r in con.execute(f'PRAGMA foreign_key_list("{table}")'):
        out.add((r[2], r[3], r[4], r[5], r[6]))
    return out


def _index_info(con: sqlite3.Connection, table: str) -> dict[str, tuple]:
    out: dict[str, tuple] = {}
    for r in con.execute(f'PRAGMA index_list("{table}")'):
        idx_name, unique, origin, partial = r[1], r[2], r[3], r[4]
        if origin == "pk":
            continue
        cols = tuple(c[2] for c in con.execute(f'PRAGMA index_info("{idx_name}")'))
        sql_row = con.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' AND name=?",
            (idx_name,),
        ).fetchone()
        out[idx_name] = (unique, partial, cols, _norm_sql(sql_row[0] if sql_row else ""))
    return out


def _triggers(con: sqlite3.Connection) -> dict[str, str]:
    rows = con.execute(
        "SELECT name, sql FROM sqlite_master WHERE type='trigger'"
    ).fetchall()
    return {r[0]: _norm_sql(r[1]) for r in rows}


def diff_ddl(tcon: sqlite3.Connection, gcon: sqlite3.Connection) -> int:
    """Compare full DDL structure + target integrity; return difference count."""
    diffs: list[str] = []

    ref_ver = tcon.execute("PRAGMA user_version").fetchone()[0]
    tgt_ver = gcon.execute("PRAGMA user_version").fetchone()[0]
    if ref_ver != tgt_ver:
        diffs.append(f"~ PRAGMA user_version: template={ref_ver} target={tgt_ver}")

    ref_tables = _tables(tcon)
    tgt_tables = _tables(gcon)

    for t in sorted(ref_tables - tgt_tables):
        diffs.append(f"- table {t}: missing in target")
    for t in sorted(tgt_tables - ref_tables):
        diffs.append(f"+ table {t}: extra in target")

    for t in sorted(ref_tables & tgt_tables):
        r_cols = _col_info(tcon, t)
        t_cols = _col_info(gcon, t)
        for c in sorted(set(r_cols) - set(t_cols)):
            diffs.append(f"- {t}.{c}: missing column (expected {r_cols[c]})")
        for c in sorted(set(t_cols) - set(r_cols)):
            diffs.append(f"+ {t}.{c}: extra column ({t_cols[c]})")
        for c in sorted(set(r_cols) & set(t_cols)):
            if r_cols[c] != t_cols[c]:
                diffs.append(f"~ {t}.{c}: template={r_cols[c]} target={t_cols[c]}")

        r_fk = _fk_info(tcon, t)
        t_fk = _fk_info(gcon, t)
        for fk in sorted(r_fk - t_fk):
            diffs.append(f"- {t} FK: missing {fk}")
        for fk in sorted(t_fk - r_fk):
            diffs.append(f"+ {t} FK: extra {fk}")

        r_idx = _index_info(tcon, t)
        t_idx = _index_info(gcon, t)
        for idx in sorted(set(r_idx) - set(t_idx)):
            diffs.append(f"- {t} index {idx}: missing ({r_idx[idx]})")
        for idx in sorted(set(t_idx) - set(r_idx)):
            diffs.append(f"+ {t} index {idx}: extra ({t_idx[idx]})")
        for idx in sorted(set(r_idx) & set(t_idx)):
            if r_idx[idx] != t_idx[idx]:
                diffs.append(f"~ {t} index {idx}: template={r_idx[idx]} target={t_idx[idx]}")

    r_trg = _triggers(tcon)
    t_trg = _triggers(gcon)
    for name in sorted(set(r_trg) - set(t_trg)):
        diffs.append(f"- trigger {name}: missing")
    for name in sorted(set(t_trg) - set(r_trg)):
        diffs.append(f"+ trigger {name}: extra")
    for name in sorted(set(r_trg) & set(t_trg)):
        if r_trg[name] != t_trg[name]:
            diffs.append(f"~ trigger {name}: definition differs")

    for row in gcon.execute("PRAGMA foreign_key_check"):
        diffs.append(f"! FK violation in target: {tuple(row)}")

    ic = gcon.execute("PRAGMA integrity_check").fetchone()[0]
    if ic != "ok":
        diffs.append(f"! integrity_check failed: {ic}")

    for d in diffs:
        print(f"  {d}")
    return len(diffs)


def table_cols(con: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {r[1] for r in con.execute(f'PRAGMA table_info("{table}")')}
    except sqlite3.OperationalError:
        return set()


def read_rows(con, table, key_cols, val_cols):
    have = table_cols(con, table)
    key_cols = [c for c in key_cols if c in have]
    val_cols = [c for c in val_cols if c in have]
    if not key_cols:
        return {}, []
    cols = ", ".join(key_cols + val_cols)
    out = {}
    try:
        for r in con.execute(f"SELECT {cols} FROM {table}"):
            out[tuple(r[k] for k in key_cols)] = {c: r[c] for c in val_cols}
    except sqlite3.OperationalError:
        return {}, []
    return out, val_cols


def diff_table(name, src, tgt, val_cols) -> int:
    n = 0
    for key in sorted(set(src) | set(tgt)):
        kdesc = "/".join(str(x) for x in key)
        if key in src and key not in tgt:
            vals = ", ".join(f"{c}={src[key][c]!r}" for c in val_cols)
            print(f"  - {name}[{kdesc}]: {vals}   (only in template)")
            n += 1
        elif key in tgt and key not in src:
            vals = ", ".join(f"{c}={tgt[key][c]!r}" for c in val_cols)
            print(f"  + {name}[{kdesc}]: {vals}   (only in target)")
            n += 1
        else:
            for c in val_cols:
                if src[key][c] != tgt[key][c]:
                    print(f"  ~ {name}[{kdesc}].{c}: "
                          f"template={src[key][c]!r} target={tgt[key][c]!r}")
                    n += 1
    return n


def get_rules(con) -> list[dict]:
    try:
        return [dict(r) for r in con.execute(
            "SELECT tname, colname, value FROM data_transfer")]
    except sqlite3.OperationalError:
        return []


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Compare target DB against template DB (DDL + data)."
    )
    ap.add_argument("target", help="target DB path or name in runsdata/")
    ap.add_argument("template", nargs="?", default=str(DEFAULT_TEMPLATE),
                    help="template DB path (default: runsdata/check.db)")
    ap.add_argument("--no-params", action="store_true",
                    help="skip comparing the `params` table")
    ap.add_argument("--ddl-only", action="store_true",
                    help="compare DDL structure only, skip reference data tables")
    args = ap.parse_args()

    target = resolve_target(args.target)
    template = Path(args.template)
    if not template.is_file():
        sys.exit(f"ERROR: template not found: {template}")

    print(f"template: {template}")
    print(f"target:   {target}")

    tcon, gcon = connect_ro(template), connect_ro(target)
    total = 0

    print("\n== DDL & integrity ==")
    n = diff_ddl(tcon, gcon)
    total += n
    if not n:
        print("  (identical)")

    if not args.ddl_only:
        if not args.no_params:
            src, scols = read_rows(tcon, "params", ["module", "name"],
                                   ["value", "default_value"])
            tgt, tcols = read_rows(gcon, "params", ["module", "name"],
                                   ["value", "default_value"])
            cols = [c for c in scols if c in tcols]
            print("\n== params ==")
            n = diff_table("params", src, tgt, cols)
            total += n
            if not n:
                print("  (identical)")

        have_tgt = {r[0] for r in gcon.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        for rule in get_rules(tcon):
            table = rule["tname"]
            if table == "params" or table not in have_tgt:
                continue
            key = [k.strip() for k in rule["value"].split(",") if k.strip()]
            cols = [c.strip() for c in rule["colname"].split(",") if c.strip()]
            if not key or not cols:
                continue
            src, scols = read_rows(tcon, table, key, cols)
            tgt, tcols = read_rows(gcon, table, key, cols)
            common = [c for c in scols if c in tcols]
            print(f"\n== {table} ==")
            n = diff_table(table, src, tgt, common)
            total += n
            if not n:
                print("  (identical)")

    tcon.close()
    gcon.close()
    print(f"\nTotal differences: {total}")
    return 0 if total == 0 else 2


if __name__ == "__main__":
    raise SystemExit(main())

