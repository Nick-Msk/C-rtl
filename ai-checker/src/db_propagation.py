"""One-way propagation from a template db into the CURRENT db.
Two halves:
  carry_ddl_*        schema: tables/columns/indexes (+ CHECK audit)
  carry_config_from  data: params + data_transfer-driven tables
Loud by contract: every action is printed, nothing happens silently.
Layering: this module USES db (db.connect / db.DB_PATH); db never
imports this module, so there is no import cycle.
"""
from __future__ import annotations

import re
import sqlite3
from pathlib import Path

import db

# Fallback rules, used only while a source db has no data_transfer table.
# Once every db carries data_transfer, this constant is dead weight.
DEFAULT_RULES: list[tuple[str, str, str]] = [
    ("statuses", "terminal,resolved", "name"),
    ("trackers", "enabled", "tracker"),
    ("tracker_params", "value", "tracker,param"),
    ("tracker_labels", "color", "tracker,label_name"),
    ("transition_status", "allowed", "status,actor,new_status"),
]


# ---------------------------------------------------------------- DDL --

def _split_create_columns(create_sql: str) -> list[tuple[str, str]]:
    """(colname, verbatim column definition) from a CREATE TABLE stmt.
    Table-level constraints are skipped. SQL comments (-- ...) are removed
    before parsing to avoid them being mistaken for column names."""
    m = re.search(r"\(", create_sql)
    if not m:
        return []
    body, depth, i = create_sql[m.end():], 1, 0
    while i < len(body) and depth > 0:
        if body[i] == "(":
            depth += 1
        elif body[i] == ")":
            depth -= 1
        i += 1
    body = body[:i - 1]
    
    # Remove single-line SQL comments BEFORE splitting
    body = re.sub(r'--[^\n]*', '', body)
    
    parts, cur, depth = [], "", 0
    for ch in body:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append(cur.strip()); cur = ""
        else:
            cur += ch
    if cur.strip():
        parts.append(cur.strip())
    table_kw = {"PRIMARY", "FOREIGN", "UNIQUE", "CHECK", "CONSTRAINT"}
    cols = []
    for p in parts:
        toks = p.split()
        if not toks:
            continue
        first = toks[0].strip().strip('"[]`')
        # Skip table-level constraints and any leftover comment markers
        if first.upper() in table_kw or first.startswith('--'):
            continue
        cols.append((first, p))
    return cols


def _extract_checks(create_sql: str) -> set[str]:
    """Normalized CHECK-constraint expressions in a CREATE TABLE."""
    checks, pos = set(), 0
    while True:
        m = re.search(r"\bCHECK\s*\(", create_sql[pos:], re.IGNORECASE)
        if not m:
            break
        start, depth, j = pos + m.end(), 1, pos + m.end()
        while j < len(create_sql) and depth > 0:
            if create_sql[j] == "(":
                depth += 1
            elif create_sql[j] == ")":
                depth -= 1
            j += 1
        checks.add(re.sub(r"\s+", " ", create_sql[start:j - 1]).strip())
        pos = j
    return checks


def carry_ddl_tables(src: Path, stats: dict) -> None:
    """Create tables present in src but missing in target. Prints each."""
    s = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
    try:
        src_tables = {r[0]: r[1] for r in s.execute(
            "SELECT name, sql FROM sqlite_master "
            "WHERE type='table' AND sql IS NOT NULL "
            "AND name NOT LIKE 'sqlite_%'")}
        with db.connect() as con:
            have = {r[0] for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            for name in sorted(src_tables):
                if name in have or not src_tables[name]:
                    continue
                con.execute(src_tables[name])
                stats["tables_added"] += 1
                print(f"[carry] ddl: table {name} created")
            for name in sorted(have):
                if name.startswith("sqlite_") or name in src_tables:
                    continue
                stats["tables_extra"] += 1
                print(f"[carry] ddl: keep extra table {name} "
                      f"(absent in source; removal disabled)")
    finally:
        s.close()


def carry_ddl_columns(src: Path, stats: dict) -> None:
    """Add columns present in src tables but missing in target tables.
    Column defs are taken verbatim from src's CREATE TABLE. Columns with
    PRIMARY KEY / UNIQUE / CHECK cannot be ADDed and are reported."""
    s = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
    try:
        src_tables = {r[0]: r[1] for r in s.execute(
            "SELECT name, sql FROM sqlite_master "
            "WHERE type='table' AND sql IS NOT NULL "
            "AND name NOT LIKE 'sqlite_%'")}
        with db.connect() as con:
            tgt_tables = {r[0] for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            for name in sorted(src_tables):
                if name not in tgt_tables:
                    continue      # whole table is carry_ddl_tables' job
                
                # Parse source columns from CREATE TABLE
                src_cols = dict(_split_create_columns(src_tables[name]))
                
                # Get target columns from PRAGMA
                tgt_cols_raw = con.execute(f'PRAGMA table_info("{name}")').fetchall()
                tgt_cols = {r[1] for r in tgt_cols_raw}  # r[1] = column name
                
                # Normalize column names for comparison (lowercase, strip quotes)
                def normalize(name: str) -> str:
                    return name.lower().strip('"`[]')
                
                src_cols_norm = {normalize(k): k for k in src_cols}
                tgt_cols_norm = {normalize(c): c for c in tgt_cols}
                
                # Find missing columns
                missing = set(src_cols_norm.keys()) - set(tgt_cols_norm.keys())
                
                for colname_norm in sorted(missing):
                    colname = src_cols_norm[colname_norm]  # original case from source
                    coldef = src_cols[colname]
                    
                    # Check if column has constraints that prevent ALTER TABLE ADD
                    up = coldef.upper()
                    if "PRIMARY KEY" in up or "UNIQUE" in up or "CHECK" in up:
                        stats["columns_skipped"] += 1
                        print(f"[carry] ddl: column {name}.{colname} NOT added "
                              f"(PRIMARY KEY/UNIQUE/CHECK — recreate table manually)")
                        continue
                    
                    con.execute(f'ALTER TABLE "{name}" ADD COLUMN {coldef}')
                    stats["columns_added"] += 1
                    print(f"[carry] ddl: column {name}.{colname} added")
                
                # Find extra columns in target (for reporting only)
                extra = set(tgt_cols_norm.keys()) - set(src_cols_norm.keys())
                for colname_norm in sorted(extra):
                    colname = tgt_cols_norm[colname_norm]
                    stats["columns_extra"] += 1
                    print(f"[carry] ddl: keep extra column {name}.{colname} "
                          f"(absent in source; removal disabled)")
    finally:
        s.close()


def carry_ddl_indexes(src: Path, stats: dict) -> None:
    """Create indexes present in src but missing in target (their table
    must already exist). Prints each."""
    s = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
    try:
        src_idx = {r[0]: r[1] for r in s.execute(
            "SELECT name, sql FROM sqlite_master "
            "WHERE type='index' AND sql IS NOT NULL "
            "AND name NOT LIKE 'sqlite_%'")}
        with db.connect() as con:
            have = {r[0] for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='index'")}
            tgt_tables = {r[0] for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            for name in sorted(src_idx):
                if name in have:
                    continue
                ddl = src_idx[name]
                m = re.search(r"\bON\s+(\"[^\"]+\"|`[^`]+`|\[[^\]]+\]|\w+)",
                              ddl, re.IGNORECASE)
                tbl = m.group(1).strip("\"`[]") if m else None
                if tbl and tbl not in tgt_tables:
                    stats["indexes_skipped"] += 1
                    print(f"[carry] ddl: index {name} skipped "
                          f"(table {tbl} missing in target)")
                    continue
                con.execute(ddl)
                stats["indexes_added"] += 1
                print(f"[carry] ddl: index {name} created")
            src_idx_names = set(src_idx)
            for r in con.execute(
                    "SELECT name FROM sqlite_master WHERE type='index' "
                    "AND sql IS NOT NULL AND name NOT LIKE 'sqlite_%'"):
                if r["name"] not in src_idx_names:
                    stats["indexes_extra"] += 1
                    print(f"[carry] ddl: keep extra index {r['name']} "
                          f"(absent in source; removal disabled)")
    finally:
        s.close()


def carry_ddl_checks(src: Path, stats: dict) -> None:
    """Compare CHECK constraints on tables present in both. SQLite cannot
    ADD CHECK to an existing table, so drift is reported, not fixed."""
    s = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
    try:
        src_tables = {r[0]: r[1] for r in s.execute(
            "SELECT name, sql FROM sqlite_master "
            "WHERE type='table' AND sql IS NOT NULL "
            "AND name NOT LIKE 'sqlite_%'")}
        with db.connect() as con:
            tgt_tables = {r[0]: r[1] for r in con.execute(
                "SELECT name, sql FROM sqlite_master "
                "WHERE type='table' AND sql IS NOT NULL")}
            for name in sorted(set(src_tables) & set(tgt_tables)):
                sc = _extract_checks(src_tables[name])
                tc = _extract_checks(tgt_tables[name])
                for chk in sorted(sc - tc):
                    stats["checks_warned"] += 1
                    print(f"[carry] ddl: WARN {name} missing CHECK ({chk}) "
                          f"— recreate the table to add it")
    finally:
        s.close()


def carry_ddls(src: Path) -> dict:
    """One-way DDL sync of CURRENT db from src. Loud: every action prints.
    Order matters: tables -> columns -> indexes -> checks. DDL removal is
    intentionally NOT performed (deferred); extras are reported & kept."""
    if not src.is_file() or src.resolve() == db.DB_PATH.resolve():
        return {}
    print(f"[carry] ddl: syncing schema from {src.name}")
    stats = {"tables_added": 0, "columns_added": 0, "indexes_added": 0,
             "columns_skipped": 0, "indexes_skipped": 0, "checks_warned": 0,
             "tables_extra": 0, "columns_extra": 0, "indexes_extra": 0}
    carry_ddl_tables(src, stats)     # tables first: columns/indexes need them
    carry_ddl_columns(src, stats)
    carry_ddl_indexes(src, stats)
    carry_ddl_checks(src, stats)
    carry_ddl_summary(stats)
    return stats


def carry_ddl_summary(stats: dict) -> None:
    print(f"[carry] ddl totals: "
          f"{stats['tables_added']} table(s), "
          f"{stats['columns_added']} column(s), "
          f"{stats['indexes_added']} index(es) added; "
          f"0 removed (DDL removal disabled)")
    extra = stats["tables_extra"] + stats["columns_extra"] + stats["indexes_extra"]
    if extra:
        print(f"[carry] ddl totals: {extra} extra object(s) in target kept "
              f"(absent in source, removal disabled)")
    if stats["columns_skipped"]:
        print(f"[carry] ddl totals: {stats['columns_skipped']} column(s) "
              f"skipped — need manual table recreation")
    if stats["indexes_skipped"]:
        print(f"[carry] ddl totals: {stats['indexes_skipped']} index(es) "
              f"skipped — target table missing")
    if stats["checks_warned"]:
        print(f"[carry] ddl totals: {stats['checks_warned']} CHECK drift(s) "
              f"— need manual table recreation")


# --------------------------------------------------------------- data --

def carry_config_from(src: Path) -> dict[str, int]:
    """Oneway config sync: make CURRENT db's carried config match src.
    Rules come from src's data_transfer table (fallback: DEFAULT_RULES
    while a db has none). For each carried table: matching rows updated,
    rows absent from src deleted. Every deletion is printed. All writes
    run in the caller's single transaction. Missing src/table = skip."""
    if not src.is_file() or src.resolve() == db.DB_PATH.resolve():
        return {}
    out: dict[str, int] = {}
    s = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
    s.row_factory = sqlite3.Row
    try:
        have = {r[0] for r in s.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        rules: list[dict] = []
        if "data_transfer" in have:
            rules = [dict(r) for r in s.execute(
                "SELECT tname, colname, value FROM data_transfer")]
        if not rules:
            if "data_transfer" in have:
                print("[carry] config: source data_transfer is empty — "
                      "falling back to built-in rules")
            rules = [{"tname": t, "colname": c, "value": v}
                     for t, c, v in DEFAULT_RULES]
        with db.connect() as con:
            if "params" in have:
                src_rows = s.execute(
                    "SELECT module,name,value,default_value,dt FROM params"
                ).fetchall()
                con.executemany(
                    "INSERT INTO params (module,name,value,default_value,dt) "
                    "VALUES (?,?,?,?,?) "
                    "ON CONFLICT(module,name) DO UPDATE SET "
                    "  value=excluded.value, "
                    "  default_value=excluded.default_value",
                    [(r["module"], r["name"], r["value"],
                      r["default_value"], r["dt"]) for r in src_rows])
                out["params"] = len(src_rows)
                src_keys = {(r["module"], r["name"]) for r in src_rows}
                for tr in con.execute("SELECT module,name FROM params"):
                    if (tr["module"], tr["name"]) not in src_keys:
                        con.execute("DELETE FROM params "
                                    "WHERE module=? AND name=?",
                                    (tr["module"], tr["name"]))
                        out["params_deleted"] = out.get("params_deleted", 0) + 1
                        print(f"[carry] config: params "
                              f"{tr['module']}.{tr['name']} deleted "
                              f"(absent in source)")
            for rule in rules:
                table = rule["tname"]
                cols = [c.strip() for c in rule["colname"].split(",") if c.strip()]
                key = [k.strip() for k in rule["value"].split(",") if k.strip()]
                if not cols or not key or table not in have:
                    continue
                sel = ", ".join(key + cols)
                src_rows = [tuple(r) for r in s.execute(f"SELECT {sel} FROM {table}")]
                if not src_rows:
                    continue
                sets = ", ".join(f"{c}=?" for c in cols)
                where = " AND ".join(f"{k}=?" for k in key)
                cur = con.executemany(
                    f"UPDATE {table} SET {sets} WHERE {where}",
                    [row[len(key):] + row[:len(key)] for row in src_rows])
                out[table] = cur.rowcount
                src_key_set = {row[:len(key)] for row in src_rows}
                for tr in con.execute(f"SELECT {', '.join(key)} FROM {table}"):
                    if tuple(tr) not in src_key_set:
                        con.execute(f"DELETE FROM {table} WHERE {where}", tuple(tr))
                        dk = f"{table}_deleted"
                        out[dk] = out.get(dk, 0) + 1
                        kdesc = ", ".join(f"{k}={v}" for k, v in zip(key, tuple(tr)))
                        print(f"[carry] config: {table} ({kdesc}) deleted "
                              f"(absent in source)")
    finally:
        s.close()
    return out
