#!/usr/bin/env python3
"""Migrate schema v25 -> v26: + fixlist_mapping (FIXLIST addressing).

Stage 1 of the identity/addressing split: issue.id is identity;
runid/chunk/local and graph/local are addressing. This stage ONLY
creates fixlist_mapping and backfills it from issue — no issue column
is touched, old readers keep working, both paths can be compared.

module is part of the address: ONE check runid covers ALL modules of
an invocation (check.py starts one llmrun, writes N reports), so
(runid, chunk_id, local_id) alone collides across modules. Unique
keys: (module, runid, chunk_id, local_id) and, where a graph exists,
(module, runid, graph_name, local_id).

Usage:
    uv run python migration/25_to_26_2026.12.31.py runsdata/check-ngutils.db
"""
from __future__ import annotations

import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
BACKUPS = HERE / "backups"

DDL_STATEMENTS = (
    """
    CREATE TABLE fixlist_mapping (
        id          INTEGER PRIMARY KEY REFERENCES issue(id) ON DELETE CASCADE,
        module      TEXT    NOT NULL,
        runid       INTEGER NOT NULL REFERENCES llmruns(runid),
        finding_id  TEXT    NOT NULL,
        chunk_id    INTEGER NOT NULL,
        local_id    INTEGER NOT NULL,
        graph_name  TEXT,
        dt          TEXT    NOT NULL
    )
    """,
    """
    CREATE UNIQUE INDEX fixlist_addr_uk
        ON fixlist_mapping(module, runid, chunk_id, local_id)
    """,
    """
    CREATE UNIQUE INDEX fixlist_graph_uk
        ON fixlist_mapping(module, runid, graph_name, local_id)
        WHERE graph_name IS NOT NULL
    """,
)

BACKFILL = """
INSERT INTO fixlist_mapping
    (id, module, runid, finding_id, chunk_id, local_id, graph_name, dt)
SELECT i.id, r.module, i.runid, i.finding_id,
       i.chunk_id, i.local_id, NULLIF(i.graph_name, ''), i.dt
FROM issue i JOIN report r ON r.id = i.report_id
"""


def fail(msg: str) -> int:
    print(f"ERROR: {msg}", file=sys.stderr)
    return 1


def preflight(con: sqlite3.Connection) -> str | None:
    """Read-only checks; any anomaly aborts BEFORE a backup is taken."""
    if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                   "AND name='fixlist_mapping'").fetchone():
        return "fixlist_mapping already exists — nothing to migrate"

    orphans = con.execute(
        "SELECT id, runid FROM issue "
        "WHERE runid IS NULL OR runid = 0 "
        "   OR runid NOT IN (SELECT runid FROM llmruns)").fetchall()
    if orphans:
        sample = ", ".join(f"issue {r['id']} (runid={r['runid']})"
                           for r in orphans[:5])
        return (f"{len(orphans)} issue(s) without a valid llmruns.runid: "
                f"{sample} — heal (ai-fix adopts the report) or delete first")

    dup_num = con.execute(
        "SELECT r.module, i.runid, i.chunk_id, i.local_id, COUNT(*) n "
        "FROM issue i JOIN report r ON r.id = i.report_id "
        "GROUP BY r.module, i.runid, i.chunk_id, i.local_id "
        "HAVING n > 1").fetchall()
    if dup_num:
        sample = ", ".join(f"{r['module']}:{r['runid']}/{r['chunk_id']}/"
                           f"{r['local_id']}×{r['n']}" for r in dup_num[:5])
        return f"duplicate numeric addresses in issue: {sample}"

    dup_graph = con.execute(
        "SELECT r.module, i.runid, i.graph_name, i.local_id, COUNT(*) n "
        "FROM issue i JOIN report r ON r.id = i.report_id "
        "WHERE i.graph_name IS NOT NULL AND i.graph_name != '' "
        "GROUP BY r.module, i.runid, i.graph_name, i.local_id "
        "HAVING n > 1").fetchall()
    if dup_graph:
        sample = ", ".join(f"{r['module']}:{r['runid']}/{r['graph_name']}/"
                           f"{r['local_id']}×{r['n']}" for r in dup_graph[:5])
        return f"duplicate graph addresses in issue: {sample}"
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
    con.isolation_level = None

    ver = con.execute("PRAGMA user_version").fetchone()[0]
    if ver != 25:
        con.close()
        return fail(f"expected schema v25, got v{ver}; "
                    f"this script only migrates v25 -> v26")

    err = preflight(con)
    if err:
        con.close()
        return fail(err)

    before_cnt = con.execute("SELECT COUNT(*) FROM issue").fetchone()[0]
    print(f"[migrate] issue rows to map: {before_cnt}", file=sys.stderr)

    # WAL: свернуть журнал В .db до копии, иначе backup неполон.
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    BACKUPS.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup = BACKUPS / f"{db_path.stem}_v25_{ts}{db_path.suffix}"
    shutil.copy2(db_path, backup)
    print(f"[migrate] backup: {backup}", file=sys.stderr)

    # FK ON: перелив сам валидирует ссылки issue(id)/llmruns(runid).
    con.execute("PRAGMA foreign_keys = ON")
    con.execute("BEGIN IMMEDIATE")
    try:
        for stmt in DDL_STATEMENTS:      # по одному: executescript коммитит!
            con.execute(stmt)
        con.execute(BACKFILL)
        n_map = con.execute(
            "SELECT COUNT(*) FROM fixlist_mapping").fetchone()[0]
        if n_map != before_cnt:
            con.execute("ROLLBACK")
            con.close()
            return fail(f"backfill count mismatch: issue={before_cnt}, "
                        f"mapping={n_map}")
        con.execute("COMMIT")
    except sqlite3.Error as exc:
        con.execute("ROLLBACK")
        con.close()
        return fail(f"migration transaction rolled back: {exc}")

    violations = con.execute(
        "PRAGMA foreign_key_check(fixlist_mapping)").fetchall()
    if violations:
        for v in violations[:5]:
            print(f"  FK violation: {tuple(v)}", file=sys.stderr)
        con.close()
        return fail(f"{len(violations)} FK violation(s); "
                    f"user_version left at 25")

    con.execute("PRAGMA user_version = 26")
    con.close()
    print(f"[migrate] done: schema v25 -> v26 "
          f"({n_map} mapping rows, issue untouched)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

