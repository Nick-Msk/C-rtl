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


# ─── Actors ────────────────────────────────────────────────────────
ACT_CLASSIFY = "classify"
ACT_COMMIT   = "commit"
ACT_PROPOSE  = "propose"
ACT_MERGE    = "merge"
ACT_REJECT   = "reject"
ACT_CARRY    = "carry"
ACT_STALE    = "stale"
ACT_DECIDE   = "decide"
