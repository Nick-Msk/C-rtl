#!/usr/bin/env python3
"""Compare a project DB against the template check.db; print a diff.

Usage:
    uv run python migration/db_diff.py <target.db> [template.db]

Read-only. Compares `params` plus every table listed in the template's
data_transfer, and prints added / removed / changed rows diff-style:
    -  only in template      +  only in target      ~  value differs
Exit code: 0 = identical, 2 = differences found, 1 = error.
"""
from __future__ import annotations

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
    for cand in (Path(arg), RUNS / arg, RUNS / f"{arg}.db"):
        if cand.is_file():
            return cand
    sys.exit(f"ERROR: target db not found: {arg} "
             f"(also tried {RUNS / arg} and {RUNS / (arg + '.db')})")


def table_cols(con: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {r[1] for r in con.execute(f'PRAGMA table_info("{table}")')}
    except sqlite3.OperationalError:
        return set()


def read_rows(con, table, key_cols, val_cols):
    """{(key_tuple): {col: value}} using only cols present in the table."""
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
    """Print one table's diff; return number of differing keys."""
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
    if len(sys.argv) < 2:
        print(f"Usage: {sys.argv[0]} <target.db> [template.db]",
              file=sys.stderr)
        return 1
    target = resolve_target(sys.argv[1])
    template = Path(sys.argv[2]) if len(sys.argv) > 2 else DEFAULT_TEMPLATE
    if not template.is_file():
        sys.exit(f"ERROR: template not found: {template}")

    print(f"template: {template}")
    print(f"target:   {target}")

    tcon, gcon = connect_ro(template), connect_ro(target)
    total = 0

    # params — always compared, keyed by (module, name)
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

    # data_transfer-driven tables from the template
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

