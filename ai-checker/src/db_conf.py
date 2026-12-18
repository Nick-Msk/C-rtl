"""Configuration data for ai-checker DB.
Pure data: constants, dictionaries, metadata. No functions, no imports
beyond standard library. db.py imports these and provides the logic.
"""
from pathlib import Path

# ─── Schema ──────────────────────────────────────────────────────────
SCHEMA_VERSION = 22
TABLE_LOCAL_BASE = 1000
CONFIG_TABLES = ("statuses", "params", "transition_status")

# ─── Paths ───────────────────────────────────────────────────────────
_HERE = Path(__file__).resolve().parent
_CONFIG = _HERE.parent / "config"
_RUNS = _HERE.parent / "runsdata"
SCHEMA_PATH = _CONFIG / "check.sql"

# ─── Regexes ─────────────────────────────────────────────────────────
import re

_CODE_SPAN_RE = re.compile(r"`([^`]+)`")
_IDENT_RE = re.compile(r"[A-Za-z_]\w*")

# ─── SQL fragments ───────────────────────────────────────────────────
_RESOLVED_SQL = "status IN (SELECT name FROM statuses WHERE resolved = 1)"

# ─── Tokens aggregation ──────────────────────────────────────────────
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
    "     * 86400), 0) AS INT) AS secs "
)

_TOKENS_SELECT = (
    "SELECT COUNT(*) AS runs, "
    "       COALESCE(SUM(in_tokens), 0) AS in_tokens, "
    "       COALESCE(SUM(out_tokens), 0) AS out_tokens, "
    "       COALESCE(SUM(origin_chars), 0) AS origin_chars, "
    "       COALESCE(SUM(origin_lines), 0) AS origin_lines, "
    "       COALESCE(SUM(processed_chars), 0) AS processed_chars, "
    "       COALESCE(SUM(processed_lines), 0) AS processed_lines, "
    "       CAST(COALESCE(SUM((julianday(end_time) - julianday(start_time)) "
    "            * 86400), 0) AS INT) AS secs , "
    "       COUNT(CASE WHEN requests > 0 THEN 1 END) AS successful_runs "
    "FROM llmruns "
)

# ─── Defaults ────────────────────────────────────────────────────────
DEFAULTS: dict[tuple[str, str], int | float | bool | str] = {
    ("check", "max_chars")          : 80_000,
    ("check", "temperature")        : 0.2,
    ("check", "tag_context_chars")  : 20_000,
    ("check", "carry_statuses")     : "rejected,no-action",
    ("check", "carry_similarity")   : 0.80,
    ("check", "suppress_hint")      : True,
    ("check", "extensions")         : ".c,.h",
    ("check", "prompt_lang")        : "ru",
    ("check", "engine")             : "chunk",
    ("check", "rawlog")             : 0,           # 1 = dump raw user prompts to reports/<proj>/rawdata/chunk_N.raw
    ("check", "ddl_allow_drop")     : 1,
    ("fix", "max_source_chars")     : 100_000,
    ("fix", "default_limit")        : 50,
    ("fix", "max_diff_lines")       : 20,
    ("fix", "temperature")          : 0.0,
    ("fix", "verify_targets")       : "test-{project},analyze-{project}",
    ("fix", "verify_on_merge")      : False,
    ("fix", "verify_on_commit")     : True,
    ("fix", "keep_failed_worktree") : "1",
    ("llm", "url")                  : "http://127.0.0.1:1234",
    ("llm", "model_name")           : "",
    ("llm", "api-key")              : "test1",
    ("llm", "retry_rebuild_count")  : "2",
    ("llm", "api_prefix")           : "/v1",
    ("llm", "models_path")          : "/models",
    ("llm", "chat_path")            : "/chat/completions",
    ("llm", "timeout")              : 2400,
    ("llm", "health_timeout")       : 10,
    ("llm", "model_prefer")         : "qwen",
    ("track", "mode")               : "off",
    ("track", "backend")            : "jira",
    ("track", "jira_link")          : "",
    ("track", "jira_project")       : "",
    ("track", "jira_token")         : "",
    ("track", "jira_auth")          : "bearer",
    ("track", "jira_user")          : "",
    ("track", "jira_issuetype")     : "Bug",
    ("track", "jira_api")           : "rest",
    ("track", "jira_dry_run")       : True,
    ("track", "gitea_link")         : "",
    ("track", "gitea_owner")        : "",
    ("track", "gitea_repo")         : "",
    ("track", "gitea_token")        : "",
    ("track", "gitea_labels")       : "",
    ("track", "gitea_dry_run")      : True,
    ("track", "autoupload")         : False,
    ("stats", "count")              : "5",
    ("test", "db")                  : "runsdata/test_check.db",
    ("test", "repo")                : "tests/repo",
    ("test", "out")                 : "tests/reports",
    ("test", "mergearea")           : "tests/mergearea",
    ("test", "projects")            : "tests/projects",
    ("test", "fixtures")            : "tests/fixtures",
    ("test", "journal")             : "tests/artifacts/emulate.jsonl",
    ("test", "track_repo")          : "test-sandbox",
    ("test", "verify_targets")      : "all-{project},run-{project}",
    ("test", "report_fixture")      : "check.md",
    ("test", "classifier_fixture")  : "classifier.json",
    ("test", "stub_host")           : "127.0.0.1",
    ("test", "stub_port")           : 0,
    ("test", "stub_chunk")          : 256,
    ("test", "stub_model")          : "emulated",
    ("ast", "strict")               : False,       # 1 = abort if ALL files fail to parse
    ("ast", "branch")               : "",     # empty = defined from origin/HEAD
    ("ast", "libclang")             : "/opt/homebrew/opt/llvm/lib/libclang.dylib",   # empty  = bundled pip wheel; otherwise dylib path
    ("ast", "logging")              : "1",   # verbose per-function/per-emit lines
    ("doxy", "verify_targets")      : "test-{project}",
    ("doxy", "macro_min_lines")     : 2,
    ("doxy", "engine")              : "ast_libclang",
    ("doxy", "timeout")             : 120,
    ("doxy", "lang")                : "en",
}

MODULES: dict[str, str] = {
    "check"     : "AI review pipeline: chunk size, model, prompt budget",
    "fix"       : "AI fix pipeline: prompt budget, diff limit, default count",
    "db"        : "Database: schema, migrations, queries",
    "llm"       : "LM Studio endpoint and model selection",
    "common"    : "Shared constants, regexes, parser, lock",
    "report"    : "Report header formatting",
    "track"     : "Tracker related params",
    "stats"     : "Common statistics info",
    "test"      : "Self-test machine: isolation paths (templates, {run} substituted)",
    "ast"       : "AST-tree parser",
    "doxy"      : "Automatic doxygen generator"
}

# ─── Statuses ────────────────────────────────────────────────────────
STATUS_ADDED = "added"
STATUS_PROPOSED = "proposed-to-fix"
STATUS_ANALYZE = "analyze-by-dev"
STATUS_FIXED = "fixed"
STATUS_REJECTED = "rejected"
STATUS_FAILED = "failed"
STATUS_STALE = "stale"
STATUS_NO_ACTION = "no-action"
STATUS_SUPPRESSED = "suppressed"
STATUS_MERGED = "merged"
STATUS_LLM_ERROR = "llm-error"

STATUSES_META: dict[str, tuple[str, bool, bool]] = {
    STATUS_ADDED: ("found by ai-review, not triaged yet", False, False),
    STATUS_PROPOSED: ("validated local patch cached, not committed", False, False),
    STATUS_ANALYZE: ("non-local change, needs a human", False, True),
    STATUS_FIXED: ("committed to a fix branch, awaiting merge", False, True),
    STATUS_MERGED: ("patch merged into the base branch", True, True),
    STATUS_REJECTED: ("rejected by a human", True, True),
    STATUS_FAILED: ("LLM/validation/commit failed", True, True),
    STATUS_STALE: ("superseded by a newer project report", True, True),
    STATUS_NO_ACTION: ("classifier verified: not a defect", True, True),
    STATUS_SUPPRESSED: ("matches an earlier rejected/no-action finding", True, True),
    STATUS_LLM_ERROR: ("LLM/network error during classification; rerun ai-fix to retry", False, False),
}

STATUSES = set(STATUSES_META)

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
    "added":
        "Classify: make ai-fix-<project> FIXLIST=<keys>; "
        "or force a patch draft straight away: "
        "make ai-fix-propose-<project> FIXLIST=<keys> "
        "(one-shot propose+commit: ai-fix-propose-commit-<project>)",
    "llm-error":
        "Retry: make ai-fix-<project>  (retries all eligible findings); "
        "retry specific: make ai-fix-<project> FIXLIST=<keys>; "
        "give up: make ai-reject-<project> FIXLIST=<keys>",
}

# ─── Data transfer rules ─────────────────────────────────────────────
DATA_TRANSFER: list[tuple[str, str, str, str, str]] = [
    ("statuses", "terminal,resolved", "name",
     "status policy: terminal/resolved flags are local decisions", "oneway"),
    ("trackers", "enabled", "tracker",
     "which tracker backend is active", "oneway"),
    ("tracker_params", "value", "tracker,param",
     "tracker credentials and endpoint settings", "oneway"),
    ("tracker_labels", "color", "tracker,label_name",
     "label colors may be customized per install", "oneway"),
    ("transition_status", "allowed", "status,actor,new_status",
     "workflow transitions enabled/disabled", "oneway"),
    ("data_transfer", "value,descr,direction,dt", "tname,colname",
     "data transfer policy rules", "oneway"),
    ("ast_strategies", "descr", "name",
     "AST review strategy dictionary", "oneway"),
    ("ast_strategy_params", "descr", "name",
     "AST strategy parameter dictionary", "oneway"),
    ("ast_strategy_values", "value", "strategyname,paramname",
     "per-strategy review policy: kinds, limits, packing", "oneway"),
]

# ─── Prompt levels ───────────────────────────────────────────────────
PROMPT_LEVELS: list[tuple[str, int, str, str]] = [
    ("ru", 1, "Критично", "critical defects: correctness, security, crashes"),
    ("ru", 2, "Важно", "important issues: API design, thread-safety, portability"),
    ("ru", 3, "Мелочи", "minor nits: style, typos, documentation"),
    ("en", 1, "Critical", "critical defects: correctness, security, crashes"),
    ("en", 2, "Important", "important issues: API design, thread-safety, portability"),
    ("en", 3, "Minor", "minor nits: style, typos, documentation"),
]

# ─── Tracker mapping ─────────────────────────────────────────────────
TRACKER_MAP: dict[tuple[str, str], str] = {
    ("jira", STATUS_ADDED): "To Do",
    ("jira", STATUS_PROPOSED): "In Progress",
    ("jira", STATUS_ANALYZE): "In Progress",
    ("jira", STATUS_FIXED): "In Review",
    ("jira", STATUS_MERGED): "Done",
    ("jira", STATUS_REJECTED): "Done",
    ("jira", STATUS_NO_ACTION): "Done",
    ("jira", STATUS_LLM_ERROR): "To Do",
    ("jira", STATUS_STALE): "Done",
    ("jira", STATUS_SUPPRESSED): "Done",
    ("gitea", STATUS_ADDED): "open",
    ("gitea", STATUS_PROPOSED): "open",
    ("gitea", STATUS_ANALYZE): "open",
    ("gitea", STATUS_FIXED): "open",
    ("gitea", STATUS_MERGED): "closed",
    ("gitea", STATUS_REJECTED): "closed",
    ("gitea", STATUS_NO_ACTION): "closed",
    ("gitea", STATUS_LLM_ERROR): "open",
    ("gitea", STATUS_STALE): "closed",
    ("gitea", STATUS_SUPPRESSED): "closed",
}

TRACKERS_META: dict[str, str] = {
    "jira": "Atlassian Jira Cloud / Server (REST or json-server mock)",
    "gitea": "Gitea self-hosted: issues, labels, milestones, boards",
}

TRACKER_PARAMS: dict[tuple[str, str], tuple[str, str]] = {
    ("jira", "issuetype"): ("Bug", "Jira issue type name"),
    ("jira", "api"): ("rest", "rest | plain (json-server)"),
    ("jira", "auth"): ("bearer", "bearer | basic"),
    ("gitea", "labels"): ("", "extra label names, comma-sep"),
    ("gitea", "milestone"): ("auto-fix", "milestone title; '' = none"),
    ("gitea", "board_template"): ("basic_kanban", "basic_kanban|bug_triage|none"),
}

_LABEL_SPEC: dict[str, tuple[str, str]] = {
    "ai-checker": ("1d76db", "created by ai-checker integration"),
    "Критично": ("b60205", "ai-checker section: critical"),
    "Важно": ("d93f0b", "ai-checker section: important"),
    "Мелочи": ("fbca04", "ai-checker section: minor"),
    "ai-accepted": ("0e8a16", "human confirmed: defect, fix wanted"),
    "ai-rejected": ("535353", "human declined: not a defect / won't fix"),
}

TRACKER_LABELS: dict[tuple[str, str], tuple[str, str]] = {
    (t, name): spec for t in TRACKERS_META for name, spec in _LABEL_SPEC.items()
}

TRACKER_MILESTONES: dict[tuple[str, str], str] = {
    ("gitea", "auto-fix"): "ai-checker auto-fix pipeline",
}

# ─── Prompt files ────────────────────────────────────────────────────
PROMPT_FILES_META: dict[tuple[str, str], tuple[str, str]] = {
    ("check", "ru")             : ("prompt_check.ru", "ai-check system prompt"),
    ("check", "en")             : ("prompt_check.en", "ai-check system prompt"),
    ("check_suppress", "ru")    : ("prompt_check_suppress.ru", "suppression hint template"),
    ("check_suppress", "en")    : ("prompt_check_suppress.en", "suppression hint template"),
    ("ast",   "ru")             : ("ast/user.ru",   "ast engine: user-message wrapper"),
    ("ast",   "en")             : ("ast/user.en",   "ast engine: user-message wrapper"),
    ("chunk", "ru")             : ("chunk/user.ru", "chunk engine: user-message wrapper"),
    ("chunk", "en")             : ("chunk/user.en", "chunk engine: user-message wrapper"),
}

# ─── Project structure ───────────────────────────────────────────────
PROJ_MODULE_DEFAULT = "."

FILE_TYPE_MAP: dict[str, str] = {
    ".c": "source", ".cpp": "source", ".cc": "source", ".cxx": "source",
    ".h": "include", ".hpp": "include", ".hxx": "include", ".inl": "include",
    ".mk": "make",
}

FILE_TYPE_NAMES: dict[str, str] = {
    "Makefile": "make", "makefile": "make", "GNUmakefile": "make",
    "Makefile.common": "make",
}

PROJ_FILE_TYPES: dict[str, str] = {
    "source": "C/C++ implementation files",
    "include": "Header files (declarations, macros, inline)",
    "make": "Makefiles and make fragments (build description)",
}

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

# ─── Test cases ──────────────────────────────────────────────────────
TESTCASES_META: dict[int, tuple[str, str, str, int]] = {
    1: ("simulation", "testprj1",
        "happy path: adopt -> classify -> commit -> merge", 1),
    2: ("refusal", "testprj2",
        "classifier refuses: no-action closes ticket, needs-review stays open", 0),
}

TESTREPLIES_META = {
    1: ("simulation", 1, "ai-check-{name}", "review + autoupload tickets"),
    2: ("simulation", 2, "ai-fix-{name}", "classify"),
    3: ("simulation", 3, "ai-fix-commit-{name}", "commit cached proposals"),
    4: ("simulation", 4, "ai-merge-{name}", "merge into sandbox master"),
    5: ("refusal", 1, "ai-check-{name}", "review + autoupload tickets"),
    6: ("refusal", 2, "ai-fix-{name}", "classify refuses both findings"),
}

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
    (2, 5, 1, "remote count = 2", "check autoupload created live tickets"),
    (2, 5, 2, "status 1/1 = added", "ingested, not triaged"),
    (2, 5, 3, "status 1/2 = added", "ingested, not triaged"),
    (2, 6, 1, "status 1/1 = no-action", "not-a-defect verdict"),
    (2, 6, 2, "status 1/2 = analyze-by-dev", "non-local verdict"),
    (2, 6, 3, "remote status 1/1 = closed", "no-action decision closes ticket"),
    (2, 6, 4, "remote status 1/2 = open", "needs-review keeps ticket open"),
    (2, 6, 5, "calls classify = 2", "one stub call per finding"),
]
