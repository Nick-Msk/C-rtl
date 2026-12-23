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
from datetime import datetime
from pathlib import Path

from db.seeds.params import PARAMS

from . import base as db
from . import conf as db_conf

# Fallback rules, used only while a source db has no data_transfer table.
# Once every db carries data_transfer, this constant is dead weight.
DEFAULT_RULES: list[tuple[str, str, str]] = [
    ("statuses", "terminal,resolved", "name"),
    ("trackers", "enabled", "tracker"),
    ("tracker_params", "value", "tracker,param"),
    ("tracker_labels", "color", "tracker,label_name"),
    ("transition_status", "allowed", "status,actor,new_status"),
    ("data_transfer", "value,descr,direction,dt", "tname,colname"),
]


def _strip_sql_comments(sql: str) -> str:
    """Remove SQL comments from DDL text.
    
    Handles:
    - Single-line comments: -- ... to end of line
    - Preserves string literals (comments inside strings are not removed)
    
    Does NOT handle multi-line /* */ comments (rare in SQLite schemas).
    """
    result = []
    i = 0
    in_string = False
    string_char = None
    
    while i < len(sql):
        char = sql[i]
        
        # Handle string literals
        if not in_string and char in ('"', "'", '`'):
            in_string = True
            string_char = char
            result.append(char)
            i += 1
            continue
        elif in_string and char == string_char:
            # Check for escaped quote (doubled)
            if i + 1 < len(sql) and sql[i + 1] == string_char:
                result.append(char)
                result.append(sql[i + 1])
                i += 2
                continue
            else:
                in_string = False
                string_char = None
                result.append(char)
                i += 1
                continue
        
        # Handle single-line comments (only outside strings)
        if not in_string and i + 1 < len(sql) and sql[i:i+2] == '--':
            # Skip until end of line
            while i < len(sql) and sql[i] != '\n':
                i += 1
            continue
        
        result.append(char)
        i += 1
    
    return ''.join(result)


def _get_tables(path: Path) -> list[tuple[str, str]]:
    """(name, CREATE TABLE sql) of every user table in the db at path.
    Own read-only connection; sqlite-internal objects excluded."""
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return [(r[0], r[1]) for r in con.execute(
            "SELECT name, sql FROM sqlite_master "
            "WHERE type='table' AND sql IS NOT NULL "
            "AND name NOT LIKE 'sqlite_%'")]
    finally:
        con.close()


def _get_indexes(path: Path) -> list[tuple[str, str]]:
    """(name, CREATE INDEX sql) of every explicit user index.
    Auto-indexes (UNIQUE/PK) have sql NULL and are skipped: they
    travel with their table, carrying them separately is wrong."""
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return [(r[0], r[1]) for r in con.execute(
            "SELECT name, sql FROM sqlite_master "
            "WHERE type='index' AND sql IS NOT NULL "
            "AND name NOT LIKE 'sqlite_%'")]
    finally:
        con.close()


def _normalize_check(expr: str) -> str:
    """Canonical CHECK body for set-comparison: lowercase, whitespace
    collapsed. Formatting-only drift then compares equal."""
    return re.sub(r"\s+", " ", expr).strip().lower()


# ---------------------------------------------------------------- DDL --

def _split_create_columns(create_sql: str) -> list[tuple[str, str]]:
    """Parse CREATE TABLE statement into (column_name, column_definition) pairs.
    Handles multi-line definitions and strips SQL comments.
    """
    # Strip comments first
    create_sql = _strip_sql_comments(create_sql)
    
    # Find opening paren
    match = re.search(r'\(', create_sql)
    if not match:
        return []
    
    start = match.end()
    
    # Find matching closing paren (handle nested parens)
    depth = 1
    i = start
    while i < len(create_sql) and depth > 0:
        if create_sql[i] == '(':
            depth += 1
        elif create_sql[i] == ')':
            depth -= 1
        i += 1
    
    if depth != 0:
        return []
    
    body = create_sql[start:i-1].strip()
    
    # Split by commas at depth 0
    columns = []
    current = []
    depth = 0
    
    for char in body:
        if char == '(':
            depth += 1
            current.append(char)
        elif char == ')':
            depth -= 1
            current.append(char)
        elif char == ',' and depth == 0:
            col_def = ''.join(current).strip()
            if col_def:
                columns.append(col_def)
            current = []
        else:
            current.append(char)
    
    # Last column
    col_def = ''.join(current).strip()
    if col_def:
        columns.append(col_def)
    
    # Extract column names (first token before space/paren/comma)
    result = []
    for col_def in columns:
        # Skip table-level constraints
        if re.match(r'^(PRIMARY|FOREIGN|UNIQUE|CHECK|CONSTRAINT)\s', col_def, re.IGNORECASE):
            continue
        
        # Extract name: first token, possibly quoted
        match = re.match(r'^("?[^"\s(]+"?|`?[^`\s(]+`?)', col_def)
        if match:
            name = match.group(1).strip('"`')
            result.append((name, col_def))
    
    return result


def _extract_checks(create_sql: str) -> list[str]:
    """Extract CHECK constraint expressions from CREATE TABLE statement."""
    # Strip comments first
    create_sql = _strip_sql_comments(create_sql)
    
    checks = []
    
    # Find all CHECK(...) patterns
    pattern = re.compile(r'CHECK\s*\(', re.IGNORECASE)
    
    for match in pattern.finditer(create_sql):
        start = match.end()
        depth = 1
        i = start
        
        while i < len(create_sql) and depth > 0:
            if create_sql[i] == '(':
                depth += 1
            elif create_sql[i] == ')':
                depth -= 1
            i += 1
        
        if depth == 0:
            check_expr = create_sql[start:i-1].strip()
            checks.append(check_expr)
    
    return checks


def _carry_rule_tables(s, con, rules: list[dict],
                       have: set[str], out: dict[str, int]) -> None:
    """Deliver NEW keys from the template; never touch existing rows.

    Unlike params, rule tables have no default_value column, so a local
    override cannot be told from a seeded default. Therefore existing
    rows are left alone entirely (no UPDATE, no DELETE): tracker_params
    holds tokens/URLs, trackers.enabled / statuses.terminal /
    transition_status.allowed are local policy the template must not
    clobber. Only keys absent from the target are inserted.
    Loud: per-table insert count.
    """
    for rule in rules:
        table = rule["tname"]
        cols = [c.strip() for c in rule["colname"].split(",") if c.strip()]
        key = [k.strip() for k in rule["value"].split(",") if k.strip()]
        if not cols or not key:
            print(f"[carry] config: {table} SKIPPED — empty rule "
                  f"(cols={cols}, key={key})")
            continue
        if table not in have:
            print(f"[carry] config: {table} SKIPPED — absent in source")
            continue
        tgt_cols = {r[1] for r in con.execute(f'PRAGMA table_info("{table}")')}
        extra = [] if "descr" in cols else ["descr"]
        if not set(key + cols) <= tgt_cols or not set(extra) <= tgt_cols:
            continue
        sel = ", ".join(key + cols + extra)
        src_rows = [tuple(r) for r in s.execute(f"SELECT {sel} FROM {table}")]
        if not src_rows:
            print(f"[carry] config: {table} SKIPPED — source has no rows")
            continue          # empty source = suspicious, never a wipe
        src_keys = {row[:len(key)] for row in src_rows}
        tgt_keys = {tuple(r) for r in con.execute(
            f"SELECT {', '.join(key)} FROM {table}")}
        new_keys = src_keys - tgt_keys
        if not new_keys:
            continue
        ph = ", ".join("?" * (len(key) + len(cols) + len(extra)))
        con.executemany(
            f"INSERT INTO {table} ({', '.join(key + cols + extra)}) "
            f"VALUES ({ph}) ON CONFLICT({', '.join(key)}) DO NOTHING",
            [row for row in src_rows if row[:len(key)] in new_keys])
        out[table] = out.get(table, 0) + len(new_keys)
        print(f"[carry] config: {table}: +{len(new_keys)} new, "
              f"{len(src_keys & tgt_keys)} existing kept")

        
def carry_ddl_tables(src: Path, 
                     stats: dict, 
                     *, 
                     allow_drop: bool) -> None:
    """Create tables present in src but missing in the CURRENT db.
    Prints every created table; extras in target are reported, kept."""

    src_tables = dict(_get_tables(src))
    with db.connect() as con:
        have = {r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        for name in sorted(src_tables):
            if name in have:
                continue
            con.execute(_strip_sql_comments(src_tables[name]))
            stats["tables_added"] += 1
            print(f"[carry] ddl: table {name} created")
        for name in sorted(have):
            if name.startswith("sqlite_") or name in src_tables:
                continue
            if allow_drop:
                try:
                    con.execute(f'DROP TABLE "{name}"')
                    stats["tables_dropped"] += 1
                    print(f"[carry] ddl: table {name} dropped (absent in source)")
                except sqlite3.OperationalError as exc:
                    print(f"[carry] ddl: table {name} NOT dropped "
                          f"(SQLite refused: {exc}); drop manually")
            else:
                stats["tables_extra"] += 1
                print(f"[carry] ddl: keep extra table {name} "
                      f"(absent in source; removal disabled)")


def carry_ddl_columns(src: Path, stats: dict, *, allow_drop: bool) -> None:
    """Add columns present in src but missing in target; drop columns
    present in target but absent in src (when allow_drop). Column defs
    are taken verbatim from src's CREATE TABLE. Columns with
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
                src_cols = dict(_split_create_columns(src_tables[name]))
                tgt_cols = {r[1] for r in
                            con.execute(f'PRAGMA table_info("{name}")')}

                def norm(c: str) -> str:
                    return c.lower().strip('"`[]')

                src_n = {norm(k): k for k in src_cols}
                tgt_n = {norm(c): c for c in tgt_cols}

                # ADD missing (in src, not in target)
                for cn in sorted(set(src_n) - set(tgt_n)):
                    colname = src_n[cn]
                    coldef = src_cols[colname]
                    up = coldef.upper()
                    if "PRIMARY KEY" in up or "UNIQUE" in up or "CHECK" in up:
                        stats["columns_skipped"] += 1
                        print(f"[carry] ddl: column {name}.{colname} NOT added "
                              f"(PRIMARY KEY/UNIQUE/CHECK — recreate table)")
                        continue
                    con.execute(f'ALTER TABLE "{name}" ADD COLUMN {coldef}')
                    stats["columns_added"] += 1
                    print(f"[carry] ddl: column {name}.{colname} added")

                # DROP extra (in target, not in src)
                for cn in sorted(set(tgt_n) - set(src_n)):
                    colname = tgt_n[cn]
                    if not allow_drop:
                        stats["columns_extra"] += 1
                        print(f"[carry] ddl: keep extra column {name}.{colname} "
                              f"(absent in source; removal disabled)")
                        continue
                    try:
                        con.execute(f'ALTER TABLE "{name}" DROP COLUMN "{colname}"')
                        stats["columns_dropped"] += 1
                        print(f"[carry] ddl: column {name}.{colname} dropped "
                              f"(absent in source)")
                    except sqlite3.OperationalError as exc:
                        stats["columns_drop_failed"] += 1
                        print(f"[carry] ddl: column {name}.{colname} NOT dropped "
                              f"(SQLite refused: {exc}); recreate table manually")
    finally:
        s.close()

def carry_ddl_indexes(src: Path, 
                      stats: dict,
                      *, 
                      allow_drop: bool) -> None:
    """Create indexes present in src but missing in the CURRENT db.
    An index whose table is absent in target is skipped (tables are
    carry_ddl_tables' job). Prints every action."""
    src_idx = dict(_get_indexes(src))
    with db.connect() as con:
        have = {r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='index' "
            "AND sql IS NOT NULL AND name NOT LIKE 'sqlite_%'")}
        tgt_tables = {r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        for name in sorted(src_idx):
            if name in have:
                continue
            ddl = _strip_sql_comments(src_idx[name])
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
        src_names = set(src_idx)
        for name in sorted(have):
            if name in src_names:
                continue
            if allow_drop:
                try:
                    con.execute(f'DROP INDEX "{name}"')
                    stats["indexes_dropped"] += 1
                    print(f"[carry] ddl: index {name} dropped (absent in source)")
                except sqlite3.OperationalError as exc:
                    print(f"[carry] ddl: index {name} NOT dropped "
                          f"(SQLite refused: {exc}); drop manually")
            else:
                stats["indexes_extra"] += 1
                print(f"[carry] ddl: keep extra index {name} "
                      f"(absent in source; removal disabled)")


def carry_ddl_checks(src: Path, stats: dict) -> None:
    """Compare CHECK constraints of tables present in BOTH dbs.
    SQLite cannot ADD CHECK to an existing table, so drift is only
    reported (loud), never auto-fixed."""
    src_tables = {n: _strip_sql_comments(sql) for n, sql in _get_tables(src)}
    with db.connect() as con:
        tgt_tables = {r[0]: _strip_sql_comments(r[1]) for r in con.execute(
            "SELECT name, sql FROM sqlite_master "
            "WHERE type='table' AND sql IS NOT NULL")}
    for name in sorted(set(src_tables) & set(tgt_tables)):
        sc = {_normalize_check(c) for c in _extract_checks(src_tables[name])}
        tc = {_normalize_check(c) for c in _extract_checks(tgt_tables[name])}
        for chk in sorted(sc - tc):
            stats["checks_warned"] += 1
            print(f"[carry] ddl: WARN {name} missing CHECK ({chk}) "
                  f"— recreate the table to add it")

def carry_ddls(src: Path) -> dict:
    """One-way DDL sync of CURRENT db from src. Loud: every action prints.
    Order matters: tables -> columns -> indexes -> checks. DDL removal is
    intentionally NOT performed (deferred); extras are reported & kept."""
    if not src.is_file() or src.resolve() == db.current().resolve():
        return {}
    allow_drop = str(db.get_param("check", "ddl_allow_drop", True)
                     ).strip().lower() not in ("0", "false", "no", "off")
    if allow_drop:
        _backup_db()
    print(f"[carry] ddl: syncing schema from {src.name}")
    stats = {"tables_added": 0, 
             "columns_added": 0, 
             "indexes_added": 0,
             "columns_skipped": 0, 
             "indexes_skipped": 0, 
             "checks_warned": 0,
             "tables_extra": 0, 
             "columns_extra": 0, 
             "indexes_extra": 0,
             "tables_dropped": 0, 
             "columns_dropped": 0, 
             "indexes_dropped": 0,
             "columns_drop_failed": 0}
    carry_ddl_tables(src, stats, allow_drop=allow_drop)     # tables first: columns/indexes need them
    carry_ddl_columns(src, stats, allow_drop=allow_drop)
    carry_ddl_indexes(src, stats, allow_drop=allow_drop)
    carry_ddl_checks(src, stats)
    carry_ddl_summary(stats)
    return stats


def _backup_db() -> Path:
    """Snapshot the CURRENT db into runsdata/backups/<name>_<ts>.db via
    sqlite3 backup API (consistent even mid-transaction), read-only source."""
    
    from paths import ProjectPaths

    current_path = db.current().path
    backups = ProjectPaths.backup_path_for(current_path)
    backups.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    dst = backups / f"{db.current_path.stem}_{ts}{current_path.suffix}"
    src = sqlite3.connect(f"file:{current_path}?mode=ro", uri=True)
    dst_con = sqlite3.connect(dst)
    with dst_con:
        src.backup(dst_con)
    dst_con.close()
    src.close()
    print(f"[carry] ddl: backup -> {dst}")
    return dst


def carry_ddl_summary(stats: dict) -> None:
    print(f"[carry] ddl totals: "
          f"{stats['tables_added']} table(s), "
          f"{stats['columns_added']} column(s), "
          f"{stats['indexes_added']} index(es) added; "
          f"{stats['tables_dropped']} table(s), "
          f"{stats['columns_dropped']} column(s), "
          f"{stats['indexes_dropped']} index(es) dropped")
    extra = stats["tables_extra"] + stats["columns_extra"] + stats["indexes_extra"]
    if extra:
        print(f"[carry] ddl totals: {extra} extra object(s) in target kept "
              f"(absent in source; removal disabled)")
    if stats["columns_skipped"]:
        print(f"[carry] ddl totals: {stats['columns_skipped']} column(s) "
              f"skipped — need manual table recreation")
    if stats["columns_drop_failed"]:
        print(f"[carry] ddl totals: {stats['columns_drop_failed']} column(s) "
              f"could NOT be dropped — recreate table manually")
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
    while a db has none); the rules table mirrors itself too. For each
    carried table: rows present in src are UPSERTed (this is what
    delivers NEW rows, e.g. fresh transition_status), rows absent from
    src are deleted. Every change is printed. All writes run in the
    caller's single transaction. Missing src/table = skip."""

    if not src.is_file() or src.resolve() == db.DB_PATH.resolve():
        return {}
    out: dict[str, int] = {}
    s = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
    s.row_factory = sqlite3.Row
    try:
        have = {r[0] for r in s.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        rules = ([dict(r) for r in s.execute(
                     "SELECT tname, colname, value FROM data_transfer")]
                 if "data_transfer" in have else [])
        if not rules:
            print("[carry] config: source data_transfer empty/absent — "
                  "falling back to DEFAULT_RULES")
            rules = [{"tname": t, "colname": c, "value": v}
                     for t, c, v in DEFAULT_RULES]
        elif not any(r["tname"] == "data_transfer" for r in rules):
            # structural self-rule (like the '.' module): if the source
            # rows predate the self-row seed, take it from the SAME
            # reference list, never from an inline literal
            rules += [{"tname": t, "colname": c, "value": v}
                      for t, c, v in DEFAULT_RULES if t == "data_transfer"]
        with db.connect() as con:
            if "params" in have:
                src_rows = s.execute(
                    "SELECT module,name,value,default_value,dt FROM params"
                ).fetchall()
                src_keys = {(r["module"], r["name"]) for r in src_rows}

                # UPSERT with override protection: a hand-edited row
                # (value != default_value on target) keeps its value;
                # only default_value is refreshed from the source.
                for r in src_rows:
                    cur = con.execute(
                        "SELECT value, default_value FROM params "
                        "WHERE module=? AND name=?",
                        (r["module"], r["name"])).fetchone()
                    if cur is None:
                        con.execute(
                            "INSERT INTO params "
                            "(module,name,value,default_value,dt) "
                            "VALUES (?,?,?,?,?)",
                            (r["module"], r["name"], r["value"],
                             r["default_value"], r["dt"]))
                    else:
                        keep = (cur["value"]
                                if cur["value"] != cur["default_value"]
                                else r["value"])
                        con.execute(
                            "UPDATE params SET value=?, default_value=? "
                            "WHERE module=? AND name=?",
                            (keep, r["default_value"],
                             r["module"], r["name"]))
                        if keep != r["value"]:
                            print(f"[carry] config: params "
                                  f"{r['module']}.{r['name']} kept local "
                                  f"override {keep!r} (source: {r['value']!r})")
                out["params"] = len(src_rows)

                # DELETE rows absent in source — only pristine defaults.
                # A hand-edited value is the user's data and survives;
                # a row still present in DEFAULTS means the template is
                # simply behind, not that the row is obsolete.
                for tr in con.execute(
                        "SELECT module,name,value,default_value FROM params"):
                    if (tr["module"], tr["name"]) in src_keys:
                        continue
                    if tr["value"] != tr["default_value"]:
                        print(f"[carry] config: params {tr['module']}.{tr['name']} "
                              f"KEPT (local override {tr['value']!r}, "
                              f"absent in source)")
                        continue
                    if (tr["module"], tr["name"]) in PARAMS:
                        print(f"[carry] config: params {tr['module']}.{tr['name']} "
                              f"KEPT (in DEFAULTS, template is behind)")
                        continue
                    con.execute("DELETE FROM params WHERE module=? AND name=?",
                                (tr["module"], tr["name"]))
                    out["params_deleted"] = out.get("params_deleted", 0) + 1
                    print(f"[carry] config: params {tr['module']}.{tr['name']} "
                          f"deleted (absent in source)")
            _carry_rule_tables(s, con, rules, have, out)   # ← вместо цикла for rule
    finally:
        s.close()
    return out
