"""Configuration data for ai-checker DB.
Pure data: constants, dictionaries, metadata. No functions, no imports
beyond standard library. db.py imports these and provides the logic.
"""

# ─── Schema ──────────────────────────────────────────────────────────
import re

SCHEMA_VERSION = 23
TABLE_LOCAL_BASE = 1000
CONFIG_TABLES = ("statuses", "params", "transition_status")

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
