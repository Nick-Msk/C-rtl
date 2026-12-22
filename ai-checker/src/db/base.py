"""SQLite persistence for ai-checker findings.
DB lives at ai-checker/runsdata/check.db (gitignored). All writes are
wrapped in try/except at call sites — ai-check and ai-fix never fail
just because the DB is broken.
"""
from __future__ import annotations

import difflib
import json
import os
import re
import sqlite3
import subprocess
import sys
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

import db.seeds as seeds
from common import (
    FILE_REF_RE,
    OUT_ROOT,
    ROOT,
    current_lock,
    lock_project,
    parse_excluded_tag,
    parse_findings,
)
from db.seed.params import PARAMS
from paths import ProjectPaths

from . import status as db_status

# Import all configuration data from db_conf
from .conf import (
    _CODE_SPAN_RE,
    _IDENT_RE,
    _RESOLVED_SQL,
    _TOKENS_AGG,
    APPMODULES,
    DATA_TRANSFER,
    DEFAULTS,
    FILE_TYPE_MAP,
    FILE_TYPE_NAMES,
    PROJ_DEF_EXCLUDE,
    PROJ_FILE_TYPES,
    PROMPT_FILES_META,
    PROMPT_LEVELS,
    SCHEMA_VERSION,
    STATUS_ADDED,
    STATUS_ANALYZE,
    STATUS_FAILED,
    STATUS_FIXED,
    STATUS_MERGED,
    STATUS_PROPOSALS,
    STATUS_PROPOSED,
    STATUS_STALE,
    STATUS_SUPPRESSED,
    STATUSES,
    STATUSES_META,
    TABLE_LOCAL_BASE,
    TEST_EXPECTED,
    TESTCASES_META,
    TESTREPLIES_META,
    TRACKER_LABELS,
    TRACKER_MAP,
    TRACKER_MILESTONES,
    TRACKER_PARAMS,
    TRACKERS_META,
)
from .validate import validate_params

_schema_cache: str | None = None

_TESTING        = os.environ.get("TESTING", "").strip().lower() in ("1", "true", "yes", "on")
AST_SYSTEM_SCOPE = "*" 

_schema_cache: str | None = None


class DbBase:
    """Owner of one sqlite db: schema presence, defaults loading, logstat."""

    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.dbname = db_path.stem
        self._dbpath_rel = self._rel_to_ai_root(db_path)

    # ------------------------------------------------------------------
    # connection
    # ------------------------------------------------------------------

    @contextmanager
    def connect(self):
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(self.db_path)
        con.execute("PRAGMA foreign_keys = ON")
        con.execute("PRAGMA journal_mode = WAL")
        con.row_factory = sqlite3.Row
        try:
            self._ensure_schema(con)
            yield con
            con.commit()
        except Exception:
            con.rollback()
            raise
        finally:
            con.close()

    # ------------------------------------------------------------------
    # bootstrap / defaults
    # ------------------------------------------------------------------

    def bootstrap(self) -> None:
        """Ensure logstat exists and apply only new default sets."""
        with self.connect() as con:
            self._ensure_logstat(con)
            self._load_defaults(con)

    def _ensure_logstat(self, con: sqlite3.Connection) -> None:
        con.execute(
            "CREATE TABLE IF NOT EXISTS logstat ("
            " dbname TEXT NOT NULL,"
            " logdt  TEXT NOT NULL,"
            " dbpath TEXT NOT NULL,"
            " user   TEXT NOT NULL DEFAULT 'CLI',"
            " PRIMARY KEY (dbname, logdt))")

    def _last_logdt(self, con: sqlite3.Connection) -> str | None:
        row = con.execute(
            "SELECT MAX(logdt) FROM logstat WHERE dbname = ?",
            (self.dbname,)).fetchone()
        return row[0] if row else None

    def _load_defaults(self, con: sqlite3.Connection) -> None:
        last = self._last_logdt(con) or ""

        for seed in seed_registry():
            if seed.once and seed.dt <= last:
                continue

            seed.apply(con)

            if seed.once:
                con.execute(
                    "INSERT OR IGNORE INTO logstat "
                    "(dbname, logdt, dbpath, user) VALUES (?, ?, ?, ?)",
                    (self.dbname, seed.dt, self._dbpath_rel, "CLI"))


def _current_project_db() -> Path:
    lf = current_lock()
    return ProjectPaths.global_runs_path / (f"check-{lock_project(lf)}.db" if lf else "check.db")

def project_db_path(name: str) -> Path:
    return ProjectPaths.global_runs_path / f"check-{name}.db"


def main_db_path() -> Path:
    """The original single-project db: source of infra config."""
    return ProjectPaths.global_runs_path / "check.db"

        
def _test_db_path() -> Path:
    """test.db lives in MAIN params; raw read, connect() not usable yet."""
    try:
        con = sqlite3.connect(ProjectPaths.global_runs_path / "check.db")
        row = con.execute("SELECT value FROM params "
                          "WHERE module='test' AND name='db'").fetchone()
        con.close()
    except sqlite3.Error:
        row = None
    raw = (row[0] if row else "") or "runsdata/test_check.db"
    p = Path(raw)
    return p if p.is_absolute() else ProjectPaths.global_home_path.parent / p


def test_db_path() -> Path:
    return _test_db_path()

DB_PATH = _test_db_path() if _TESTING else _current_project_db()


def _seed_prompt_levels(con: sqlite3.Connection) -> None:
    for lang, level, name, descr in PROMPT_LEVELS:
        con.execute(
            "INSERT INTO prompt_levels (lang, level, name, descr) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(lang, level) DO UPDATE SET "
            "  name = excluded.name, descr = excluded.descr",
            (lang, level, name, descr))


def get_prompt_levels(lang: str) -> list[str]:
    """Section names in placement order (ORDER BY level)."""
    with connect() as con:
        rows = con.execute(
            "SELECT name FROM prompt_levels WHERE lang = ? ORDER BY level",
            (lang,)).fetchall()
    return [r["name"] for r in rows]


def all_prompt_levels() -> set[str]:
    """Every section name across languages — parse_findings is
    language-agnostic: it accepts a report written in any of them."""
    with connect() as con:
        rows = con.execute("SELECT name FROM prompt_levels").fetchall()
    return {r["name"] for r in rows}


def _tokens_bucket(con, where: str, params: tuple) -> dict | None:
    row = con.execute(f"SELECT {_TOKENS_AGG} FROM llmruns WHERE {where}",
                      params).fetchone()
    return dict(row) if row and row["runs"] else None


def _schema_sql() -> str:
    """Load schema from config/check.sql. Cached after first read.

    Schema lives in a separate .sql file so it can be viewed/diffed
    as plain SQL, opened in sqlite3/dbeaver/pgAdmin, syntax-highlighted
    by editors — without the triple-quoted Python string noise.
    """
    global _schema_cache
    if _schema_cache is None:
        _schema_cache = ProjectPaths.global_schema_path.read_text(encoding="utf-8")
    return _schema_cache

def _now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


def check_extensions() -> list[str]:
    raw = get_param("check", "extensions", ".c,.h")
    return [e.strip().lower() for e in raw.split(",") if e.strip()]


def param(module: str, name: str):
    """Typed value; the default comes from DEFAULTS, so no caller ever
    repeats a literal (works even before the row exists)."""
    return get_param(module, name, PARAMS[(module, name)])


def test_param(name: str):
    return param("test", name)


def report_excluded(report_path) -> list[str]:
    with connect() as con:
        row = con.execute("SELECT excluded_dirs FROM report WHERE path = ?",
                          (_rel(report_path),)).fetchone()
    if row and row["excluded_dirs"]:
        return row["excluded_dirs"].split(",")
    return parse_excluded_tag(report_path.stem)   # not ingested yet

def status_proposals(status: str, project: str = "", keys: str = "") -> str:
    """English next-step guidance for a status, with <project>/<keys>
    substituted. Empty for terminal/no-guidance statuses."""

    with connect() as con:
        row = con.execute("SELECT proposals FROM statuses WHERE name = ?",
                          (status,)).fetchone()
    text = (row["proposals"] if row else "") or ""
    return (text.replace("<project>", project or "<project>")
                .replace("<keys>", keys or "<keys>"))

def report_kind(report_path) -> str:
    with connect() as con:
        row = con.execute("SELECT kind FROM report WHERE path = ?",
                          (_rel(report_path),)).fetchone()
    return (row["kind"] if row else "") or ""


def ensure_report(report_path: Path | str, *,
                  module: str,
                  kind: str = "full",
                  model: str | None = None) -> int | None:
    """Make sure an on-disk report has a row in the DB; adopt it if not.
    An existing row with zero issues is healed (re-parsed, insert-only);
    an existing row WITH issues is never touched."""

    rel = _rel(report_path)
    p = Path(report_path)

    existing = report_id_by_path(report_path)
    if existing is not None:
        runid = report_runid(report_path)
        _heal_empty_report(existing, runid, p, rel)
        return runid

    try:
        findings = parse_findings(p.read_text(encoding="utf-8"))
    except OSError as exc:
        print(f"[ai-checker] db: cannot adopt {rel}: {exc}", file=sys.stderr)
        return None

    # rotate_reports() may have moved an already-ingested report into
    # hist/. Re-point the existing row instead of duplicating it.
    with connect() as con:
        row = con.execute(
            "SELECT id, run_id FROM report WHERE module = ? AND path LIKE ?",
            (module, "%/" + p.name)).fetchone()
        if row:
            con.execute("UPDATE report SET path = ? WHERE id = ?",
                        (rel, row["id"]))
            _heal_empty_report(row["id"], row["run_id"], p, rel)
            return row["run_id"]

    started = datetime.fromtimestamp(p.stat().st_mtime)
    ts = started.strftime("%Y-%m-%dT%H:%M:%S")
    with connect() as con:
        runid = con.execute(
            "INSERT INTO llmruns (kind, url, name, start_time, end_time, "
            "  status, in_tokens, out_tokens, requests) "
            "VALUES ('check', '(adopted)', ?, ?, ?, 'ok', 0, 0, 0)",
            (model, ts, ts)).lastrowid

    ingest_report(module=module, 
                  report_path=p, 
                  model=model,
                  kind=kind, 
                  started=started, 
                  duration_s=None,
                  findings=findings, 
                  runid=runid)
    print(f"[ai-checker] db: adopted {rel} "
          f"({len(findings)} issue(s), runid={runid})", file=sys.stderr)
    return runid


def has_any_report() -> bool:
    """True if check.db exists and contains at least one report row.

    Does not create the DB if it is missing; does not raise on a
    half-built or corrupt file — callers get False and decide.
    """
    if not DB_PATH.is_file():
        return False
    try:
        with connect() as con:
            n = con.execute("SELECT COUNT(*) FROM report").fetchone()[0]
            return n > 0
    except Exception:  # noqa: BLE001
        return False
    

def finding_key_str(finding) -> str:
    """Canonical 'chunk/local_id' for display and FIXLIST.

    Accepts a dict (from parse_findings) or a raw str id.
    """
    if isinstance(finding, dict):
        chunk, local = issue_key(finding)
    else:
        chunk, local = split_finding_id(str(finding))
    return f"{chunk}/{local}"

def issue_key(finding: dict) -> tuple[int, int]:
    """Return (chunk_id, local_id) for a finding dict.

    '1/10'      (header) -> (1, 10)
    '16' chunk1 (table)  -> (1, 1016)
    '16' chunk2 (table)  -> (2, 1016)

    Headers carry their chunk in the id, so chunk=parse, local=parse.
    Tables/lists carry only the row number; we keep the report's
    current chunk and offset the local id past TABLE_LOCAL_BASE so
    rows never collide with header locals of the same chunk.
    """
    fid = str(finding.get("id", ""))
    chunk = int(finding.get("chunk", 1))
    kind = finding.get("kind", "header")
    if "/" in fid:
        a, b = fid.split("/", 1)
        return int(a), int(b)
    local = int(fid) if fid.isdigit() else 0
    if kind in ("table", "list"):
        return chunk, TABLE_LOCAL_BASE + local
    return chunk, local


def split_finding_id(fid: str) -> tuple[int, int]:
    """Legacy: '1/10' -> (1, 10); bare '16' -> (1, 1016).

    Bare ids cannot carry their chunk; this fallback assumes chunk 1.
    Prefer passing the finding dict to update_issue_status/get_status.
    """
    if "/" in fid:
        a, b = fid.split("/", 1)
        return int(a), int(b)
    return 1, TABLE_LOCAL_BASE + int(fid)

def resolved_finding_keys(report_path: Path | str,
                          reopen: frozenset[str] = frozenset()
                          ) -> set[tuple[int, int]]:
    """Keys of resolved findings. `reopen` excludes specific statuses
    from the resolved set, so propose mode can re-process
    analyze-by-dev / no-action while merged/rejected stay closed."""
    rel = _rel(report_path)
    q = ("SELECT chunk_id, local_id, status FROM issue "
         "WHERE report_id = (SELECT id FROM report WHERE path = ?) "
         f"AND {_RESOLVED_SQL}")
    with connect() as con:
        rows = con.execute(q, (rel,)).fetchall()
    return {(r["chunk_id"], r["local_id"]) for r in rows
            if r["status"] not in reopen}


def resolved_finding_ids(report_path: Path | str) -> set[str]:
    """Тот же предикат, что и resolved_finding_keys (раньше расходились)."""
    rel = _rel(report_path)
    with connect() as con:
        rows = con.execute(
            "SELECT finding_id FROM issue "
            "WHERE report_id = (SELECT id FROM report WHERE path = ?) "
            f"AND {_RESOLVED_SQL}", (rel,)).fetchall()
    return {r["finding_id"] for r in rows}

def _rel(path: Path | str) -> str:
    """Store report path relative to OUT_ROOT (tool data dir), not ROOT.
    Reports live OUTSIDE the reviewed repo now."""

    p = Path(path)
    try:
        return str(p.resolve().relative_to(OUT_ROOT))
    except ValueError:
        return str(p)


_seeded: set[str] = set()      # DB_PATH, для которых сиды применены

def _apply_seeds(con: sqlite3.Connection) -> None:
    """Реестр сидов + валидация, к открытому соединению."""
    from seeds import run_all
    run_all(con)
    errors, critical = validate_params()
    if critical:
        for e in critical:
            print(f"[ai-checker] ERROR: {e}", file=sys.stderr)
        sys.exit("Parameter validation failed")
    if errors:
        for e in errors:
            print(f"[ai-checker] warn: {e}", file=sys.stderr)


@contextmanager
def connect():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH)
    con.execute("PRAGMA foreign_keys = ON")
    con.execute("PRAGMA journal_mode = WAL")
    con.row_factory = sqlite3.Row
    try:
        v = con.execute("PRAGMA user_version").fetchone()[0]
        if v == 0:
            con.executescript(_schema_sql())
            con.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        elif v != SCHEMA_VERSION:
            raise RuntimeError(
                f"check.db schema v{v}, expected v{SCHEMA_VERSION}; "
                f"delete {DB_PATH} to recreate (data will be lost)")
        # Сиды — один раз за процесс. Помечаем ДО вызова, чтобы
        # вложенные connect() (из get_param в сидах) не рекурсились.
        key = str(DB_PATH)
        if key not in _seeded:
            _seeded.add(key)
            seeds.run_all(con)
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def seed_defaults() -> None:
    try:
        with connect():
            pass                    # connect() применил реестр сидов
    except Exception as exc:        # noqa: BLE001
        print(f"[ai-checker] warn: seed_defaults failed: {exc}",
              file=sys.stderr)
    errors, critical = validate_params()
    if critical:
        for e in critical:
            print(f"[ai-checker] ERROR: {e}", file=sys.stderr)
        sys.exit("Parameter validation failed")
    if errors:
        for e in errors:
            print(f"[ai-checker] warn: {e}", file=sys.stderr)

def current_commit() -> tuple[str | None, str | None]:
    """Return (sha40, branch). None on non-git checkout."""
    try:
        sha = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True,
            stderr=subprocess.DEVNULL, timeout=2).strip()
        branch = subprocess.check_output(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=ROOT,
            text=True, stderr=subprocess.DEVNULL, timeout=2).strip()
        if sha and sha != "HEAD":
            return sha, branch
    except (OSError, subprocess.SubprocessError):
        pass
    return None, None

def report_id_by_path(report_path: Path | str) -> int | None:
    rel = _rel(report_path)
    with connect() as con:
        row = con.execute(
            "SELECT id FROM report WHERE path = ?", (rel,)).fetchone()
    return row["id"] if row else None


def _heal_empty_report(report_id: int, runid: int | None,
                       p: Path, rel: str) -> None:
    """A report row with ZERO issues whose .md parses to >0 is the
    signature of a broken-parser ingest: the row was created empty and
    every later status write matched nothing. Re-insert issues INTO the
    existing row. Never DELETE/re-ingest: that would reset base_sha to
    the current HEAD and drop baseline_branch/links."""
    with connect() as con:
        n = con.execute("SELECT COUNT(*) FROM issue WHERE report_id = ?",
                        (report_id,)).fetchone()[0]
    if n:
        return
    try:
        findings = parse_findings(p.read_text(encoding="utf-8"))
    except OSError:
        return
    if not findings:
        return                      # legitimately empty report: leave alone
    with connect() as con:
        added = _insert_issues(con, report_id, runid or 0,
                               findings, _now_iso())
    if added:
        print(f"[ai-checker] db: healed empty report {rel}: "
              f"+{added} issue(s) (runid={runid})", file=sys.stderr)


def _insert_issues(con, report_id: int, 
                   runid: int,
                   findings: list[dict], 
                   now: str,
                   engine: str = "chunk") -> int:
    inserted = skipped = 0
    for f in findings:
        fid = f.get("id", "")
        if not fid:
            continue
        try:
            chunk_id, local_id = issue_key(f)
        except (ValueError, TypeError):
            continue
        title = f["text"].splitlines()[0][:120]
        try:
            con.execute(
                "INSERT INTO issue "
                "(report_id, runid, finding_id, chunk_id, local_id, "
                " section, title, text, status, engine, symbol, graph_name, dt) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (report_id, runid or 0, fid, chunk_id, local_id,
                 f["section"], title, f["text"], STATUS_ADDED,
                 engine, f.get("symbol"), f.get("graph_name"), now))
            inserted += 1
        except sqlite3.IntegrityError:
            skipped += 1
    if skipped:
        print(f"  ERROR: {skipped} duplicate finding(s) skipped",
              file=sys.stderr)
    return inserted


def ingest_report(*, module: str, report_path: Path, model: str,
                  kind: str, started: datetime, duration_s: float,
                  findings: list[dict],
                  runid: int | None = None,
                  baseline_branch: str | None = None,
                  engine: str = "chunk") -> None:
    """Insert base_commit, report and all findings with default status.

    Idempotent w.r.t. report.path: if a report with the same path was
    already ingested, it is deleted (cascade) and re-inserted.
    """
    
    sha, branch = current_commit()
    if sha is None:
        print("[ai-checker] db: not a git repo, skipping ingest",
              file=sys.stderr)
        return
    now = _now_iso()
    rel = _rel(report_path)

    with connect() as con:
        con.execute(
            "INSERT OR IGNORE INTO base_commit "
            "(sha, short_sha, branch, first_dt) VALUES (?, ?, ?, ?)",
            (sha, sha[:7], branch, now))
        con.execute("DELETE FROM report WHERE path = ?", (rel,))
        cur = con.execute(
            "INSERT INTO report "
            "(module, path, base_sha, model, kind, started, "
            " duration_s, run_id, baseline_branch, dt) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (module, rel, sha, model, kind,
             started.strftime("%Y-%m-%dT%H:%M:%S"), duration_s,
             runid, baseline_branch, now))
        report_id = cur.lastrowid

        _inserted = _insert_issues(con, 
                                   report_id, 
                                   runid, 
                                   findings, 
                                   now,
                                   engine)

def _key_for(finding) -> tuple[str, int, int]:
    """Return (fid_text, chunk_id, local_id) from a finding dict or str."""
    if isinstance(finding, dict):
        fid = str(finding.get("id", ""))
        chunk, local = issue_key(finding)
        return fid, chunk, local
    fid = str(finding)
    chunk, local = split_finding_id(fid)
    return fid, chunk, local

def close_period(runid: int) -> tuple[int, list[str]]:
    """Close previous periods for projects touched by this run.

    Non-'fixed' issues in older reports of the same project become
    'stale'; their fix_* references are cleared. 'fixed' issues are
    terminal and preserved (they represent already-merged commits).

    Returns (n_stale_issues, branches_to_check) — the SECOND element
    includes fix_branch from BOTH stale and fixed issues, because
    a fixed issue's branch may still be lying around in git even
    after merge. The caller (check.py) filters merged-vs-unmerged
    via gitutil.merged_branches() and deletes only merged ones.
    """
        
    now = _now_iso()
    branches: list[str] = []
    total = 0

    with connect() as con:
        modules = [r["module"] for r in con.execute(
            "SELECT DISTINCT module FROM report WHERE run_id = ?",
            (runid,)).fetchall()]

        for module in modules:
            this_ids = [r["id"] for r in con.execute(
                "SELECT id FROM report WHERE run_id = ? AND module = ?",
                (runid, module)).fetchall()]
            if not this_ids:
                continue

            ph_this = ",".join("?" * len(this_ids))
            older = [r["id"] for r in con.execute(
                f"SELECT id FROM report WHERE module = ? "
                f"  AND id NOT IN ({ph_this})",
                (module, *this_ids)).fetchall()]
            if not older:
                continue

            ph_old = ",".join("?" * len(older))

            # Collect ALL fix_branch refs from older reports, including
            # those of 'fixed' issues (merged earlier but branch may
            # still exist). Caller filters merged vs unmerged.
            for r in con.execute(
                    f"SELECT DISTINCT fix_branch FROM issue WHERE "
                    f"  report_id IN ({ph_old}) "
                    f"  AND fix_branch IS NOT NULL",
                    (*older,)).fetchall():
                if r["fix_branch"]:
                    branches.append(r["fix_branch"])

            # Mark stale, clear fix_* refs
            # from . import status as db_status
            cur = con.execute(
                f"UPDATE issue SET status = ?, "
                f"  fix_branch = NULL, fix_commit = NULL, "
                f"  fix_subject = NULL, dt = ? WHERE "
                f"  report_id IN ({ph_old}) "
                f"  AND status IN (SELECT status FROM transition_status "
                f"                 WHERE actor = ? AND new_status = ? "
                f"                   AND allowed = 'y')",
                (STATUS_STALE, now, *older, db_status.ACT_STALE, STATUS_STALE))
            total += cur.rowcount

    return total, branches

def update_issue_status(report_path, 
                        finding, 
                        status, *,
                        reason=None, 
                        direction=None,
                        fix_branch=None, 
                        fix_commit=None,
                        fix_subject=None,
                        fix_runid=None) -> bool:
    """Update one issue. `finding` is a dict (preferred) or str id."""

    if status not in STATUSES:
        raise ValueError(f"unknown status {status!r}")
    try:
        _fid, chunk_id, local_id = _key_for(finding)
    except (ValueError, TypeError):
        return False
    rel = _rel(report_path)
    with connect() as con:
        cur = con.execute(
            "UPDATE issue SET "
            "  status = ?, dt = ?, "
            "  reason = COALESCE(?, reason), "
            "  direction = COALESCE(?, direction), "
            "  fix_branch = COALESCE(?, fix_branch), "
            "  fix_commit = COALESCE(?, fix_commit), "
            "  fix_subject = COALESCE(?, fix_subject), "
            " fix_runid = COALESCE(?, fix_runid) "
            "WHERE report_id = (SELECT id FROM report WHERE path = ?) "
            "  AND chunk_id = ? AND local_id = ?",
            (status, _now_iso(), reason, direction,
             fix_branch, fix_commit, fix_subject, fix_runid,
             rel, chunk_id, local_id))
        return cur.rowcount > 0

def get_status(report_path: Path | str, finding) -> str | None:
    try:
        _fid, chunk_id, local_id = _key_for(finding)
    except (ValueError, TypeError):
        return None
    rel = _rel(report_path)
    with connect() as con:
        row = con.execute(
            "SELECT status FROM issue WHERE "
            "report_id = (SELECT id FROM report WHERE path = ?) "
            "AND chunk_id = ? AND local_id = ?",
            (rel, chunk_id, local_id)).fetchone()
    return row["status"] if row else None

def save_proposal(report_path, finding, *,
                  edits, commit_msg, reason,
                  runid: int,              # check-runid (from issue)
                  fix_runid: int,           # fix-runid (from llmruns)
                  commit_subject: str = "",
                  seq: int | None = None) -> bool:
    """Cache 1-2 validated local-fix edits.

    `runid` is the check-run id (issue.runid). `fix_runid` is the
    current fix run id. `seq` auto-increments per (runid, issue_id)
    when omitted, so re-running ai-fix in a new fix-run preserves
    the previous proposal as history.
    """
    if not edits:
        return False
    try:
        _fid, chunk_id, local_id = _key_for(finding)
    except (ValueError, TypeError):
        return False
    rel = _rel(report_path)
    first = edits[0]

    with connect() as con:
        row = con.execute(
            "SELECT id FROM issue WHERE "
            "report_id = (SELECT id FROM report WHERE path = ?) "
            "AND chunk_id = ? AND local_id = ?",
            (rel, chunk_id, local_id)).fetchone()
        if not row:
            return False
        issue_id = row["id"]

        if seq is None:
            r = con.execute(
                "SELECT COALESCE(MAX(seq), 0) + 1 FROM proposal_commit "
                "WHERE runid = ? AND issue_id = ?",
                (runid, issue_id)).fetchone()
            seq = r[0]

        con.execute(
            "INSERT OR REPLACE INTO proposal_commit "
            "(runid, issue_id, seq, fix_runid, file, old_snippet, "
            " new_snippet, explanation, commit_msg, commit_subject, "
            " reason, file_sha256, edits_json, dt) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (runid, issue_id, seq, fix_runid,
             first["file"], first["old_snippet"], first["new_snippet"],
             first.get("explanation", ""),
             commit_msg, commit_subject, reason,
             first.get("file_sha256", ""),
             json.dumps(edits, ensure_ascii=False),
             _now_iso()))
        return True

def latest_runid_by_project() -> dict[str, int]:
    """Most recent check-runid per module (from report.run_id).

    Used by 'make ai-status' to label each row as 'module(N)' so the
    numbers are tied to a concrete run. Stale reports do not contribute —
    MAX picks the newest report per module.
    """
    with connect() as con:
        rows = con.execute(
            "SELECT module, MAX(run_id) AS rid "
            "FROM report GROUP BY module"
        ).fetchall()
    return {r["module"]: r["rid"] for r in rows if r["rid"]}

def report_runid(report_path: Path | str) -> int | None:
    """Return report.run_id for this report, or None (legacy / not ingested)."""

    rel = _rel(report_path)
    with connect() as con:  # обычный connect
        row = con.execute(
            "SELECT run_id FROM report WHERE path = ?", (rel,)).fetchone()
    return row["run_id"] if row else None

def load_proposal(report_path: Path | str, finding) -> dict | None:
    """Load the newest proposal for an issue (max seq)."""
    try:
        _fid, chunk_id, local_id = _key_for(finding)
    except (ValueError, TypeError):
        return None
    rel = _rel(report_path)
    with connect() as con:
        row = con.execute(
            "SELECT p.runid, p.seq, p.fix_runid, p.commit_msg, "
            "       p.commit_subject, p.reason, p.dt, p.edits_json, "
            "       p.file, p.old_snippet, p.new_snippet, "
            "       p.explanation, p.file_sha256 "
            "FROM proposal_commit p JOIN issue i ON i.id = p.issue_id "
            "JOIN report r ON r.id = i.report_id "
            "WHERE r.path = ? AND i.chunk_id = ? AND i.local_id = ? "
            "ORDER BY p.seq DESC LIMIT 1",
            (rel, chunk_id, local_id)).fetchone()
    if not row:
        return None
    edits: list[dict]
    if row["edits_json"]:
        try:
            edits = json.loads(row["edits_json"])
        except json.JSONDecodeError:
            edits = []
    else:
        edits = []
    if not edits:
        # legacy single-file proposal
        edits = [{
            "file": row["file"],
            "old_snippet": row["old_snippet"],
            "new_snippet": row["new_snippet"],
            "explanation": row["explanation"] or "",
            "file_sha256": row["file_sha256"] or "",
        }]
    return {"runid": row["runid"], "seq": row["seq"],
            "fix_runid": row["fix_runid"],
            "commit_msg": row["commit_msg"] or "",
            "commit_subject": row["commit_subject"] or "",
            "reason": row["reason"] or "",
            "dt": row["dt"] or "",
            "edits": edits}

def issue_runid(report_path: Path | str, finding) -> int | None:
    """Return issue.runid (check-runid) for this finding, or None."""
    try:
        _fid, chunk_id, local_id = _key_for(finding)
    except (ValueError, TypeError):
        return None
    rel = _rel(report_path)
    with connect() as con:
        row = con.execute(
            "SELECT runid FROM issue WHERE "
            "report_id = (SELECT id FROM report WHERE path = ?) "
            "AND chunk_id = ? AND local_id = ?",
            (rel, chunk_id, local_id)).fetchone()
    return row["runid"] if row else None

def clear_proposal(report_path: Path | str, finding,
                   seq: int | None = None) -> int:
    """Delete one proposal (seq given) or all for an issue. Returns count."""
    try:
        _fid, chunk_id, local_id = _key_for(finding)
    except (ValueError, TypeError):
        return 0
    rel = _rel(report_path)
    with connect() as con:
        if seq is None:
            cur = con.execute(
                "DELETE FROM proposal_commit WHERE issue_id = ("
                "  SELECT id FROM issue WHERE "
                "    report_id = (SELECT id FROM report WHERE path = ?) "
                "    AND chunk_id = ? AND local_id = ?)",
                (rel, chunk_id, local_id))
        else:
            cur = con.execute(
                "DELETE FROM proposal_commit WHERE seq = ? AND issue_id = ("
                "  SELECT id FROM issue WHERE "
                "    report_id = (SELECT id FROM report WHERE path = ?) "
                "    AND chunk_id = ? AND local_id = ?)",
                (seq, rel, chunk_id, local_id))
        return cur.rowcount

def _seed_data_transfer(con: sqlite3.Connection) -> None:
    """Insert rules only if the row is missing: DB edits must survive reseeding."""
    now = _now_iso()
    for tname, colname, value, descr, direction in DATA_TRANSFER:
        con.execute(
            "INSERT OR IGNORE INTO data_transfer "
            "(tname, colname, value, descr, direction, dt) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (tname, colname, value, descr, direction, now))

def _seed_statuses(con: sqlite3.Connection) -> None:
    """Ensure all known statuses exist; refresh descr, preserve terminal.

    descr comes from code (docs must follow the code, e.g. after a
    translation change). terminal is local policy — a user may flip
    'failed' to 0 to allow retries, and seeding must not undo that.
    """
    for name, (descr, terminal, resolved) in STATUSES_META.items():
        con.execute(
            "INSERT INTO statuses (name, descr, terminal) "
            "VALUES (?, ?, ?) "
            "ON CONFLICT(name) DO UPDATE SET descr = excluded.descr",
            (name, descr, int(terminal)))
    for st, text in STATUS_PROPOSALS.items():
        con.execute("UPDATE statuses SET proposals = ? WHERE name = ?",
                            (text, st))


def _param_str(value) -> str:
    """Canonical storage form: booleans as '1'/'0' (never 'True'/'False'),
    so value and default_value render identically in ai-config."""
    if isinstance(value, bool):
        return "1" if value else "0"
    return str(value)


def _seed_params(con: sqlite3.Connection) -> None:
    """Insert missing params; normalize legacy bool spellings. Idempotent.

    default_value is code-owned -> always refreshed to canonical.
    A user-set value keeps its meaning: only legacy 'true'/'false' are
    rewritten to '1'/'0'; an explicit '1'/'0' is left untouched.
    """
    now = _now_iso()
    for (cat, name), default in DEFAULTS.items():
        sv = _param_str(default)
        con.execute(
            "INSERT OR IGNORE INTO params "
            "(module, name, value, default_value, dt) "
            "VALUES (?, ?, ?, ?, ?)",
            (cat, name, sv, sv, now))
        if isinstance(default, bool):
            con.execute(
                "UPDATE params SET default_value = ? "
                "WHERE module = ? AND name = ?",
                (sv, cat, name))
            con.execute(
                "UPDATE params SET value = '1' "
                "WHERE module = ? AND name = ? AND lower(value) = 'true'",
                (cat, name))
            con.execute(
                "UPDATE params SET value = '0' "
                "WHERE module = ? AND name = ? AND lower(value) = 'false'",
                (cat, name))


def _seed_prompt_files(con: sqlite3.Connection) -> None:
    for (ptype, lang), (filename, descr) in PROMPT_FILES_META.items():
        con.execute(
            "INSERT INTO prompt_files (type, lang, filename, descr) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(type, lang) DO UPDATE SET "
            "  filename = excluded.filename, descr = excluded.descr",
            (ptype, lang, filename, descr))


def prompt_filename(ptype: str, lang: str) -> str:
    with connect() as con:
        row = con.execute(
            "SELECT filename FROM prompt_files "
            "WHERE type = ? AND lang = ?", (ptype, lang)).fetchone()
    if not row:
        raise KeyError(f"no prompt_files row for ({ptype!r}, {lang!r})")
    return row["filename"]


def load_prompt(ptype: str, lang: str, engine: str | None = None,
                projname: str | None = None, module: str | None = None,
                **subs: str) -> str:
    """Read prompts/<filename> from the registry, substitute
    {placeholders} literally. Missing row/file = loud error.
    
    NEW: {analyze-categories} and {engine-cache} are auto-generated
    from check_categories and check_engine_caches tables.
    """

    from common import AI_ROOT
    path = AI_ROOT / "prompts" / prompt_filename(ptype, lang)
    if not path.is_file():
        raise FileNotFoundError(f"prompt file missing: {path}")
    
    text = path.read_text(encoding="utf-8")
    
    # Auto-generate dynamic sections
    if "{analyze-categories}" in text and engine:
        cats = get_check_categories(engine, lang, projname or "", module or ".")
        if cats:
            cat_lines = "\n".join(f"- {c['descr']}" for c in cats)
            text = text.replace("{analyze-categories}", cat_lines)
    
    if "{engine-cache}" in text and engine:
        cache_hint = get_engine_cache_hint(engine, lang)
        text = text.replace("{engine-cache}", cache_hint)
    
    # Standard substitutions
    for key, val in subs.items():
        text = text.replace("{" + key + "}", val)
    
    return text


def seed_defaults() -> None:
    """Public entry point: ensure all known params exist.

    Best-effort: a failure here must not abort a run — callers always
    have their in-code defaults as a fallback. We log once, so a
    persistent problem (corrupt DB, read-only mount) is visible.
    """
    try:
        with connect() as con:
            _seed_all(con)
    except Exception as exc:  # noqa: BLE001
        print(f"[ai-checker] warn: seed_defaults failed: {exc}",
              file=sys.stderr)
        
    # Validate params AFTER seeding (otherwise validate_params may
    # read an empty table on first run)
    errors, critical = validate_params()
    if critical:
        for e in critical:
            print(f"[ai-checker] ERROR: {e}", file=sys.stderr)
        sys.exit("Parameter validation failed")
    if errors:
        for e in errors:
            print(f"[ai-checker] warn: {e}", file=sys.stderr)


def _seed_all(con: sqlite3.Connection) -> None:
    _seed_statuses(con)
    _seed_engines(con)
    _seed_params(con)
    _seed_prompt_levels(con)
    _seed_prompt_files(con)
    _seed_data_transfer(con)
    _seed_projmodules_default(con)
    _seed_projfiletypes(con)
    _seed_projdefexclude(con)
    _seed_strategy_defaults(con)
    _seed_check_categories(con)
    _seed_engine_caches(con)
    from . import status as db_status
    db_status.seed(con)

def all_statuses() -> list[dict]:
    """Справочник в порядке вставки — для status.py."""
    with connect() as con:
        return [dict(r) for r in con.execute(
            "SELECT name, descr, terminal FROM statuses ORDER BY rowid")]


_terminal_cache: frozenset[str] | None = None


def terminal_statuses() -> frozenset[str]:
    """Конечные статусы из БД. Кэш на процесс; при битой БД — fallback
    на STATUSES_META (БД не должна ронять пайплайн)."""
    global _terminal_cache
    if _terminal_cache is None:
        fallback = frozenset(n for n, (_, t, _r) in STATUSES_META.items() if t)
        try:
            with connect() as con:
                rows = con.execute(
                    "SELECT name FROM statuses WHERE terminal = 1").fetchall()
            _terminal_cache = frozenset(r["name"] for r in rows) or fallback
        except Exception:  # noqa: BLE001
            return fallback        # ошибку не кэшируем
    return _terminal_cache

def resolved_statuses() -> frozenset[str]:
    """Конечные статусы из БД. Кэш на процесс; при битой БД — fallback
    на STATUSES_META (БД не должна ронять пайплайн)."""
    global _terminal_cache
    if _terminal_cache is None:
        fallback = frozenset(n for n, (_, t, r) in STATUSES_META.items() if t)
        try:
            with connect() as con:
                rows = con.execute(
                    "SELECT name FROM statuses WHERE resolved = 1").fetchall()
            _terminal_cache = frozenset(r["name"] for r in rows) or fallback
        except Exception:  # noqa: BLE001
            return fallback        # ошибку не кэшируем
    return _terminal_cache


def is_terminal(status: str | None) -> bool:
    return status is not None and status in terminal_statuses()


def fixed_issues(module: str | None = None,
                 latest_only: bool = False) -> list[dict]:
    """Issues awaiting merge, oldest first (merge in commit order)."""

    q = ("SELECT i.id, i.runid, i.chunk_id, i.local_id, i.section, "
         "       i.title, i.fix_branch, i.fix_commit, r.module "
         "FROM issue i JOIN report r ON r.id = i.report_id "
         "WHERE i.status = ? AND i.fix_branch IS NOT NULL ")
    params: list = [STATUS_FIXED]
    if module:
        q += "AND r.module = ? "
        params.append(module)
    if latest_only:
        q += ("AND r.id = (SELECT MAX(id) FROM report "
              "WHERE module = r.module) ")
    q += "ORDER BY r.module, i.runid, i.chunk_id, i.local_id"
    with connect() as con:
        return [dict(r) for r in con.execute(q, params)]


def unmerged_rows(project: str | None = None) -> list[dict]:
    """Display rows for fixes AWAITING MERGE: status='fixed' with a
    fix_branch. added/failed/proposed-to-fix are NOT unmerged — they
    have no commit yet and belong to the regular status view."""
    out: list[dict] = []
    for i in fixed_issues(project):
        d = dict(i)
        d["status"] = STATUS_FIXED
        d["key"] = f"{i['runid']}/{i['chunk_id']}/{i['local_id']}"
        link = remote_link(i["id"])
        d["remote_id"] = (link or {}).get("remote_id", "")
        out.append(d)
    return out


def mark_merged(issue_id: int, merge_commit: str) -> bool:
    """fixed -> merged. Guarded by status so re-runs are idempotent."""

    # from . import status as db_status
    if not db_status.can_transition(STATUS_FIXED, db_status.ACT_MERGE,
                                    STATUS_MERGED):
        print("  warn: merge transition disabled in transition_status",
              file=sys.stderr)
        return False
    now = _now_iso()
    with connect() as con:
        cur = con.execute(
            "UPDATE issue SET status = ?, merge_commit = ?, merged_dt = ?, "
            " fix_branch = NULL,  dt = ? WHERE id = ? AND status = ?",
            (STATUS_MERGED, merge_commit, now, now, issue_id, STATUS_FIXED))
    return cur.rowcount > 0


def get_current_project() -> str | None:
    """Current attachment name (runsdata/lock.current.<proj>), or None."""
    if _TESTING:
        return None
    lf = current_lock()
    return lock_project(lf) if lf else None


def get_project_files(file_type: str | None = None,
                      include_deleted: bool = False,
                      include_excluded: bool = False,
                      module: str | None = None) -> list[dict]:
    q = ("SELECT f.name, f.type, f.module, f.descr, f.del, f.excl, "
         "       m.excl AS module_excl "
         "FROM projfiles f JOIN projmodules m ON m.name = f.module "
         "WHERE 1=1")
    params: list = []
    if not include_deleted:
        q += " AND f.del = 0"
    if not include_excluded:
        q += " AND f.excl = 0 AND m.excl = 0"
    if file_type:
        q += " AND f.type = ?"
        params.append(file_type)
    if module:
        q += " AND f.module = ?"
        params.append(module)
    with connect() as con:
        return [dict(r) for r in con.execute(q + " ORDER BY f.name", params)]


def get_project_paths() -> list[str]:
    """Absolute paths where proj.py scans for files."""
    with connect() as con:
        rows = con.execute("SELECT path FROM projpaths ORDER BY path").fetchall()
    return [r["path"] for r in rows]


def get_file_types() -> list[dict]:
    """All file type definitions."""
    with connect() as con:
        return [dict(r) for r in con.execute(
            "SELECT type, extension, descr FROM projfiletypes ORDER BY type")]


def get_param(category: str, name: str, default):
    """Return typed value from params. Falls back to `default`."""
    try:
        with connect() as con:
            row = con.execute(
                "SELECT value FROM params "
                "WHERE module = ? AND name = ?",
                (category, name)).fetchone()
        if not row:
            return default
        raw = row["value"]
        if isinstance(default, bool):
            return raw.lower() in ("1", "true", "yes", "y", "on")
        if isinstance(default, int):
            return int(raw)
        if isinstance(default, float):
            return float(raw)
        return raw
    except Exception:  # noqa: BLE001
        return default


def set_param(module: str, name: str, value) -> bool:
    """Update value. If `value` is None, reset to default_value."""
    try:
        with connect() as con:
            if value is None:
                cur = con.execute(
                    "UPDATE params SET value = default_value, dt = ? "
                    "WHERE module = ? AND name = ?",
                    (_now_iso(), module, name))
            else:
                cur = con.execute(
                    "UPDATE params SET value = ?, dt = ? "
                    "WHERE module = ? AND name = ?",
                    (str(value), _now_iso(), module, name))
            return cur.rowcount > 0
    except Exception:  # noqa: BLE001
        return False


def all_params() -> list[dict]:
    with connect() as con:
        rows = con.execute(
            "SELECT p.module, m.descr, p.name, p.value, "
            "       p.default_value, p.dt "
            "FROM params p JOIN appmodules m ON m.name = p.module "
            "ORDER BY p.module, p.name").fetchall()
    return [dict(r) for r in rows]


def all_modules() -> list[dict]:
    with connect() as con:
        rows = con.execute(
            "SELECT name, descr FROM appmodules ORDER BY name").fetchall()
    return [dict(r) for r in rows]

def summary_by_project_status(latest_only: bool = True) -> dict[str, dict[str, int]]:
    """Returns {module: {status: count}} for the latest report per module.
    Uses LEFT JOIN so projects with 0 issues (empty reports) still appear
    and get an aggregate status like 'empty'.
    """

    where = ("WHERE r.id = (SELECT MAX(id) FROM report WHERE module = r.module) "
             if latest_only else "")
    with connect() as con:
        rows = con.execute(
            "SELECT r.module, i.status, COUNT(i.id) AS n "
            "FROM report r LEFT JOIN issue i ON r.id = i.report_id "
            f"{where} "
            "GROUP BY r.module, i.status "
            "ORDER BY r.module, i.status").fetchall()
            
    out: dict[str, dict[str, int]] = {}
    for r in rows:
        mod = r["module"]
        if mod not in out:
            out[mod] = {}
        if r["status"]:  # skip the NULL status row produced by LEFT JOIN
            out[mod][r["status"]] = r["n"]
    return out


def project_aggregate_status(counts: dict[str, int]) -> str:
    """Single status for a project based on its issue counts.

    Priority (highest first):
      needs-review   — any issue needs a human (analyze-by-dev, failed)
      in-progress    — has proposed-to-fix or raw 'added'
      solved         — only terminal (fixed/rejected/stale/no-action)
      empty          — no issues at all
    """

    if not counts:
        return "empty"
    attention = counts.get(STATUS_ANALYZE, 0) + counts.get(STATUS_FAILED, 0)
    active    = counts.get(STATUS_ADDED, 0) + counts.get(STATUS_PROPOSED, 0)
    awaiting  = counts.get(STATUS_FIXED, 0)
    term      = terminal_statuses()
    terminal = sum(n for s, n in counts.items() if s in term)

    if attention:
        return "needs-review"
    if active:
        return "in-progress"
    if awaiting:  
        return "ready-to-merge"
    if terminal:
        return "solved"
    return "empty"

def finding_full_key(finding: dict, runid: int) -> str:
    """'<runid>/<chunk>/<local>' — globally unique across runs."""
    chunk, local = issue_key(finding)
    return f"{runid}/{chunk}/{local}"

def list_issues(module: str | None = None,
                status: str | None = None,
                latest_only: bool = True) -> list[dict]:
    """Return issue rows as plain dicts, newest report first.

    latest_only=True (default) restricts to the most recent report
    per module, so superseded ('stale') runs don't drown the view.
    Each dict has an extra 'key' = '<chunk_id>/<local_id>'.
    """
    q = ("SELECT r.module, r.id AS report_id, i.id, "
         "r.started AS report_started, i.runid AS check_runid, "
         "i.chunk_id, i.local_id, i.graph_name, i.section, i.finding_id, i.status, "
         "i.title, i.text, i.fix_branch, i.fix_commit, i.fix_subject, "
         "i.reason, i.merge_commit, i.merged_dt, "
         "r.path AS report_rel, i.dt, "
         "i.carried_from, i.carry_score, "
         "rm.backend AS remote_backend, rm.remote_id, rm.remote_url, "
         "rm.dry AS remote_dry, "
         "(SELECT s.runid || '/' || s.chunk_id || '/' || s.local_id "
         " FROM issue s WHERE s.id = i.carried_from) AS carried_key "
         "FROM issue i JOIN report r ON r.id = i.report_id "
         "LEFT JOIN issue_remote rm ON rm.issue_id = i.id "
         "  AND rm.rowid = (SELECT r2.rowid FROM issue_remote r2 "
         "                  WHERE r2.issue_id = i.id "
         "                  ORDER BY r2.dry ASC, r2.rowid DESC LIMIT 1) "
         "WHERE 1=1 ")
    params: list = []

    if module:
        q += "AND r.module = ? "
        params.append(module)
    if status:
        q += "AND i.status = ? "
        params.append(status)
    if latest_only:
        q += ("AND r.id = (SELECT MAX(id) FROM report "
              "WHERE module = r.module) ")

    q += "ORDER BY r.id DESC, i.chunk_id, i.local_id"
    with connect() as con:
        rows = con.execute(q, params).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["chunk_key"] = f"{r['chunk_id']}/{r['local_id']}"
        d["key"] = f"{r['check_runid']}/{r['chunk_id']}/{r['local_id']}"
        out.append(d)
    return out

def llmrun_start(kind: str, 
                 url: str, 
                 name: str = "",
                 actor: str | None = None) -> int:
    """Insert a new 'running' row, return runid."""
    if kind not in ("check", "fix", "doxy"):
        raise ValueError(f"unknown kind {kind!r}")
    with connect() as con:
        cur = con.execute(
            "INSERT INTO llmruns (kind, url, name, actor, start_time, status) "
            "VALUES (?, ?, ?, ?, ?, 'running')",
            (kind, url, name or None, actor, _now_iso()))
        return cur.lastrowid


def llmrun_finish(runid: int, status: str = "ok", *,
                  in_tokens: int = 0, out_tokens: int = 0,
                  requests: int = 0) -> bool:
    """Mark run as finished. status: 'ok' | 'failed'."""
    if status not in ("ok", "failed"):
        raise ValueError(f"bad finish status {status!r}")
    with connect() as con:
        cur = con.execute(
            "UPDATE llmruns SET status = ?, end_time = ?, "
            "  in_tokens = ?, out_tokens = ?, requests = ? "
            "WHERE runid = ?",
            (status, _now_iso(), in_tokens, out_tokens, requests, runid))
        return cur.rowcount > 0


def llmruns_list(limit: int = 20) -> list[dict]:
    with connect() as con:
        rows = con.execute(
            "SELECT runid, kind, url, name, start_time, end_time, "
            "       status, in_tokens, out_tokens, requests "
            "FROM llmruns ORDER BY runid DESC LIMIT ?",
            (limit,)).fetchall()
    return [dict(r) for r in rows]


def _carry_set() -> set[str]:
    raw = get_param("check", "carry_statuses", "rejected,no-action")
    s = {x.strip() for x in raw.split(",") if x.strip()}
    return s | {STATUS_SUPPRESSED} if s else set()


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[`*_#>|]", "", text.lower())).strip()


def carry_score(a: str, b: str) -> float:
    """0..1 similarity: half token-Jaccard on code anchors, half text ratio.

    Anchors = file refs + identifiers inside `backticked` spans. Prose
    wording drifts between runs; code anchors do not.
    """
    def anchors(t):
        files = set(FILE_REF_RE.findall(t))
        ids = {m for span in _CODE_SPAN_RE.findall(t)
               for m in _IDENT_RE.findall(span)}
        return files | ids
    ta, tb = anchors(a), anchors(b)
    jac = len(ta & tb) / len(ta | tb) if (ta | tb) else 0.0
    seq = difflib.SequenceMatcher(None, _norm(a), _norm(b)).ratio()
    return 0.5 * jac + 0.5 * seq


def standing_decisions(module: str, limit: int = 20) -> list[dict]:
    """Currently-standing rejections, newest per decision-root, for the hint."""
    carry = _carry_set()
    if not carry:
        return []
    with connect() as con:
        rows = con.execute(
            "SELECT i.title, i.status, "
            "  COALESCE(i.carried_from, i.id) AS root "
            "FROM issue i JOIN report r ON r.id = i.report_id "
            "WHERE r.module = ? ORDER BY i.id DESC", (module,)).fetchall()
    seen: set[int] = set()
    out: list[dict] = []
    for r in rows:
        if r["root"] in seen:
            continue
        seen.add(r["root"])
        if r["status"] in carry:
            out.append({"title": r["title"]})
            if len(out) >= limit:
                break
    return out


def carry_decisions(module: str, report_path: Path | str) -> list[dict]:
    """Suppress fresh 'added' issues matching a standing decision.
    
    Returns list of suppressed issues with keys:
      {"key": "runid/chunk/local", "title": "...", "carried_from": "...", "score": 0.85}
    """
    carry = _carry_set()
    if not carry:
        return []
    min_score = get_param("check", "carry_similarity", 0.80)
    rel = _rel(report_path)
    now = _now_iso()
    suppressed: list[dict] = []
    
    with connect() as con:
        r = con.execute("SELECT id, run_id FROM report WHERE path = ?",
                        (rel,)).fetchone()
        if not r:
            return []
        rid, runid = r["id"], r["run_id"]

        # from . import status as db_status
        if not db_status.can_transition_con(
                con, STATUS_ADDED, db_status.ACT_CARRY, STATUS_SUPPRESSED):
            return [] 
        
        fresh = con.execute(
            "SELECT id, chunk_id, local_id, title, text FROM issue "
            "WHERE report_id = ? AND status = 'added'", (rid,)).fetchall()
        history = con.execute(
            "SELECT i.id, i.runid, i.chunk_id, i.local_id, i.text, i.status "
            "FROM issue i JOIN report r ON r.id = i.report_id "
            "WHERE r.module = ? AND i.report_id != ? "
            "ORDER BY i.id DESC", (module, rid)).fetchall()
        
        for f in fresh:
            for o in history:
                s = carry_score(f["text"], o["text"])
                if s < min_score:
                    continue
                if o["status"] in carry:
                    con.execute(
                        "UPDATE issue SET status = ?, carried_from = ?, "
                        "  carry_score = ?, dt = ?, "
                        "  reason = COALESCE(reason, ?) WHERE id = ?",
                        (STATUS_SUPPRESSED, o["id"], round(s, 3), now,
                         f"carried from run {o['runid']} (score {s:.2f})",
                         f["id"]))
                    suppressed.append({
                        "key": f"{runid}/{f['chunk_id']}/{f['local_id']}",
                        "title": f["title"],
                        "carried_from": f"{o['runid']}/{o['chunk_id']}/{o['local_id']}",
                        "score": s,
                    })
                    break
    return suppressed


def proposed_finding_keys(report_path: Path | str) -> set[tuple[int, int]]:
    """Keys of findings with status='proposed-to-fix' in this report."""
    rel = _rel(report_path)
    with connect() as con:
        rows = con.execute(
            "SELECT chunk_id, local_id FROM issue "
            "WHERE report_id = (SELECT id FROM report WHERE path = ?) "
            "AND status = ?", (rel, STATUS_PROPOSED)).fetchall()
    return {(r["chunk_id"], r["local_id"]) for r in rows}


def llmrun_set_model(runid: int, name: str) -> bool:
    with connect() as con:
        cur = con.execute("UPDATE llmruns SET name = ? WHERE runid = ?",
                          (name, runid))
    return cur.rowcount > 0


def report_base(report_path) -> dict | None:
    """base_sha + baseline_branch + run_id + module for a report."""
    with connect() as con:
        r = con.execute(
            "SELECT module, run_id, base_sha, baseline_branch "
            "FROM report WHERE path = ?", (_rel(report_path),)).fetchone()
    return dict(r) if r else None


def open_baselines() -> list[dict]:
    """Baselines still needed: some actor can act on at least one issue.
    Eligibility comes from transition_status, not a hardcoded list."""

    with connect() as con:
        rows = con.execute(
            "SELECT DISTINCT r.module, r.run_id, r.baseline_branch "
            "FROM report r JOIN issue i ON i.report_id = r.id "
            "WHERE r.baseline_branch IS NOT NULL AND i.status IN "
            "  (SELECT status FROM transition_status "
            "   WHERE actor IN ('classify','commit','propose','merge') "
            "     AND allowed = 'y')").fetchall()
    return [dict(r) for r in rows]


def all_baselines() -> list[dict]:
    """All reports that still have a pinned baseline branch."""
    with connect() as con:
        rows = con.execute(
            "SELECT DISTINCT module, run_id, baseline_branch "
            "FROM report "
            "WHERE baseline_branch IS NOT NULL AND run_id IS NOT NULL"
        ).fetchall()
    return [dict(r) for r in rows]


def update_report_base(report_path, sha: str) -> None:
    """Advance report.base_sha to `sha` (used on --refetch / --propose)."""
    rel = _rel(report_path)
    now = _now_iso()
    _, branch = current_commit()
    with connect() as con:
        con.execute(
            "INSERT OR IGNORE INTO base_commit "
            "(sha, short_sha, branch, first_dt) VALUES (?, ?, ?, ?)",
            (sha, sha[:7], branch or "HEAD", now))
        con.execute(
            "UPDATE report SET base_sha = ? WHERE path = ?",
            (sha, rel))

def config_snapshot() -> dict[str, list[dict]]:
    """DB-owned configuration for ai-config-save. descr/default_value
    come along for readability only — restore never applies them."""

    # from . import status as db_status
    with connect() as con:
        statuses = [dict(r) for r in con.execute(
            "SELECT name, descr, terminal, resolved "
            "FROM statuses ORDER BY rowid")]
        params = [dict(r) for r in con.execute(
            "SELECT module, name, value, default_value, dt "
            "FROM params ORDER BY module, name")]
    return {"statuses": statuses, "params": params,
            "transition_status": db_status.all_transitions()}


def restore_config_sql(text: str) -> None:
    """Apply a dump as ONE transaction: a half-applied config is worse
    than none. executescript() commits any pending txn first, so the
    explicit BEGIN/COMMIT is what makes it atomic; on error connect()
    rolls the whole thing back.

    The file is executed as SQL — same trust level as config/check.sql.
    That is deliberate: a developer may hand-edit it."""

    with connect() as con:
        con.executescript("BEGIN;\n" + text + "\nCOMMIT;")

def mark_pushed(issue_id: int, backend: str, *, remote_id: str = "",
                remote_url: str = "", remote_status: str = "",
                dry: bool = False) -> bool:
    with connect() as con:
        con.execute(
            "INSERT INTO issue_remote (issue_id, backend, remote_id, "
            "  remote_url, remote_status, dry, dt) VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(issue_id, backend) DO UPDATE SET "
            "  remote_id = excluded.remote_id, remote_url = excluded.remote_url, "
            "  remote_status = excluded.remote_status, dry = excluded.dry, "
            "  dt = excluded.dt",
            (issue_id, backend, remote_id, remote_url, remote_status,
             int(bool(dry)), _now_iso()))
    return True


def remote_links(module: str, backend: str) -> dict[int, dict]:
    """issue_id -> link row, for idempotency of repeated pushes."""

    with connect() as con:
        rows = con.execute(
            "SELECT rm.* FROM issue_remote rm "
            "JOIN issue i ON i.id = rm.issue_id "
            "JOIN report r ON r.id = i.report_id "
            "WHERE r.module = ? AND rm.backend = ?",
            (module, backend)).fetchall()
    return {r["issue_id"]: dict(r) for r in rows}


def projects_for_run(runid: int) -> list[str]:
    with connect() as con:
        return [r["module"] for r in con.execute(
            "SELECT DISTINCT module FROM report WHERE run_id = ?",
            (runid,)).fetchall()]


def remote_tickets_to_close(module: str, keep_runid: int) -> list[dict]:
    """Live (non-dry, not-yet-closed) remote tickets of OLDER runs of
    this module. Local status is irrelevant: a new baseline supersedes
    the whole previous period, fixed/merged included."""

    with connect() as con:
        rows = con.execute(
            "SELECT rm.issue_id, rm.backend, rm.remote_id, rm.remote_url, "
            "       i.runid, i.chunk_id, i.local_id, i.status "
            "FROM issue_remote rm "
            "JOIN issue i ON i.id = rm.issue_id "
            "JOIN report r ON r.id = i.report_id "
            "WHERE r.module = ? AND r.run_id != ? "
            "  AND rm.closed = 0 AND rm.dry = 0 AND rm.remote_id != ''",
            (module, keep_runid)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["key"] = f"{r['runid']}/{r['chunk_id']}/{r['local_id']}"
        out.append(d)
    return out


def mark_remote_closed(issue_id: int, backend: str, remote_status: str) -> None:
    with connect() as con:
        con.execute(
            "UPDATE issue_remote SET closed = 1, remote_status = ?, dt = ? "
            "WHERE issue_id = ? AND backend = ?",
            (remote_status, _now_iso(), issue_id, backend))


def tracker_params(tracker: str) -> dict[str, str]:
    """All params for a tracker as {param: value}."""
    with connect() as con:
        rows = con.execute(
            "SELECT param, value FROM tracker_params WHERE tracker = ?",
            (tracker,)).fetchall()
    return {r["param"]: r["value"] for r in rows}


def tracker_labels(tracker: str) -> list[dict]:
    """Labels for a tracker: [{name, color, descr}]."""
    with connect() as con:
        return [dict(r) for r in con.execute(
            "SELECT label_name AS name, color, descr FROM tracker_labels "
            "WHERE tracker = ?", (tracker,)).fetchall()]


def tracker_milestones(tracker: str) -> list[str]:
    """Milestone names for a tracker."""
    with connect() as con:
        return [r["milestone_name"] for r in con.execute(
            "SELECT milestone_name FROM tracker_milestones WHERE tracker = ?",
            (tracker,)).fetchall()]


def known_projects() -> list[str]:
    with connect() as con:
        return [r["module"] for r in con.execute(
            "SELECT DISTINCT module FROM report ORDER BY module")]


def issue_id_by_key(report_path, finding) -> int | None:
    try:
        _fid, chunk, local = _key_for(finding)
    except (ValueError, TypeError):
        return None
    with connect() as con:
        r = con.execute(
            "SELECT id FROM issue WHERE report_id = "
            "(SELECT id FROM report WHERE path = ?) "
            "AND chunk_id = ? AND local_id = ?",
            (_rel(report_path), chunk, local)).fetchone()
    return r["id"] if r else None


def remote_link(issue_id: int) -> dict | None:
    """The live link if any, else the dry one (same priority as ai-status)."""
    with connect() as con:
        r = con.execute(
            "SELECT * FROM issue_remote WHERE issue_id = ? "
            "ORDER BY dry ASC, rowid DESC LIMIT 1", (issue_id,)).fetchone()
    return dict(r) if r else None


def mark_remote_status(issue_id: int, backend: str, remote_status: str) -> None:
    with connect() as con:
        con.execute(
            "UPDATE issue_remote SET remote_status = ?, dt = ? "
            "WHERE issue_id = ? AND backend = ?",
            (remote_status, _now_iso(), issue_id, backend))


def keys_by_remote(ref: str, project: str | None = None
                   ) -> list[tuple[int, int, int]]:
    """Resolve a tracker ticket ref ('30', 'gitea:30', 'PROJ-42') to
    issue keys. Only LIVE links count: dry=0 and remote_id != ''."""

    backend, _, rid = ref.partition(":")
    if not rid:
        backend, rid = "", backend
    q = ("SELECT i.runid, i.chunk_id, i.local_id "
         "FROM issue_remote rm JOIN issue i ON i.id = rm.issue_id "
         "JOIN report r ON r.id = i.report_id "
         "WHERE rm.remote_id = ? AND rm.dry = 0 AND rm.remote_id != '' ")
    params: list = [rid]
    if backend:
        q += "AND rm.backend = ? "
        params.append(backend)
    if project:
        q += "AND r.module = ? "
        params.append(project)
    with connect() as con:
        rows = con.execute(q, params).fetchall()
    return [(r["runid"], r["chunk_id"], r["local_id"]) for r in rows]


def fixlist_matcher(raw: str, module: str | None = None):
    """parse_fixlist with tracker-ticket resolution wired in."""
    from common import parse_fixlist
    return parse_fixlist(
        raw, ticket_resolver=lambda ref: keys_by_remote(ref, module))


def llmrun_set_baseline(runid: int, baseline_runid: int | None) -> None:
    with connect() as con:
        con.execute("UPDATE llmruns SET baseline_runid = ? WHERE runid = ?",
                    (baseline_runid, runid))


def project_tokens_by_baseline(module: str, limit: int) -> list[dict]:
    """Newest-first per-baseline stats: the check run behind the
    report set + every fix run chained to it via baseline_runid.
    Fix runs with NULL baseline_runid (pre-migration) belong to no
    bucket and show only in ai-runs — expected, not a loss."""

    out: list[dict] = []
    with connect() as con:
        cols = {r["name"] for r in con.execute("PRAGMA table_info(llmruns)")}
        if not {"baseline_runid", "origin_chars"} <= cols:
            return out
        rids = [r["run_id"] for r in con.execute(
            "SELECT DISTINCT run_id FROM report WHERE module = ? "
            "AND run_id IS NOT NULL ORDER BY run_id DESC LIMIT ?",
            (module, limit))]
        for rid in rids:
            out.append({
                "runid": rid,
                "check": _tokens_bucket(
                    con, "kind = 'check' AND runid = ?", (rid,)),
                "fix": _tokens_bucket(
                    con, "kind = 'fix' AND baseline_runid = ? "
                         "AND (actor IS NULL OR actor <> 'propose')", (rid,)),
                "proposal": _tokens_bucket(
                    con, "kind = 'fix' AND baseline_runid = ? "
                         "AND actor = 'propose'", (rid,)),
            })
        
    return out


def project_tokens(project: str) -> dict | None:
    """Latest-baseline stats ONLY: the check run behind the newest
    report set + every fix run chained to THAT baseline via
    baseline_runid. Older baselines are ai-stat-<proj>'s business,
    not the footer's."""
    rows = project_tokens_by_baseline(project, 1)
    return rows[0] if rows else None


def llmrun_add_volume(runid: int, origin_chars: int, origin_lines: int,
                      processed_chars: int, processed_lines: int) -> None:
    """Write-through per LLM call: additive, so a crashed run keeps
    whatever it already sent. origin = real project sources (dedup
    per run); processed = everything fed to the model."""

    with connect() as con:
        con.execute(
            "UPDATE llmruns SET "
            " origin_chars    = origin_chars    + ?, "
            " origin_lines    = origin_lines    + ?, "
            " processed_chars = processed_chars + ?, "
            " processed_lines = processed_lines + ? "
            "WHERE runid = ?",
            (origin_chars, origin_lines,
             processed_chars, processed_lines, runid))


def mark_remote_reopened(issue_id: int, backend: str) -> None:
    with connect() as con:
        con.execute("UPDATE issue_remote SET closed = 0 "
                    "WHERE issue_id = ? AND backend = ?",
                    (issue_id, backend))


# id -> (category, name, descr, positive).
# structure code-owned (must match tests/projects, tests/fixtures and a
# reply chain); descr code-owned; assertions live in testexpected (DB-owned).
def _seed_testcases(con: sqlite3.Connection) -> None:
    now = _now_iso()
    for cid, (cat, name, descr, positive) in TESTCASES_META.items():
        con.execute(
            "INSERT INTO testcases (id, category, name, descr, positive, dt) "
            "VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET "
            "  category = excluded.category, name = excluded.name, "
            "  positive = excluded.positive, descr = excluded.descr",
            (cid, cat, name, descr, positive, now))

def _seed_engines(con) -> None:
    import engines
    for name in engines.available():
        meta = getattr(engines.load(name), "META", {})
        con.execute(
            "INSERT INTO engines (type, descr, enabled, dt) VALUES (?,?,1,?) "
            "ON CONFLICT(type) DO UPDATE SET descr = excluded.descr",
            (name, meta.get("descr", ""), _now_iso()))


# replyid -> (category, seq, target, descr). structure code-owned.
def _seed_testreplies(con: sqlite3.Connection) -> None:
    for rid, (cat, seq, target, descr) in TESTREPLIES_META.items():
        con.execute(
            "INSERT INTO testreplies (replyid, category, seq, target, descr) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(replyid) DO UPDATE SET "
            "  category = excluded.category, seq = excluded.seq, "
            "  target = excluded.target, descr = excluded.descr",
            (rid, cat, seq, target, descr))


def _seed_testexpected(con: sqlite3.Connection) -> None:
    case_cat = {r["id"]: r["category"] for r in
                con.execute("SELECT id, category FROM testcases")}
    reply_cat = {r["replyid"]: r["category"] for r in
                 con.execute("SELECT replyid, category FROM testreplies")}
    for cid, rid, seq, expr, descr in TEST_EXPECTED:
        if case_cat.get(cid) != reply_cat.get(rid):
            raise ValueError(
                f"testexpected({cid},{rid},{seq}): reply category "
                f"{reply_cat.get(rid)!r} != case category {case_cat.get(cid)!r}")
        con.execute(
            "INSERT INTO testexpected (id, replyid, seq, expected_result, descr) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(id, replyid, seq) DO UPDATE SET descr = excluded.descr",
            (cid, rid, seq, expr, descr))


def ensure_test_db() -> Path:
    """Same check.sql + _seed_all as prod, then the test catalog.
    test.* AND track.* carried from MAIN: link/token/owner are shared
    infra; only the destination repo differs."""
    path = _test_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    carried = [(r["module"], r["name"], r["value"])
               for r in all_params() if r["module"] in ("test", "track")]
    sandbox = str(get_param("test", "track_repo", "test-sandbox"))
    real = str(get_param("track", "gitea_repo", ""))
    backend = str(get_param("track", "backend", "gitea"))
    if not sandbox or sandbox == real:
        raise RuntimeError(
            f"test.track_repo={sandbox!r} must differ from "
            f"track.gitea_repo={real!r}: test tickets must not reach "
            f"the real repo")
    global DB_PATH
    old = DB_PATH
    DB_PATH = path
    try:
        with connect() as con:
            _seed_testcases(con)
            _seed_testreplies(con)
            _seed_testexpected(con)
            for mod, name, value in carried:
                con.execute(
                    "INSERT INTO params(module,name,value,default_value,dt) "
                    "VALUES (?,?,?,?,?) ON CONFLICT(module,name) "
                    "DO UPDATE SET value=excluded.value",
                    (mod, name, value, value, _now_iso()))
            con.execute("UPDATE params SET value=?, dt=? "
                        "WHERE module='track' AND name='gitea_repo'",
                        (sandbox, _now_iso()))
            con.execute("UPDATE trackers SET enabled = (tracker = ?)",
                        (backend,))
    finally:
        DB_PATH = old
    return path


@contextmanager
def use_test_db():
    """Point ALL db consumers (tracker backends included) at the test
    DB for the duration of the block. Runner-side bootstrap needs it:
    it reads MAIN for test.* but must act on TEST params."""
    global DB_PATH
    old = DB_PATH
    DB_PATH = _test_db_path()
    try:
        with use_db(DB_PATH): yield
    finally:
        DB_PATH = old


@contextmanager
def connect_test():
    con = sqlite3.connect(_test_db_path())
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    try:
        yield con
        con.commit()
    finally:
        con.close()


def test_set_param(mod: str, name: str, value: str) -> None:
    with connect_test() as con:
        con.execute("UPDATE params SET value = ?, dt = ? "
                    "WHERE module = ? AND name = ?",
                    (value, _now_iso(), mod, name))


def test_cases() -> list[dict]:
    with connect_test() as con:
        return [dict(r) for r in con.execute(
            "SELECT * FROM testcases ORDER BY id")]


def test_path(name: str) -> Path:
    """Absolute sandbox path for a test.* path param; relative values
    resolve against the tool root (same anchor as _test_db_path)."""
    p = Path(str(test_param(name)))
    return p if p.is_absolute() else ProjectPaths.global_home_path.parent / p


def test_fixture(kind: str) -> str:
    """Fixture filename by role: 'report' | 'classifier'."""
    return str(test_param(f"{kind}_fixture"))


def test_fixture_files() -> list[str]:
    """All fixture filenames — for the 'not in the project tree' guard."""
    return [test_fixture("report"), test_fixture("classifier")]


def test_replies(category: str) -> list[dict]:
    with connect_test() as con:
        return [dict(r) for r in con.execute(
            "SELECT * FROM testreplies WHERE category = ? ORDER BY seq",
            (category,))]


def test_expectations(case_id: int, replyid: int) -> list[dict]:
    with connect_test() as con:
        return [dict(r) for r in con.execute(
            "SELECT seq, expected_result, descr FROM testexpected "
            "WHERE id = ? AND replyid = ? ORDER BY seq", (case_id, replyid))]


def schema_drift() -> list[str]:
    """Column-set diff between MAIN db and a fresh check.sql db.
    Fresh-DB consumers (selftest) must not discover drift mid-case."""
    fresh = sqlite3.connect(":memory:")
    try:
        fresh.executescript(_schema_sql())
        out: list[str] = []
        with connect() as con:
            tables = [r["name"] for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%'")]
            for t in tables:
                a = {r[1] for r in con.execute(f"PRAGMA table_info({t})")}
                b = {r[1] for r in fresh.execute(f"PRAGMA table_info({t})")}
                for c in sorted(a - b):
                    out.append(f"{t}.{c}: in MAIN, missing in check.sql")
                for c in sorted(b - a):
                    out.append(f"{t}.{c}: in check.sql, missing in MAIN")
        return out
    finally:
        fresh.close()

def test_issue_status(module: str, chunk_id: int, local_id: int) -> str:
    """Latest status of a sandbox issue; '(none)' if absent."""
    with connect_test() as con:
        row = con.execute(
            "SELECT i.status FROM issue i JOIN report r "
            "ON r.id = i.report_id WHERE r.module = ? "
            "AND i.chunk_id = ? AND i.local_id = ? "
            "ORDER BY r.id DESC LIMIT 1",
            (module, chunk_id, local_id)).fetchone()
    return row["status"] if row else "(none)"


def test_remote_count(module: str) -> int:
    """Live (non-dry) remote tickets of a sandbox project."""
    with connect_test() as con:
        return con.execute(
            "SELECT COUNT(*) FROM issue_remote rm "
            "JOIN issue i ON i.id = rm.issue_id "
            "JOIN report r ON r.id = i.report_id "
            "WHERE r.module = ? AND rm.dry = 0 "
            "AND rm.remote_id != ''", (module,)).fetchone()[0]


def test_remote_status(module: str, chunk_id: int, local_id: int) -> str:
    with connect_test() as con:
        row = con.execute(
            "SELECT rm.remote_status FROM issue_remote rm "
            "JOIN issue i ON i.id = rm.issue_id "
            "JOIN report r ON r.id = i.report_id "
            "WHERE r.module = ? AND i.chunk_id = ? AND i.local_id = ? "
            "AND rm.dry = 0 ORDER BY rm.rowid DESC LIMIT 1",
            (module, chunk_id, local_id)).fetchone()
    return row["remote_status"] if row else "(none)"


def test_project_statuses(module: str) -> set[str]:
    with connect_test() as con:
        return {r["status"] for r in con.execute(
            "SELECT i.status FROM issue i JOIN report r "
            "ON r.id = i.report_id WHERE r.module = ?", (module,))}


def test_clear_project(module: str) -> None:
    """Drop report rows (issues/links cascade) of a sandbox module."""
    with connect_test() as con:
        con.execute("DELETE FROM report WHERE module = ?", (module,))


def test_issue_lines(module: str) -> list[str]:
    """Compact per-issue state for failure diagnostics."""
    with connect_test() as con:
        rows = con.execute(
            "SELECT i.chunk_id, i.local_id, i.status, i.reason "
            "FROM issue i JOIN report r ON r.id = i.report_id "
            "WHERE r.module = ? ORDER BY i.chunk_id, i.local_id",
            (module,)).fetchall()
    return [f"issue {r['chunk_id']}/{r['local_id']} {r['status']}: "
            f"{(r['reason'] or '')[:200]}" for r in rows]


def test_sync_tracker_enabled() -> None:
    """Single-enabled invariant after the backend override."""
    with connect_test() as con:
        backend = con.execute(
            "SELECT value FROM params WHERE module='track' "
            "AND name='backend'").fetchone()[0]
        con.execute("UPDATE trackers SET enabled = (tracker = ?)",
                    (backend,))


def _seed_projmodules_default(con: sqlite3.Connection) -> None:
    """Seed the default '.' module for every attached project."""
    projects = [r["name"] for r in con.execute("SELECT name FROM projpaths")]
    for projname in projects:
        con.execute(
            "INSERT OR IGNORE INTO projmodules "
            "(projname, name, relativepath, descr, del, excl, dt) "
            "VALUES (?, ?, ?, 'all proj defaulted', 0, 0, ?)",
            (projname, ProjectPaths.MODULE_ROOT, ProjectPaths.MODULE_ROOT, _now_iso()))
        _seed_projcategories_con(con, projname, ProjectPaths.MODULE_ROOT)


def _seed_projfiletypes(con: sqlite3.Connection) -> None:
    now = _now_iso()
    tokens: dict[str, list[str]] = {}
    for ext, t in FILE_TYPE_MAP.items():
        tokens.setdefault(t, []).append(ext)
    for name, t in FILE_TYPE_NAMES.items():
        tokens.setdefault(t, []).append(name)
    for t, descr in PROJ_FILE_TYPES.items():
        con.execute(
            "INSERT INTO projfiletypes (type, extension, descr, dt) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(type) DO UPDATE SET descr = excluded.descr",
            (t, ",".join(sorted(tokens.get(t, []))), descr, now))


def _file_type_tokens() -> dict[str, str]:
    out: dict[str, str] = {}
    for r in get_file_types():
        for tok in (r["extension"] or "").split(","):
            tok = tok.strip()
            if tok:
                out[tok] = r["type"]
    return out


def file_type_by_ext() -> dict[str, str]:
    return {k: v for k, v in _file_type_tokens().items() if k.startswith(".")}


def file_type_by_name() -> dict[str, str]:
    return {k: v for k, v in _file_type_tokens().items()
            if not k.startswith(".")}


def _seed_projdefexclude(con: sqlite3.Connection) -> None:
    """Defaults go into an EMPTY table only: seed_defaults() runs on
    every invocation, insert-if-missing would resurrect a row the
    user deleted one second later. descr of known names refreshed."""
    now = _now_iso()
    if con.execute("SELECT COUNT(*) FROM projdefexclude").fetchone()[0] == 0:
        for name, isfile, descr in PROJ_DEF_EXCLUDE:
            con.execute(
                "INSERT INTO projdefexclude (name, isfile, descr, dt) "
                "VALUES (?, ?, ?, ?)", (name, isfile, descr, now))
    for name, _isfile, descr in PROJ_DEF_EXCLUDE:
        con.execute("UPDATE projdefexclude SET descr = ? WHERE name = ?",
                    (descr, name))

def proj_excludes() -> tuple[set[str], set[str]]:
    """(dir_components, file_names) excluded from scanning, per current DB."""
    with connect() as con:
        rows = con.execute(
            "SELECT name, isfile FROM projdefexclude").fetchall()
    return ({r["name"] for r in rows if not r["isfile"]},
            {r["name"] for r in rows if r["isfile"]})


def set_project_paths(paths: list[str], name: str = "") -> None:
    """Replace the scan roots of the CURRENT db DIFFERENTIALLY.
    A blind DELETE FROM projpaths cascades into projmodules and is
    blocked by projfiles.module / ast_projparams (no ON DELETE there);
    and even a successful cascade would reset DB-owned module policy
    (excl/descr) and manual pins on every refresh. Unchanged roots
    must be a no-op."""

    now = _now_iso()
    want: dict[str, str] = {}
    for p in paths:
        root = Path(p).resolve()
        want[str(root)] = name or root.name
    with connect() as con:
        have = {r["path"]: r["name"] for r in con.execute(
            "SELECT path, name FROM projpaths")}
        for path in sorted(set(have) - set(want)):
            con.execute("DELETE FROM projpaths WHERE path = ?", (path,))
        for path, pname in sorted(want.items()):
            if path not in have:
                con.execute("INSERT INTO projpaths (path, name, dt) "
                            "VALUES (?, ?, ?)", (path, pname, now))
                continue
            if have[path] != pname:
                # projmodules.projname ссылается на name без ON UPDATE
                # CASCADE: переименование проекта внутри его же БД —
                # отдельная операция, не refresh.
                sys.exit(f"ERROR: projpaths name mismatch for {path}: "
                         f"db has {have[path]!r}, given {pname!r}; "
                         f"renaming a project is not a refresh")


def proj_modules(projname: str | None = None,
                 include_deleted: bool = False) -> list[dict]:
    """All modules for a project (or current project if projname is None)."""
    if projname is None:
        projname = get_current_project()
    if not projname:
        return []
    q = "SELECT name, relativepath, descr, del, excl FROM projmodules WHERE projname = ?"
    params: list = [projname]
    if not include_deleted:
        q += " AND del = 0"
    with connect() as con:
        return [dict(r) for r in con.execute(q + " ORDER BY name", params)]


def ast_module_params(projname: str, module: str = ".") -> dict[str, str]:
    """All AST params for a module as {name: value}."""
    with connect() as con:
        return {r["name"]: r["value"] for r in con.execute(
            "SELECT name, value FROM ast_projparams "
            "WHERE projname = ? AND module = ?",
            (projname, module))}

def ast_module_param(projname: str, module: str, name: str,
                      default: str = "") -> str:
    """One AST param with fallback."""
    return ast_module_params(projname, module).get(name, default)


def proj_module_by_path(relpath: str) -> dict | None:
    relpath = relpath.strip("/") or "."
    for m in proj_modules():
        if m["relativepath"] == relpath:
            return m
    return None


def _module_matcher():
    """Longest relativepath prefix wins; '.' owns the leftovers."""
    mods = sorted(proj_modules(), key=lambda m: len(m["relativepath"]),
                  reverse=True)

    def match(name: str):
        for m in mods:
            rel = m["relativepath"]
            if rel == "." or name == rel or name.startswith(rel + "/"):
                return m
        return None
    return match


def projmodules_sync(scanned: dict[str, str],
                     projname: str | None = None) -> dict[str, int]:
    """name -> relativepath from the scan. excl/descr DB-owned, never
    reset. '.' lives only while no real submodule exists.
    projname is the PROJECT (FK -> projpaths.name), never the module
    name; defaults to the current attachment."""

    projname = projname or get_current_project()
    if not projname:
        sys.exit("[ai-proj] no current project for projmodules_sync")
    now = _now_iso()
    c = {"added": 0, "restored": 0, "deleted": 0}
    real = {n: p for n, p in scanned.items()
            if n != ProjectPaths.MODULE_ROOT}
    want = real if real else dict(scanned)
    with connect() as con:
        cur = {r["name"]: r["del"] for r in con.execute(
            "SELECT name, del FROM projmodules WHERE projname = ?",
            (projname,))}
        for name, rel in want.items():
            old = cur.get(name)
            if old is None:
                descr = ("all proj defaulted"
                         if name == ProjectPaths.MODULE_ROOT else "")
                con.execute(
                    "INSERT INTO projmodules "
                    "(projname, name, relativepath, descr, del, excl, dt) "
                    "VALUES (?, ?, ?, ?, 0, 0, ?)",
                    (projname, name, rel, descr, now))
                _seed_projcategories_con(con, projname, name)
                c["added"] += 1
                print(f"[ai-proj] module {name} ({rel}) added")
            elif old == 1:
                con.execute(
                    "UPDATE projmodules SET del=0, relativepath=?, dt=? "
                    "WHERE projname=? AND name=?",
                    (rel, now, projname, name))
                c["restored"] += 1
        for name, del_flag in cur.items():
            if name == ProjectPaths.MODULE_ROOT:
                continue                  # structural, always alive
            if name == AST_SYSTEM_SCOPE:
                continue                  # служебный модуль системных include
            if name not in want and del_flag == 0:
                con.execute("UPDATE projmodules SET del=1, dt=? "
                            "WHERE projname=? AND name=?",
                            (now, projname, name))
                c["deleted"] += 1
    return c


def projfiles_sync(scanned: dict[str, str]) -> dict[str, int]:
    """scanned: rel_name -> type. module is DATA: a named module is a
    user pin and survives refresh; '.' means unassigned and
    is re-derived by longest relativepath prefix on every scan."""
    now = _now_iso()
    c = {"added": 0, "restored": 0, "retyped": 0, "moved": 0, "deleted": 0}
    mods = sorted(proj_modules(), key=lambda m: len(m["relativepath"]),
                  reverse=True)
    alive = {m["name"]: m for m in mods}

    def auto(name: str) -> str:
        for m in mods:
            rel = m["relativepath"]
            if rel != ProjectPaths.MODULE_ROOT and (
                    name == rel or name.startswith(rel + "/")):
                return m["name"]
        return ProjectPaths.MODULE_ROOT

    with connect() as con:
        cur = {r["name"]: (r["del"], r["type"], r["module"])
               for r in con.execute(
                   "SELECT name, del, type, module FROM projfiles")}
        for name, t in scanned.items():
            old = cur.get(name)
            if old is None:
                mod = auto(name)
                con.execute(
                    "INSERT INTO projfiles (name,type,module,descr,del,excl,dt) "
                    "VALUES (?,?,?,'',0,0,?)", (name, t, mod, now))
                c["added"] += 1
                as_excl = " as excluded" if alive[mod]["excl"] else ""
                print(f"[ai-proj] File {name} added to {mod}{as_excl}")
                continue
            del_flag, old_t, old_mod = old
            # named module = pin; default/ dead module = re-auto
            mod = old_mod if (old_mod != ProjectPaths.MODULE_ROOT
                              and old_mod in alive) else auto(name)
            if del_flag == 1:
                con.execute("UPDATE projfiles SET type=?, module=?, del=0, "
                            "dt=? WHERE name=?", (t, mod, now, name))
                c["restored"] += 1
            elif old_t != t or old_mod != mod:
                con.execute("UPDATE projfiles SET type=?, module=?, dt=? "
                            "WHERE name=?", (t, mod, now, name))
                c["retyped" if old_t != t else "moved"] += 1
                if old_mod != mod:
                    print(f"[ai-proj] File {name} moved {old_mod} -> {mod}")
        for name, (del_flag, _t, _m) in cur.items():
            if name not in scanned and del_flag == 0:
                con.execute("UPDATE projfiles SET del=1, dt=? WHERE name=?",
                            (now, name))
                c["deleted"] += 1
    return c


def projfiles_assign(assign: dict[str, str]) -> dict[str, int]:
    """Pin files to named modules (strategy output). '.' = back to auto.
    Names absent from the inventory are skipped, not created: the
    inventory is owned by refresh, splitting only re-labels it."""
    now = _now_iso()
    c = {"moved": 0, "kept": 0}
    with connect() as con:
        for name, mod in assign.items():
            row = con.execute(
                "SELECT module FROM projfiles WHERE name = ?",
                (name,)).fetchone()
            if row is None:
                continue
            if row["module"] == mod:
                c["kept"] += 1
                continue
            con.execute(
                "UPDATE projfiles SET module = ?, dt = ? WHERE name = ?",
                (mod, now, name))
            c["moved"] += 1
            print(f"[ai-proj] File {name} moved {row['module']} -> {mod}")
    return c


def projfile_set_module(name: str, module: str) -> bool:
    """Manual pin: move a file to a named module (or back to auto)."""
    if module != "." and module not in {
            m["name"] for m in proj_modules()}:
        return False
    with connect() as con:
        cur = con.execute(
            "UPDATE projfiles SET module=?, dt=? WHERE name=?",
            (module, _now_iso(), name))
    return cur.rowcount > 0


@contextmanager
def use_db(path: Path):
    """Point every db consumer at an explicit db for the block."""
    global DB_PATH
    old = DB_PATH
    DB_PATH = Path(path)
    try:
        yield
    finally:
        DB_PATH = old


def point_at_lock() -> Path:
    """Re-resolve DB_PATH from TESTING/lock. CLI tools call it after
    changing lock files; import does it once."""
    
    global DB_PATH
    DB_PATH = _test_db_path() if _TESTING else _current_project_db()
    return DB_PATH


def get_data_transfer() -> list[dict]:
    """All transfer rules; editable in the DB to change carry behavior."""
    with connect() as con:
        return [dict(r) for r in con.execute(
            "SELECT tname, colname, value, descr, direction "
            "FROM data_transfer ORDER BY tname")]


def projpath_name_for(path: Path) -> str:
    p = Path(path).resolve()
    with connect() as con:
        for r in con.execute("SELECT name, path FROM projpaths"):
            if Path(r["path"]).resolve() == p:
                return r["name"]
    return ProjectPaths.MODULE_ROOT


def ast_params(projname: str, module: str = ".") -> dict[str, str]:
    """All AST params for (projname, module) as {name: value}."""
    with connect() as con:
        return {r["name"]: r["value"] for r in con.execute(
            "SELECT name, value FROM ast_projparams "
            "WHERE projname = ? AND module = ?",
            (projname, module))}


def ast_param(projname: str, name: str, default: str = "",
              module: str = ".") -> str:
    """One AST param with fallback."""
    return ast_params(projname, module).get(name, default)


def ast_store_params(projname: str, module: str,
                     values: dict[str, tuple[str, int]],
                     descrs: dict[str, str] | None = None) -> None:
    """Upsert AST params for (projname, module).
    values: {name: (value, is_parsed)}. is_parsed: 0 = user-typed,
    1 = auto-parsed from build output."""

    now = _now_iso()
    descrs = descrs or {}
    with connect() as con:
        if module == AST_SYSTEM_SCOPE:
            con.execute(
                "INSERT OR IGNORE INTO projmodules "
                "(projname, name, relativepath, descr, del, excl, dt) "
                "VALUES (?, ?, '', 'system include scope', 0, 1, ?)",
                (projname, AST_SYSTEM_SCOPE, now))
        for name, (val, parsed) in values.items():
            row = con.execute(
                "SELECT value FROM ast_projparams "
                "WHERE projname = ? AND module = ? AND name = ?",
                (projname, module, name)).fetchone()
            if row is None:
                con.execute(
                    "INSERT INTO ast_projparams "
                    "(projname, module, name, value, is_parsed, descr, dt) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (projname, module, name, val, parsed,
                     descrs.get(name, ""), now))
            else:
                con.execute(
                    "UPDATE ast_projparams SET value = ?, is_parsed = ?, "
                    "descr = ?, dt = ? "
                    "WHERE projname = ? AND module = ? AND name = ?",
                    (val, parsed, descrs.get(name, ""), now,
                     projname, module, name))

def module_files(module: str, ftype: str = "") -> list[str]:
    """Inventory names of one module, optionally filtered by type."""
    q = "SELECT name FROM projfiles WHERE module = ? AND del = 0 AND excl = 0"
    args: list = [module]
    if ftype:
        q += " AND type = ?"
        args.append(ftype)
    with connect() as con:
        return [r["name"] for r in con.execute(q + " ORDER BY name", args)]


def project_engine(project: str) -> str:
    """Engine of the project's latest review ('' for legacy/unknown).
    engine lives on issue (FK -> engines.type), project on report:
    the JOIN is mandatory. Newest non-empty wins — a run that ingested
    0 findings leaves no issue rows, so we fall back to the prior one."""

    with connect() as con:
        r = con.execute(
            "SELECT i.engine FROM issue i "
            "JOIN report r ON r.id = i.report_id "
            "WHERE r.module = ? AND i.engine IS NOT NULL AND i.engine != '' "
            "ORDER BY i.runid DESC, i.id DESC LIMIT 1", (project,)).fetchone()
        return (r["engine"] or "") if r else ""
    

def ast_strategy_values(strategy: str) -> dict[str, str]:
    """ALL parameters of one strategy. {} = unknown or unseeded."""
    with connect() as con:
        return {r["paramname"]: r["value"] for r in con.execute(
            "SELECT paramname, value FROM ast_strategy_values "
            "WHERE strategyname = ?", (strategy,))}


def _seed_strategy_defaults(con: sqlite3.Connection) -> None:
    """Idempotent seed of the 'standard' strategy bundle.
    Runs in the caller's connection/transaction like every _seed_* helper.
    Parents before children: ast_strategy_values has FKs to both
    ast_strategies and ast_strategy_params."""
    con.execute(
        "INSERT OR IGNORE INTO ast_strategies (name, descr) "
        "VALUES ('standard', 'one object per request, no packing')")
    for name, descr in (
        ("review_kinds",    "object kinds that get their own LLM request"),
        ("macro_min_lines", "min extent lines for a macro (functions always sent)"),
        ("packtype",        "unit | chunk"),
        ("unitmaxsize",     "hard cap on context+payload of ONE unit"),
        ("loadexternal",    "1 = put libc/brew declarations into slice context"),
    ):
        con.execute("INSERT OR IGNORE INTO ast_strategy_params (name, descr) "
                    "VALUES (?, ?)", (name, descr))
    for param, val in (("review_kinds", "fn,macro,struct,union"),
                       ("macro_min_lines", "3"),
                       ("packtype", "unit"),
                       ("unitmaxsize", "25000"),
                       ("loadexternal", "1")):
        con.execute("INSERT OR IGNORE INTO ast_strategy_values "
                    "(strategyname, paramname, value) VALUES ('standard', ?, ?)",
                    (param, val))


def _seed_check_categories(con: sqlite3.Connection) -> None:
    """Базовые категории анализа для chunk/ast движков."""
    now = _now_iso()
    categories = [
        # chunk engine
        ('logic-bugs',      'chunk', 'ru', 1, 'Ошибки логики и потенциальные баги'),
        ('ub-memory',       'chunk', 'ru', 1, 'UB, утечки памяти, double-free, неинициализированные данные'),
        ('error-handling',  'chunk', 'ru', 1, 'Обработка ошибок и граничные случаи'),
        ('thread-safety',   'chunk', 'ru', 1, 'Нарушения thread-safety, если применимо'),
        ('api-design',      'chunk', 'ru', 1, 'Недоработки API, неудобные интерфейсы'),
        ('portability',     'chunk', 'ru', 1, 'Переносимость (Linux/macOS x86/macOS Arm)'),
        ('style',           'chunk', 'ru', 1, 'Несоответствия стилю (если видно)'),
        ('docs-tests',      'chunk', 'ru', 1, 'Пробелы в тестах/документации'),
        # ast_libclang engine
        ('logic-bugs',      'ast',   'ru', 1, 'Ошибки логики и потенциальные баги'),
        ('ub-memory',       'ast',   'ru', 1, 'UB, утечки памяти, double-free'),
        ('error-handling',  'ast',   'ru', 1, 'Обработка ошибок и граничные случаи'),
        ('thread-safety',   'chunk', 'ru', 1, 'Нарушения thread-safety, если применимо'),
        ('api-design',      'chunk', 'ru', 1, 'Недоработки API, неудобные интерфейсы'),
        ('portability',     'chunk', 'ru', 1, 'Переносимость (Linux/macOS x86/macOS Arm)'),
        ('style',           'chunk', 'ru', 1, 'Несоответствия стилю (если видно)'),
        ('docs-tests',      'chunk', 'ru', 1, 'Пробелы в тестах/документации'),
    ]
    for name, eng, lang, en, descr in categories:
        con.execute(
            "INSERT OR IGNORE INTO check_categories "
            "(name, enginetype, lang, enabled, descr, dt) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (name, eng, lang, en, descr, now))

def _seed_engine_caches(con: sqlite3.Connection) -> None:
    """Паттерны кэш-файлов для каждого движка."""
    caches = [
        ('chunk', 'ru', '_types.h', 'type definitions and constructor macros'),
        ('chunk', 'ru', '_machine.json', 'tool-generated state machine cache'),
        ('ast', 'ru', '_types.h', 'type definitions (NOT generated by AST engine)'),
        ('ast', 'ru', '_machine.json', 'state machine cache (NOT generated by AST engine)'),
    ]
    for eng, lang, pattern, descr in caches:
        con.execute(
            "INSERT OR IGNORE INTO check_engine_caches "
            "(enginetype, lang, pattern, descr) VALUES (?, ?, ?, ?)",
            (eng, lang, pattern, descr))


def get_check_categories(engine: str, lang: str, 
                         projname: str, module: str) -> list[dict]:
    """Возвращает список активных категорий для движка/языка с учётом
    переопределений на уровне проекта/модуля."""
    with connect() as con:
        rows = con.execute("""
            SELECT c.id, c.name, c.descr,
                   COALESCE(pc.enabled, c.enabled) AS enabled
            FROM check_categories c
            LEFT JOIN check_projcategories pc 
              ON pc.categoryid = c.id 
              AND pc.projname = ? AND pc.module = ?
            WHERE c.enginetype = ? AND c.lang = ?
            ORDER BY c.id
        """, (projname, module, engine, lang)).fetchall()
        return [dict(r) for r in rows if r['enabled']]

def get_engine_cache_hint(engine: str, lang: str) -> str:
    """Формирует текст-подсказку о кэш-файлах движка для промпта."""
    with connect() as con:
        rows = con.execute("""
            SELECT pattern, descr FROM check_engine_caches
            WHERE enginetype = ? AND lang = ?
        """, (engine, lang)).fetchall()
        if not rows:
            return ""
        lines = ["\nThe following files are tool-generated caches and should NOT be reviewed:"]
        for r in rows:
            lines.append(f"- `{r['pattern']}` — {r['descr']}")
        return "\n".join(lines)


def _seed_projcategories_con(con, projname: str, module: str) -> int:
    """Слепок check_categories в проектные переопределения.
    INSERT OR IGNORE: уже существующие строки — выбор проекта."""

    now = _now_iso()
    try:
        cats = con.execute(
            "SELECT id, descr, enabled FROM check_categories").fetchall()
    except sqlite3.OperationalError:
        return 0  # таблица ещё не добавлена в схему
    
    added = 0
    for c in cats:
        cur = con.execute(
            "INSERT OR IGNORE INTO check_projcategories "
            "(projname, module, categoryid, enabled, descr, dt) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (projname, module, c["id"], c["enabled"], c["descr"], now))
        added += cur.rowcount
    return added

def seed_projcategories(projname: str, module: str) -> int:
    with connect() as con:
        return _seed_projcategories_con(con, projname, module)


def latest_run_info(module: str) -> tuple[int | None, str | None]:
    """Return (runid, timestamp) for the latest report of a module.
    Uses a LEFT JOIN on llmruns to get the most accurate finish/start time
    even when no issues were ingested into the DB.
    """
    with connect() as con:
        row = con.execute(
            "SELECT r.run_id, "
            "       COALESCE(l.end_time, l.start_time, r.started) AS ts "
            "FROM report r "
            "LEFT JOIN llmruns l ON l.runid = r.run_id "
            "WHERE r.module = ? "
            "ORDER BY r.run_id DESC LIMIT 1",
            (module,)
        ).fetchone()
        if not row:
            return None, None
        return row["run_id"], row["ts"]
    