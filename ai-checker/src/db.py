"""SQLite persistence for ai-checker findings.

DB lives at ai-checker/config/check.db (gitignored). All writes are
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

from common import FILE_REF_RE, OUT_ROOT, ROOT, parse_excluded_tag, parse_findings
from db_validate import validate_params

SCHEMA_VERSION = 19

def _current_project_db() -> Path:
    """Read lock.<project> from AI_ROOT, return config/check-<project>.db.
    Falls back to config/check.db if no lock file (legacy mode)."""
    locks = sorted(_HERE.parent.glob("lock.*"))
    if not locks:
        return _CONFIG / "check.db"
    if len(locks) > 1:
        print(f"[ai-checker] warn: multiple lock files: "
              f"{[f.name for f in locks]}; using first", file=sys.stderr)
    return project_db_path(locks[0].suffix[1:])

CONFIG_TABLES = ("statuses", "params", "transition_status")

DEFAULTS: dict[tuple[str, str], int | float | bool | str] = {
    ("check", "max_chars"):             80_000,
    ("check", "temperature"):           0.2,
    ("check", "tag_context_chars"):     20_000,
    ("check", "carry_statuses"):        "rejected,no-action",
    ("check", "carry_similarity"):      0.80,
    ("check", "suppress_hint"):         True,
    ("check", "extensions"):            ".c,.h",  # "source extensions reviewed by ai-check (comma-separated)"),
    ("check", "prompt_lang"):           "ru",
    ("fix",   "max_source_chars"):      100_000,
    ("fix",   "default_limit"):         50,
    ("fix",   "max_diff_lines"):        20,
    ("fix",   "temperature"):           0.0,
    ("fix",   "verify_targets"):        "test-{project},analyze-{project}",
    ("fix",   "verify_on_merge"):       False,
    ("fix",   "verify_on_commit"):      True,
    ("fix",   "keep_failed_worktree"):  "1", # "on verify failure keep the fix worktree aside (<name>-failed, detached HEAD) for inspection")
    ("llm",   "url"):                   "http://127.0.0.1:1234",
    ("llm",   "model_name"):            "",
    ("llm",   "api-key"):               "test1",
    ("llm",   "retry_rebuild_count"):   "2",
    ("llm",   "api_prefix"):            "/v1",
    ("llm",   "models_path"):           "/models",
    ("llm",   "chat_path"):             "/chat/completions",
    ("llm",   "timeout"):               2400,
    ("llm",   "health_timeout"):        10,
    ("llm",   "model_prefer"):          "qwen",
    ("track", "mode"):                  "off",     # off | dry | live
    ("track", "backend"):               "jira",    # jira | gitea
    ("track", "jira_link"):             "",
    ("track", "jira_project"):          "",
    ("track", "jira_token"):            "",
    ("track", "jira_auth"):             "bearer",  # bearer | basic
    ("track", "jira_user"):             "",
    ("track", "jira_issuetype"):        "Bug",
    ("track", "jira_api"):              "rest",    # rest | plain (json-server)
    ("track", "jira_dry_run"):          True,
    ("track", "gitea_link"):            "",
    ("track", "gitea_owner"):           "",
    ("track", "gitea_repo"):            "",
    ("track", "gitea_token"):           "",
    ("track", "gitea_labels"):          "",
    ("track", "gitea_dry_run"):         True,
    ("track", "autoupload"):            False,   # ai-check auto-pushes at end; ai-push ignores this
    ("stats", "count"):                 "5", #"how many recent baselines ai-stat-<proj> shows (newest first)",
    ("test", "db"):                     "config/test_check.db",
    ("test", "repo"):                   "tests/repo",
    ("test", "out"):                    "tests/reports",
    ("test", "mergearea"):              "tests/mergearea",
    ("test", "projects"):               "tests/projects",
    ("test", "fixtures"):               "tests/fixtures",
    ("test", "journal"):                "tests/artifacts/emulate.jsonl",
    ("test", "track_repo"):             "test-sandbox",
    ("test", "verify_targets"):         "all-{project},run-{project}",
    ("test", "report_fixture"):         "check.md",
    ("test", "classifier_fixture"):     "classifier.json",
    ("test", "stub_host"):              "127.0.0.1",
    ("test", "stub_port"):              0,
    ("test", "stub_chunk"):             256,
    ("test", "stub_model"):             "emulated",
}


MODULES: dict[str, str] = {
    "check":    "AI review pipeline: chunk size, model, prompt budget",
    "fix":      "AI fix pipeline: prompt budget, diff limit, default count",
    "db":       "Database: schema, migrations, queries",
    "llm":      "LM Studio endpoint and model selection",
    "common":   "Shared constants, regexes, parser, lock",
    "report":   "Report header formatting",
    "track":    "Tracker related params",
    "stats":    "Common statistics info",
    "test":     "Self-test machine: isolation paths (templates, {run} substituted)",
}

STATUS_ADDED        = "added"
STATUS_PROPOSED     = "proposed-to-fix"
STATUS_ANALYZE      = "analyze-by-dev"
STATUS_FIXED        = "fixed"
STATUS_REJECTED     = "rejected"
STATUS_FAILED       = "failed"
STATUS_STALE        = "stale"
STATUS_NO_ACTION    = "no-action"
STATUS_SUPPRESSED   = "suppressed"
STATUS_MERGED       = "merged"
STATUS_LLM_ERROR    = "llm-error"

# name -> (descr, terminal). Insertion order = column order in status.py.
# descr is code-owned documentation (refreshed on every seed).
# terminal is DB-owned policy: edit it in the DB, seeding never resets it.
STATUSES_META: dict[str, tuple[str, bool, bool]] = {
    STATUS_ADDED:      (
        "found by ai-review, not triaged yet",          
        False, 
        False),
    STATUS_PROPOSED:   (
        "validated local patch cached, not committed",  
        False, 
        False),
    STATUS_ANALYZE:    (
        "non-local change, needs a human",              
        False, 
        True),
    STATUS_FIXED:      (
        "committed to a fix branch, awaiting merge",    
        False, 
        True),
    STATUS_MERGED:     (
        "patch merged into the base branch",            
        True,  
        True),
    STATUS_REJECTED:   (
        "rejected by a human",                          
        True,  
        True),
    STATUS_FAILED:     (
        "LLM/validation/commit failed",                 
        True,  
        True),
    STATUS_STALE:      (
        "superseded by a newer project report",         
        True,  
        True),
    STATUS_NO_ACTION:  (
        "classifier verified: not a defect",            
        True,  
        True),
    STATUS_SUPPRESSED: (
        "matches an earlier rejected/no-action finding",
        True,  
        True),
    STATUS_LLM_ERROR:  (
        "LLM/network error during classification; rerun ai-fix to retry",
        False,   # не терминальный — можно переоткрыть / перепробовать
        False,   # не resolved — стоит в eligible для classify
),
}
STATUSES = set(STATUSES_META)      # argparse choices, update_issue_status

# (tname, colname, value, descr, direction).
# colname = comma-sep columns to copy; value = comma-sep key columns.
# Inserted as rules, not values: editing a row in the DB changes what
# carry_config_from transfers. INSERT OR IGNORE in seed preserves edits.
DATA_TRANSFER: list[tuple[str, str, str, str, str]] = [
    ("statuses", "terminal,resolved", "name",
     "status policy: terminal/resolved flags are local decisions",
     "oneway"),
    ("trackers", "enabled", "tracker",
     "which tracker backend is active",
     "oneway"),
    ("tracker_params", "value", "tracker,param",
     "tracker credentials and endpoint settings",
     "oneway"),
    ("tracker_labels", "color", "tracker,label_name",
     "label colors may be customized per install",
     "oneway"),
    ("transition_status", "allowed", "status,actor,new_status",
     "workflow transitions enabled/disabled",
     "oneway"),
]

STATUS_PROPOSALS = {
    "analyze-by-dev":
        "Draft a fix anyway: make ai-fix-propose-<project> FIXLIST=<keys> "
        "(propose overrides the needs_review verdict); one-shot "
        "propose+commit: make ai-fix-propose-commit-<project> FIXLIST=<keys>",
    "no-action":
        "Override the not-a-defect verdict: make ai-fix-propose-<project> "
        "FIXLIST=<keys> (or ai-fix-propose-commit-<project> for "
        "propose+commit)",
    "proposed-to-fix":
        "Proposal ready: make ai-fix-commit-<project> FIXLIST=<keys>",
    "failed":
        "Fresh LLM pass: make ai-fix-<project> FIXLIST=<keys> "
        "AI_FIX_REFETCH=1; a cached proposal, if any, can be committed "
        "directly: make ai-fix-commit-<project> FIXLIST=<keys>",
    "fixed":
        "Merge: make ai-merge-<project>; inspect: git show <commit>; "
        "drop: git branch -D <branch>",
    "rejected":
        "Reopen: make ai-reopen-<project> FIXLIST=<keys>",
    "added": "", "merged": "", "suppressed": "", "stale": "",
    "llm-error":
        "Retry: make ai-fix-<project>  (retries all eligible findings); "
        "retry specific: make ai-fix-<project> FIXLIST=<keys>; "
        "give up: make ai-reject-<project> FIXLIST=<keys>",
}

# Section names for check reports, by language and severity level.
# level: 1=critical, 2=important, 3=minor
# (lang, level, name, descr) — level = placement in the prompt
PROMPT_LEVELS: list[tuple[str, int, str, str]] = [
    ("ru", 1, "Критично",  "critical defects: correctness, security, crashes"),
    ("ru", 2, "Важно",     "important issues: API design, thread-safety, portability"),
    ("ru", 3, "Мелочи",    "minor nits: style, typos, documentation"),
    ("en", 1, "Critical",  "critical defects: correctness, security, crashes"),
    ("en", 2, "Important", "important issues: API design, thread-safety, portability"),
    ("en", 3, "Minor",     "minor nits: style, typos, documentation"),
]


TRACKER_MAP: dict[tuple[str, str], str] = {
    ("jira", STATUS_ADDED):      "To Do",
    ("jira", STATUS_PROPOSED):   "In Progress",
    ("jira", STATUS_ANALYZE):    "In Progress",
    ("jira", STATUS_FIXED):      "In Review",
    ("jira", STATUS_MERGED):     "Done",
    ("jira", STATUS_REJECTED):   "Done",
    ("jira", STATUS_NO_ACTION):  "Done",
    ("jira", STATUS_LLM_ERROR):  "To Do",
    ("jira", STATUS_STALE):      "Done",
    ("jira", STATUS_SUPPRESSED): "Done",
    ("gitea", STATUS_ADDED):     "open",
    ("gitea", STATUS_PROPOSED):  "open",
    ("gitea", STATUS_ANALYZE):   "open",
    ("gitea", STATUS_FIXED):     "open",
    ("gitea", STATUS_MERGED):    "closed",
    ("gitea", STATUS_REJECTED):  "closed",
    ("gitea", STATUS_NO_ACTION): "closed",
    ("gitea", STATUS_LLM_ERROR): "open",
    ("gitea", STATUS_STALE):     "closed",
    ("gitea", STATUS_SUPPRESSED): "closed",
}

TRACKERS_META: dict[str, str] = {
    "jira":  "Atlassian Jira Cloud / Server (REST or json-server mock)",
    "gitea": "Gitea self-hosted: issues, labels, milestones, boards",
}

# (tracker, param) -> (default_value, descr)
TRACKER_PARAMS: dict[tuple[str, str], tuple[str, str]] = {
    ("jira", "issuetype"):       ("Bug",          "Jira issue type name"),
    ("jira", "api"):             ("rest",         "rest | plain (json-server)"),
    ("jira", "auth"):            ("bearer",       "bearer | basic"),
    ("gitea", "labels"):         ("",             "extra label names, comma-sep"),
    ("gitea", "milestone"):      ("auto-fix",     "milestone title; '' = none"),
    ("gitea", "board_template"): ("basic_kanban", "basic_kanban|bug_triage|none"),
}

# Один источник меток; раскладывается по всем бэкендам автоматически.
_LABEL_SPEC: dict[str, tuple[str, str]] = {
    "ai-checker":  ("1d76db", "created by ai-checker integration"),
    "Критично":    ("b60205", "ai-checker section: critical"),
    "Важно":       ("d93f0b", "ai-checker section: important"),
    "Мелочи":      ("fbca04", "ai-checker section: minor"),
    "ai-accepted": ("0e8a16", "human confirmed: defect, fix wanted"),
    "ai-rejected": ("535353", "human declined: not a defect / won't fix"),
}
TRACKER_LABELS: dict[tuple[str, str], tuple[str, str]] = {
    (t, name): spec for t in TRACKERS_META for name, spec in _LABEL_SPEC.items()
}

TRACKER_MILESTONES: dict[tuple[str, str], str] = {
    ("gitea", "auto-fix"): "ai-checker auto-fix pipeline",
}

# (type, lang) -> (filename, descr). filename must exist in prompts/.
PROMPT_FILES_META: dict[tuple[str, str], tuple[str, str]] = {
    ("check",          "ru"): ("prompt_check.ru",          "ai-check system prompt"),
    ("check",          "en"): ("prompt_check.en",          "ai-check system prompt"),
    ("check_suppress", "ru"): ("prompt_check_suppress.ru", "suppression hint template"),
    ("check_suppress", "en"): ("prompt_check_suppress.en", "suppression hint template"),
}

# Structural auto-bucket: name == relativepath == '.'. Code-owned:
# seed, auto()-fallback and the schema DEFAULT must all use this one
# value; a rename touches exactly here (+ check.sql literal).
PROJ_MODULE_DEFAULT = "."

# File type classification: extension -> type. Code-owned reference
# dictionary, like STATUSES_META / PROMPT_LEVELS; seeded into
# projfiletypes. Moves to dictionary.py later with the rest.
FILE_TYPE_MAP: dict[str, str] = {
    ".c": "source", ".cpp": "source", ".cc": "source", ".cxx": "source",
    ".h": "include", ".hpp": "include", ".hxx": "include", ".inl": "include",
    ".mk": "make",
}
# Exact names with no usable extension — same dictionary family.
FILE_TYPE_NAMES: dict[str, str] = {
    "Makefile": "make", "makefile": "make", "GNUmakefile": "make",
    "Makefile.common": "make",
}
PROJ_FILE_TYPES: dict[str, str] = {
    "source":  "C/C++ implementation files",
    "include": "Header files (declarations, macros, inline)",
    "make":    "Makefiles and make fragments (build description)",
}
# Default scan exclusions. POLICY, DB-owned: rows are inserted only at
# DB creation / migration; deleting a row is a deliberate per-project
# un-exclusion and seeding must never resurrect it. descr is code-owned.
PROJ_DEF_EXCLUDE: list[tuple[str, int, str]] = [
    ("build", 0, "build artifacts"),
    ("bkp", 0, "backups"),
    ("docs", 0, "documentation"),
    ("scripts", 0, "helper scripts"),
    ("ai-checker", 0, "the tool itself"),
    ("skeleton", 0, "project templates"),
    (".git", 0, "git internals"),
    (".github", 0, "CI config"),
    (".vscode", 0, "editor config"),
    ("__pycache__", 0, "python bytecode"),
    ("node_modules", 0, "npm deps"),
    ("venv", 0, "python venv"),
    (".venv", 0, "python venv"),
    ("Makefile", 1, "root build file"),
    ("Makefile.common", 1, "shared build file"),
    ("Doxyfile", 1, "doxygen config"),
    ("Dockerfile.dev", 1, "dev image"),
    ("README.md", 1, "documentation"),
    ("CHANGELOG.md", 1, "documentation"),
    ("DISCLAIMER.md", 1, "documentation"),
    ("LICENSE", 1, "legal"),
    (".gitignore", 1, "git config"),
]

_RESOLVED_SQL = "status IN (SELECT name FROM statuses WHERE resolved = 1)"

def carry_config_from(src: Path) -> dict[str, int]:
    """Reconcile DB-owned config of the CURRENT db with src, driven by the
    data_transfer rules read from SOURCE. For each carried table: matching
    rows are updated, and rows DECLARED FOR TRANSFER but absent from source
    are DELETED from the target (each deletion printed). Nothing silent.
    Missing src/table = skip, not crash."""
    if not src.is_file() or src.resolve() == DB_PATH.resolve():
        return {}
    out: dict[str, int] = {}
    s = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
    s.row_factory = sqlite3.Row
    try:
        have_src = {r[0] for r in s.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        rules = ([dict(r) for r in s.execute(
                     "SELECT tname, colname, value FROM data_transfer")]
                 if "data_transfer" in have_src else [])
        with connect() as con:
            have_tgt = {r[0] for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}

            # params: upsert all source rows, then drop target-only rows
            if "params" in have_src and "params" in have_tgt:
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
                        print(f"[ai-proj] carried: params "
                              f"{tr['module']}.{tr['name']} deleted "
                              f"(absent in source)")

            # carry the rules themselves so the target self-documents
            if "data_transfer" in have_src and "data_transfer" in have_tgt:
                dt_rows = [(r["tname"], r["colname"], r["value"],
                            r["descr"], r["direction"], r["dt"])
                           for r in s.execute(
                               "SELECT tname,colname,value,descr,"
                               "direction,dt FROM data_transfer")]
                con.executemany(
                    "INSERT INTO data_transfer "
                    "(tname,colname,value,descr,direction,dt) "
                    "VALUES (?,?,?,?,?,?) "
                    "ON CONFLICT(tname,colname) DO UPDATE SET "
                    "  value=excluded.value, descr=excluded.descr, "
                    "  direction=excluded.direction", dt_rows)
                out["data_transfer"] = len(dt_rows)

            # each rule: update matches, delete rows absent from source
            for rule in rules:
                table = rule["tname"]
                cols = [c.strip() for c in rule["colname"].split(",") if c.strip()]
                key = [k.strip() for k in rule["value"].split(",") if k.strip()]
                if not cols or not key or table not in have_src \
                        or table not in have_tgt:
                    continue
                sel = ", ".join(key + cols)
                src_rows = [tuple(r) for r in s.execute(
                    f"SELECT {sel} FROM {table}")]
                if not src_rows:
                    continue
                sets = ", ".join(f"{c}=?" for c in cols)
                where = " AND ".join(f"{k}=?" for k in key)
                cur = con.executemany(
                    f"UPDATE {table} SET {sets} WHERE {where}",
                    [row[len(key):] + row[:len(key)] for row in src_rows])
                out[table] = cur.rowcount
                src_key_set = {row[:len(key)] for row in src_rows}
                for tr in con.execute(
                        f"SELECT {', '.join(key)} FROM {table}"):
                    if tuple(tr) not in src_key_set:
                        con.execute(f"DELETE FROM {table} WHERE {where}",
                                    tuple(tr))
                        dk = f"{table}_deleted"
                        out[dk] = out.get(dk, 0) + 1
                        kdesc = ", ".join(f"{k}={v}"
                                          for k, v in zip(key, tuple(tr)))
                        print(f"[ai-proj] carried: {table} ({kdesc}) "
                              f"deleted (absent in source)")
    finally:
        s.close()
    return out


def carry_ddls(src: Path) -> list[str]:
    """Copy CREATE TABLE ddl for tables that exist in src but are missing
    in the CURRENT db. Tables only for now (indexes/triggers later if
    needed). Returns names of tables created. Missing src = no-op."""
    
    if not src.is_file() or src.resolve() == DB_PATH.resolve():
        return []
    created: list[str] = []
    s = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
    try:
        src_tables = {r[0]: r[1] for r in s.execute(
            "SELECT name, sql FROM sqlite_master "
            "WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
        with connect() as con:
            have = {r[0] for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            for name, ddl in src_tables.items():
                if name in have or not ddl:
                    continue
                con.execute(ddl)
                created.append(name)
                print(f"[ai-proj] carried ddl: table {name} created")
    finally:
        s.close()
    return created


_HERE           = Path(__file__).resolve().parent        # .../ai-checker/src
_CONFIG         = _HERE.parent / "config"                # .../ai-checker/config
_TESTING = os.environ.get("TESTING", "").strip().lower() in ("1", "true", "yes", "on")

def main_db_path() -> Path:
    """The original single-project db: source of infra config."""
    return _CONFIG / "check.db"

def project_db_path(name: str) -> Path:
    return _CONFIG / f"check-{name}.db"


SCHEMA_PATH     = _CONFIG / "check.sql"
_CODE_SPAN_RE   = re.compile(r"`([^`]+)`")
_IDENT_RE       = re.compile(r"[A-Za-z_]\w*")
_schema_cache: str | None = None

_TOKENS_AGG = (
    "COUNT(*) AS runs, "
    "COUNT(CASE WHEN requests > 0 THEN 1 END) AS successful_runs, "
    "COALESCE(SUM(in_tokens), 0) AS in_tokens, "
    "COALESCE(SUM(out_tokens), 0) AS out_tokens, "
    "COALESCE(SUM(origin_chars), 0) AS origin_chars, "
    "COALESCE(SUM(origin_lines), 0) AS origin_lines, "
    "COALESCE(SUM(processed_chars), 0) AS processed_chars, "
    "COALESCE(SUM(processed_lines), 0) AS processed_lines, "
    "CAST(COALESCE(SUM((julianday(end_time) - julianday(start_time)) "
    "     * 86400), 0) AS INT) AS secs")

# id -> (category, name, descr, positive). descr code-owned, rest DB-owned.
TESTCASES_META: dict[int, tuple[str, str, str, int]] = {
    1: ("simulation", "testprj1",
        "happy path: adopt -> classify -> commit -> merge", 1),
    2: ("refusal", "testprj2",
        "classifier refuses: no-action closes ticket, needs-review stays open", 0),
}

# replyid -> (category, seq, target, descr)
TESTREPLIES_META = {
    1: ("simulation", 1, "ai-check-{name}",       "review + autoupload tickets"),
    2: ("simulation", 2, "ai-fix-{name}",         "classify"),
    3: ("simulation", 3, "ai-fix-commit-{name}",  "commit cached proposals"),
    4: ("simulation", 4, "ai-merge-{name}",       "merge into sandbox master"),
    5: ("refusal",    1, "ai-check-{name}",       "review + autoupload tickets"),
    6: ("refusal",    2, "ai-fix-{name}",         "classify refuses both findings"),
}
# (case, replyid, seq, expected_result, descr)
TEST_EXPECTED = [
    (1, 1, 1, "remote count = 3", "check autoupload created live tickets"),
    (1, 1, 2, "status 1/1 = added", "ingested, not triaged"),
    (1, 2, 1, "status 1/1 = proposed-to-fix", "local proposal cached"),
    (1, 2, 2, "status 1/2 = analyze-by-dev", "non-local verdict"),
    (1, 2, 3, "status 1/1001 = no-action", "not-a-defect verdict"),
    (1, 2, 4, "calls classify = 3", "one stub call per finding"),
    (1, 3, 1, "status 1/1 = fixed", "commit landed"),
    (1, 3, 2, "branch ai-checker-{name}-* count = 1", "one fix branch"),
    (1, 4, 1, "status 1/1 = merged", "merge recorded"),
    (1, 4, 2, "master contains Check fopen result in parse_int", "subject on master"),
    (1, 4, 3, "branch ai-checker-{name}-* count = 0", "branch deleted"),
    (1, 4, 4, "file {name}/src/main.c contains if (!f)", "patch in tree"),
    (1, 4, 5, "remote status 1/1 = closed", "merged ticket closed"),
    # refusal
    (2, 5, 1, "remote count = 2", "check autoupload created live tickets"),
    (2, 5, 2, "status 1/1 = added", "ingested, not triaged"),
    (2, 5, 3, "status 1/2 = added", "ingested, not triaged"),
    (2, 6, 1, "status 1/1 = no-action", "not-a-defect verdict"),
    (2, 6, 2, "status 1/2 = analyze-by-dev", "non-local verdict"),
    (2, 6, 3, "remote status 1/1 = closed", "no-action decision closes ticket"),
    (2, 6, 4, "remote status 1/2 = open", "needs-review keeps ticket open"),
    (2, 6, 5, "calls classify = 2", "one stub call per finding"),
]
        
def _test_db_path() -> Path:
    """test.db lives in MAIN params; raw read, connect() not usable yet."""
    try:
        con = sqlite3.connect(_CONFIG / "check.db")
        row = con.execute("SELECT value FROM params "
                          "WHERE module='test' AND name='db'").fetchone()
        con.close()
    except sqlite3.Error:
        row = None
    raw = (row[0] if row else "") or "config/test_check.db"
    p = Path(raw)
    return p if p.is_absolute() else _HERE.parent / p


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
        _schema_cache = SCHEMA_PATH.read_text(encoding="utf-8")
    return _schema_cache

def _now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


def check_extensions() -> list[str]:
    raw = get_param("check", "extensions", ".c,.h")
    return [e.strip().lower() for e in raw.split(",") if e.strip()]


def param(module: str, name: str):
    """Typed value; the default comes from DEFAULTS, so no caller ever
    repeats a literal (works even before the row exists)."""
    return get_param(module, name, DEFAULTS[(module, name)])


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
                  project: str,
                  kind: str = "full", 
                  model: str | None = None,
                  excluded_dirs: str = "") -> int | None:
    """Make sure an on-disk report has a row in the DB; adopt it if not.

    Reports outlive the DB: 'make clean' keeps them, a schema bump may
    recreate check.db. fix.py reads findings from the .md, so without
    a report row every status write silently matches zero rows.

    Adoption costs no LLM calls: findings are re-parsed from the very
    same markdown check.py wrote, with the same parser, so ids (and
    therefore FIXLIST keys) are identical. Never touches an existing
    report row — ingest_report's DELETE+reinsert is NOT used here.

    Returns report.run_id, or None if the report could not be adopted.
    """

    rel = _rel(report_path)
    if report_id_by_path(report_path) is not None:
        return report_runid(report_path)

    p = Path(report_path)
    try:
        findings = parse_findings(p.read_text(encoding="utf-8"))
    except OSError as exc:
        print(f"[ai-checker] db: cannot adopt {rel}: {exc}", file=sys.stderr)
        return None

    # rotate_reports() may have moved an already-ingested report into
    # hist/. Re-point the existing row instead of duplicating it.
    with connect() as con:
        row = con.execute(
            "SELECT id, run_id FROM report WHERE project = ? AND path LIKE ?",
            (project, "%/" + p.name)).fetchone()
        if row:
            con.execute("UPDATE report SET path = ? WHERE id = ?", (rel, row["id"]))
            return row["run_id"]

    started = datetime.fromtimestamp(p.stat().st_mtime)
    ts = started.strftime("%Y-%m-%dT%H:%M:%S")
    with connect() as con:
        # issue.runid is NOT NULL REFERENCES llmruns — a real row is
        # required. url='(adopted)' + zero tokens keep ai-runs honest.
        runid = con.execute(
            "INSERT INTO llmruns (kind, url, name, start_time, end_time, "
            "  status, in_tokens, out_tokens, requests) "
            "VALUES ('check', '(adopted)', ?, ?, ?, 'ok', 0, 0, 0)",
            (model, ts, ts)).lastrowid

    ingest_report(project=project, 
                  report_path=p, 
                  model=model,
                  kind=kind, 
                  started=started, 
                  duration_s=None,
                  findings=findings, 
                  runid=runid,
                  excluded_dirs=excluded_dirs)
    print(f"[ai-checker] db: adopted {rel} "
          f"({len(findings)} issue(s), runid={runid})",
          file=sys.stderr)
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

TABLE_LOCAL_BASE = 1000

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
            _seed_all(con)
            import db_status
            db_status.seed(con)
            con.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        elif v != SCHEMA_VERSION:
            raise RuntimeError(
                f"check.db schema v{v}, expected v{SCHEMA_VERSION}; "
                f"delete {DB_PATH} to recreate (data will be lost)"
            )
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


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

def ingest_report(*, project: str, report_path: Path, model: str,
                  kind: str, started: datetime, duration_s: float,
                  findings: list[dict],
                  runid: int | None = None,
                  baseline_branch: str | None = None,
                  excluded_dirs: str = "") -> None:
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
            "(project, path, base_sha, model, kind, started, "
            " duration_s, run_id, baseline_branch, dt, excluded_dirs) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (project, rel, sha, model, kind,
             started.strftime("%Y-%m-%dT%H:%M:%S"), duration_s,
             runid, baseline_branch, now, excluded_dirs))
        report_id = cur.lastrowid

        skipped_dup = 0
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
                    " section, title, text, status, dt) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (report_id, runid or 0, fid, chunk_id, local_id,
                     f["section"], title, f["text"], STATUS_ADDED, now))
            except sqlite3.IntegrityError:
                skipped_dup += 1
        if skipped_dup:
            print(f"  ERROR: {skipped_dup} duplicate finding(s) "
                  f"skipped during ingest", file=sys.stderr)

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
        projects = [r["project"] for r in con.execute(
            "SELECT DISTINCT project FROM report WHERE run_id = ?",
            (runid,)).fetchall()]

        for project in projects:
            this_ids = [r["id"] for r in con.execute(
                "SELECT id FROM report WHERE run_id = ? AND project = ?",
                (runid, project)).fetchall()]
            if not this_ids:
                continue

            ph_this = ",".join("?" * len(this_ids))
            older = [r["id"] for r in con.execute(
                f"SELECT id FROM report WHERE project = ? "
                f"  AND id NOT IN ({ph_this})",
                (project, *this_ids)).fetchall()]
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
            import db_status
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
    """Most recent check-runid per project (from report.run_id).

    Used by 'make ai-status' to label each row as 'project(N)' so the
    numbers are tied to a concrete run. Stale reports do not contribute —
    MAX picks the newest report per project.
    """
    with connect() as con:
        rows = con.execute(
            "SELECT project, MAX(run_id) AS rid "
            "FROM report GROUP BY project"
        ).fetchall()
    return {r["project"]: r["rid"] for r in rows if r["rid"]}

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

def _seed_modules(con: sqlite3.Connection) -> None:
    """Insert missing modules. Idempotent."""
    for name, descr in MODULES.items():
        con.execute(
            "INSERT OR IGNORE INTO modules (name, descr) VALUES (?, ?)",
            (name, descr))

def _seed_tracker_mapping(con: sqlite3.Connection) -> None:
    for (backend, status), remote in TRACKER_MAP.items():
        con.execute("INSERT OR IGNORE INTO tracker_mapping "
                    "(backend, status, remote_status) VALUES (?, ?, ?)",
                    (backend, status, remote))

def _seed_trackers(con: sqlite3.Connection) -> None:
    """descr code-owned (refreshed); enabled DB-owned (preserved).
    On FIRST seed exactly one backend is enabled — the code default
    from DEFAULTS['track','backend'] — so the single-enabled validator
    passes on a fresh DB. Existing rows keep their enabled flag."""
    default_backend = str(DEFAULTS.get(("track", "backend"), "jira"))
    for name, descr in TRACKERS_META.items():
        con.execute(
            "INSERT INTO trackers (tracker, descr, enabled) VALUES (?, ?, ?) "
            "ON CONFLICT(tracker) DO UPDATE SET descr = excluded.descr",
            (name, descr, int(name == default_backend)))


def _seed_tracker_params(con: sqlite3.Connection) -> None:
    """value DB-owned (insert-if-missing, never reset); descr code-owned."""
    for (tracker, param), (default, descr) in TRACKER_PARAMS.items():
        con.execute(
            "INSERT INTO tracker_params (tracker, param, value, descr) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(tracker, param) DO UPDATE SET descr = excluded.descr",
            (tracker, param, default, descr))


def _seed_tracker_labels(con: sqlite3.Connection) -> None:
    """color DB-owned (user may recolor); descr code-owned."""
    for (tracker, name), (color, descr) in TRACKER_LABELS.items():
        con.execute(
            "INSERT INTO tracker_labels (tracker, label_name, color, descr) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(tracker, label_name) DO UPDATE SET descr = excluded.descr",
            (tracker, name, color, descr))


def _seed_tracker_milestones(con: sqlite3.Connection) -> None:
    for (tracker, name), descr in TRACKER_MILESTONES.items():
        con.execute(
            "INSERT INTO tracker_milestones (tracker, milestone_name, descr) "
            "VALUES (?, ?, ?) "
            "ON CONFLICT(tracker, milestone_name) DO UPDATE SET descr = excluded.descr",
            (tracker, name, descr))

        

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


def load_prompt(ptype: str, lang: str, **subs: str) -> str:
    """Read prompts/<filename> from the registry, substitute
    {placeholders} literally. Missing row/file = loud error: a silent
    fallback would review code with a prompt nobody can find."""
    from common import AI_ROOT
    path = AI_ROOT / "prompts" / prompt_filename(ptype, lang)
    if not path.is_file():
        raise FileNotFoundError(f"prompt file missing: {path}")
    text = path.read_text(encoding="utf-8")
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
    _seed_tracker_mapping(con)
    _seed_trackers(con)          # parents before child (FK)
    _seed_tracker_params(con)
    _seed_tracker_labels(con)
    _seed_tracker_milestones(con)
    _seed_modules(con)
    _seed_params(con)
    _seed_prompt_levels(con)
    _seed_prompt_files(con)
    _seed_data_transfer(con)
    _seed_projmodules_default(con)
    _seed_projfiletypes(con)
    _seed_projdefexclude(con)
    import db_status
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

def _db_set_if_not_fixed(status: str | None) -> bool:
    return status is not None and status not in resolved_statuses()

def fixed_issues(project: str | None = None,
                 latest_only: bool = False) -> list[dict]:
    """Issues awaiting merge, oldest first (merge in commit order)."""

    q = ("SELECT i.id, i.runid, i.chunk_id, i.local_id, i.section, "
         "       i.title, i.fix_branch, i.fix_commit, r.project "
         "FROM issue i JOIN report r ON r.id = i.report_id "
         "WHERE i.status = ? AND i.fix_branch IS NOT NULL ")
    params: list = [STATUS_FIXED]
    if project:
        q += "AND r.project = ? "
        params.append(project)
    if latest_only:
        q += ("AND r.id = (SELECT MAX(id) FROM report "
              "WHERE project = r.project) ")
    q += "ORDER BY r.project, i.runid, i.chunk_id, i.local_id"
    with connect() as con:
        return [dict(r) for r in con.execute(q, params)]


def mark_merged(issue_id: int, merge_commit: str) -> bool:
    """fixed -> merged. Guarded by status so re-runs are idempotent."""

    import db_status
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
    """Project name from lock file, or None if no lock."""

    if _TESTING:
        return None
    lock_files = list(_HERE.parent.glob("lock.*"))
    if not lock_files:
        return None
    return lock_files[0].suffix[1:]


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
            "FROM params p JOIN modules m ON m.name = p.module "
            "ORDER BY p.module, p.name").fetchall()
    return [dict(r) for r in rows]


def all_modules() -> list[dict]:
    with connect() as con:
        rows = con.execute(
            "SELECT name, descr FROM modules ORDER BY name").fetchall()
    return [dict(r) for r in rows]

def summary_by_project_status(latest_only: bool = True) -> dict[str, dict[str, int]]:
    """Returns {project: {status: count}} for the latest report per project."""
    where = ("WHERE r.id = (SELECT MAX(id) FROM report WHERE project = r.project) "
             if latest_only else "")
    with connect() as con:
        rows = con.execute(
            "SELECT r.project, i.status, COUNT(*) AS n "
            "FROM issue i JOIN report r ON r.id = i.report_id "
            f"{where}"
            "GROUP BY r.project, i.status "
            "ORDER BY r.project, i.status").fetchall()
    out: dict[str, dict[str, int]] = {}
    for r in rows:
        out.setdefault(r["project"], {})[r["status"]] = r["n"]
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

def list_issues(project: str | None = None,
                status: str | None = None,
                latest_only: bool = True) -> list[dict]:
    """Return issue rows as plain dicts, newest report first.

    latest_only=True (default) restricts to the most recent report
    per project, so superseded ('stale') runs don't drown the view.
    Each dict has an extra 'key' = '<chunk_id>/<local_id>'.
    """
    q = ("SELECT r.project, r.id AS report_id, i.id, "
         "r.started AS report_started, i.runid AS check_runid, "
         "i.chunk_id, i.local_id, i.section, i.finding_id, i.status, "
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

    if project:
        q += "AND r.project = ? "
        params.append(project)
    if status:
        q += "AND i.status = ? "
        params.append(status)
    if latest_only:
        q += ("AND r.id = (SELECT MAX(id) FROM report "
              "WHERE project = r.project) ")
        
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
    if kind not in ("check", "fix"):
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


def standing_decisions(project: str, limit: int = 20) -> list[dict]:
    """Currently-standing rejections, newest per decision-root, for the hint."""
    carry = _carry_set()
    if not carry:
        return []
    with connect() as con:
        rows = con.execute(
            "SELECT i.title, i.status, "
            "  COALESCE(i.carried_from, i.id) AS root "
            "FROM issue i JOIN report r ON r.id = i.report_id "
            "WHERE r.project = ? ORDER BY i.id DESC", (project,)).fetchall()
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


def carry_decisions(project: str, report_path: Path | str) -> list[dict]:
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

        import db_status
        if not db_status.can_transition_con(
                con, STATUS_ADDED, db_status.ACT_CARRY, STATUS_SUPPRESSED):
            return [] 
        
        fresh = con.execute(
            "SELECT id, chunk_id, local_id, title, text FROM issue "
            "WHERE report_id = ? AND status = 'added'", (rid,)).fetchall()
        history = con.execute(
            "SELECT i.id, i.runid, i.chunk_id, i.local_id, i.text, i.status "
            "FROM issue i JOIN report r ON r.id = i.report_id "
            "WHERE r.project = ? AND i.report_id != ? "
            "ORDER BY i.id DESC", (project, rid)).fetchall()
        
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
    """base_sha + baseline_branch + run_id + project for a report."""
    with connect() as con:
        r = con.execute(
            "SELECT project, run_id, base_sha, baseline_branch "
            "FROM report WHERE path = ?", (_rel(report_path),)).fetchone()
    return dict(r) if r else None


def open_baselines() -> list[dict]:
    """Baselines still needed: some actor can act on at least one issue.
    Eligibility comes from transition_status, not a hardcoded list."""

    with connect() as con:
        rows = con.execute(
            "SELECT DISTINCT r.project, r.run_id, r.baseline_branch "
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
            "SELECT DISTINCT project, run_id, baseline_branch "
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
    import db_status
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


def remote_links(project: str, backend: str) -> dict[int, dict]:
    """issue_id -> link row, for idempotency of repeated pushes."""

    with connect() as con:
        rows = con.execute(
            "SELECT rm.* FROM issue_remote rm "
            "JOIN issue i ON i.id = rm.issue_id "
            "JOIN report r ON r.id = i.report_id "
            "WHERE r.project = ? AND rm.backend = ?",
            (project, backend)).fetchall()
    return {r["issue_id"]: dict(r) for r in rows}


def projects_for_run(runid: int) -> list[str]:
    with connect() as con:
        return [r["project"] for r in con.execute(
            "SELECT DISTINCT project FROM report WHERE run_id = ?",
            (runid,)).fetchall()]


def remote_tickets_to_close(project: str, keep_runid: int) -> list[dict]:
    """Live (non-dry, not-yet-closed) remote tickets of OLDER runs of
    this project. Local status is irrelevant: a new baseline supersedes
    the whole previous period, fixed/merged included."""

    with connect() as con:
        rows = con.execute(
            "SELECT rm.issue_id, rm.backend, rm.remote_id, rm.remote_url, "
            "       i.runid, i.chunk_id, i.local_id, i.status "
            "FROM issue_remote rm "
            "JOIN issue i ON i.id = rm.issue_id "
            "JOIN report r ON r.id = i.report_id "
            "WHERE r.project = ? AND r.run_id != ? "
            "  AND rm.closed = 0 AND rm.dry = 0 AND rm.remote_id != ''",
            (project, keep_runid)).fetchall()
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
        return [r["project"] for r in con.execute(
            "SELECT DISTINCT project FROM report ORDER BY project")]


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
        q += "AND r.project = ? "
        params.append(project)
    with connect() as con:
        rows = con.execute(q, params).fetchall()
    return [(r["runid"], r["chunk_id"], r["local_id"]) for r in rows]


def fixlist_matcher(raw: str, project: str | None = None):
    """parse_fixlist with tracker-ticket resolution wired in."""
    from common import parse_fixlist
    return parse_fixlist(
        raw, ticket_resolver=lambda ref: keys_by_remote(ref, project))


def llmrun_set_baseline(runid: int, baseline_runid: int | None) -> None:
    with connect() as con:
        con.execute("UPDATE llmruns SET baseline_runid = ? WHERE runid = ?",
                    (baseline_runid, runid))


_TOKENS_SELECT = (
    "SELECT COUNT(*) AS runs, "
    "       COALESCE(SUM(in_tokens), 0) AS in_tokens, "
    "       COALESCE(SUM(out_tokens), 0) AS out_tokens, "
    "       COALESCE(SUM(origin_chars), 0) AS origin_chars, "
    "       COALESCE(SUM(origin_lines), 0) AS origin_lines, "
    "       COALESCE(SUM(processed_chars), 0) AS processed_chars, "
    "       COALESCE(SUM(processed_lines), 0) AS processed_lines, "
    "       CAST(COALESCE(SUM((julianday(end_time) - julianday(start_time)) "
    "            * 86400), 0) AS INT) AS secs ,"
    "       COUNT(CASE WHEN requests > 0 THEN 1 END) AS successful_runs "
    "FROM llmruns ")

def project_tokens_by_baseline(project: str, limit: int) -> list[dict]:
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
            "SELECT DISTINCT run_id FROM report WHERE project = ? "
            "AND run_id IS NOT NULL ORDER BY run_id DESC LIMIT ?",
            (project, limit))]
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
    return p if p.is_absolute() else _HERE.parent / p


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

def test_issue_status(project: str, chunk_id: int, local_id: int) -> str:
    """Latest status of a sandbox issue; '(none)' if absent."""
    with connect_test() as con:
        row = con.execute(
            "SELECT i.status FROM issue i JOIN report r "
            "ON r.id = i.report_id WHERE r.project = ? "
            "AND i.chunk_id = ? AND i.local_id = ? "
            "ORDER BY r.id DESC LIMIT 1",
            (project, chunk_id, local_id)).fetchone()
    return row["status"] if row else "(none)"


def test_remote_count(project: str) -> int:
    """Live (non-dry) remote tickets of a sandbox project."""
    with connect_test() as con:
        return con.execute(
            "SELECT COUNT(*) FROM issue_remote rm "
            "JOIN issue i ON i.id = rm.issue_id "
            "JOIN report r ON r.id = i.report_id "
            "WHERE r.project = ? AND rm.dry = 0 "
            "AND rm.remote_id != ''", (project,)).fetchone()[0]


def test_remote_status(project: str, chunk_id: int, local_id: int) -> str:
    with connect_test() as con:
        row = con.execute(
            "SELECT rm.remote_status FROM issue_remote rm "
            "JOIN issue i ON i.id = rm.issue_id "
            "JOIN report r ON r.id = i.report_id "
            "WHERE r.project = ? AND i.chunk_id = ? AND i.local_id = ? "
            "AND rm.dry = 0 ORDER BY rm.rowid DESC LIMIT 1",
            (project, chunk_id, local_id)).fetchone()
    return row["remote_status"] if row else "(none)"


def test_project_statuses(project: str) -> set[str]:
    with connect_test() as con:
        return {r["status"] for r in con.execute(
            "SELECT i.status FROM issue i JOIN report r "
            "ON r.id = i.report_id WHERE r.project = ?", (project,))}


def test_clear_project(project: str) -> None:
    """Drop report rows (issues/links cascade) of a sandbox project."""
    with connect_test() as con:
        con.execute("DELETE FROM report WHERE project = ?", (project,))


def test_issue_lines(project: str) -> list[str]:
    """Compact per-issue state for failure diagnostics."""
    with connect_test() as con:
        rows = con.execute(
            "SELECT i.chunk_id, i.local_id, i.status, i.reason "
            "FROM issue i JOIN report r ON r.id = i.report_id "
            "WHERE r.project = ? ORDER BY i.chunk_id, i.local_id",
            (project,)).fetchall()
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
    con.execute(
        "INSERT OR IGNORE INTO projmodules "
        "(name, relativepath, descr, del, excl, dt) "
        "VALUES (?, ?, 'all proj defaulted', 0, 0, ?)",
        (PROJ_MODULE_DEFAULT, PROJ_MODULE_DEFAULT, _now_iso()))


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


def set_project_paths(paths: list[str]) -> None:
    """Replace the scan roots of the CURRENT db."""
    now = _now_iso()
    with connect() as con:
        con.execute("DELETE FROM projpaths")
        for p in paths:
            con.execute("INSERT OR IGNORE INTO projpaths (path, dt) "
                        "VALUES (?, ?)", (str(Path(p).resolve()), now))


def proj_modules(include_deleted: bool = False) -> list[dict]:
    q = "SELECT name, relativepath, descr, del, excl FROM projmodules"
    if not include_deleted:
        q += " WHERE del = 0"
    with connect() as con:
        return [dict(r) for r in con.execute(q + " ORDER BY name")]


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


def projmodules_sync(scanned: dict[str, str]) -> dict[str, int]:
    """name -> relativepath from the scan. excl/descr DB-owned, never
    reset. '.' lives only while no real submodule exists."""
    now = _now_iso()
    c = {"added": 0, "restored": 0, "deleted": 0}
    real = {n: p for n, p in scanned.items() if n != "."}
    want = {n: p for n, p in scanned.items() if n != "."} if real \
        else dict(scanned)
    with connect() as con:
        cur = {r["name"]: r["del"] for r in con.execute(
            "SELECT name, del FROM projmodules")}
        for name, rel in want.items():
            old = cur.get(name)
            if old is None:
                descr = "all proj defaulted" if name == "." else ""
                con.execute(
                    "INSERT INTO projmodules "
                    "(name, relativepath, descr, del, excl, dt) "
                    "VALUES (?, ?, ?, 0, 0, ?)", (name, rel, descr, now))
                c["added"] += 1
                print(f"[ai-proj] module {name} ({rel}) added")
            elif old == 1:
                con.execute("UPDATE projmodules SET del=0, relativepath=?, "
                            "dt=? WHERE name=?", (rel, now, name))
                c["restored"] += 1
        for name, del_flag in cur.items():
            if name == PROJ_MODULE_DEFAULT:
                continue                      # structural, always alive
            if name not in want and del_flag == 0:
                con.execute("UPDATE projmodules SET del=1, dt=? WHERE name=?",
                            (now, name))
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
            if rel != PROJ_MODULE_DEFAULT and (
                    name == rel or name.startswith(rel + "/")):
                return m["name"]
        return PROJ_MODULE_DEFAULT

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
            mod = old_mod if (old_mod != PROJ_MODULE_DEFAULT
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
