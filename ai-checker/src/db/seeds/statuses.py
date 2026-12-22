"""Сид таблицы statuses. Данные живут здесь, не в conf.
Константы STATUS_* — рантайм, остаются в conf и импортируются сюда."""
from __future__ import annotations

import sqlite3

from ..conf import (
    STATUS_ADDED,
    STATUS_ANALYZE,
    STATUS_FAILED,
    STATUS_FIXED,
    STATUS_LLM_ERROR,
    STATUS_MERGED,
    STATUS_NO_ACTION,
    STATUS_PROPOSED,
    STATUS_REJECTED,
    STATUS_STALE,
    STATUS_SUPPRESSED,
)

# ─── Данные (перенесено из conf) ─────────────────────────────────
# name -> (descr, terminal, resolved)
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

STATUS_PROPOSALS: dict[str, str] = {
    STATUS_ANALYZE:
        "Draft a fix anyway: make ai-fix-propose-<project> FIXLIST=<keys> "
        "(propose overrides the needs_review verdict); one-shot "
        "propose+commit: make ai-fix-propose-commit-<project> FIXLIST=<keys>",
    STATUS_NO_ACTION:
        "Override the not-a-defect verdict: make ai-fix-propose-<project> "
        "FIXLIST=<keys> (or ai-fix-propose-commit-<project> for "
        "propose+commit)",
    STATUS_PROPOSED:
        "Proposal ready: make ai-fix-commit-<project> FIXLIST=<keys>",
    STATUS_FAILED:
        "Fresh LLM pass: make ai-fix-<project> FIXLIST=<keys> "
        "AI_FIX_REFETCH=1; a cached proposal, if any, can be committed "
        "directly: make ai-fix-commit-<project> FIXLIST=<keys>",
    STATUS_FIXED:
        "Merge: make ai-merge-<project>; inspect: git show <commit>; "
        "drop: git branch -D <branch>",
    STATUS_REJECTED:
        "Reopen: make ai-reopen-<project> FIXLIST=<keys>",
    STATUS_ADDED:
        "Classify: make ai-fix-<project> FIXLIST=<keys>; "
        "or force a patch draft straight away: "
        "make ai-fix-propose-<project> FIXLIST=<keys> "
        "(one-shot propose+commit: ai-fix-propose-commit-<project>)",
    STATUS_LLM_ERROR:
        "Retry: make ai-fix-<project> (retries all eligible findings); "
        "retry specific: make ai-fix-<project> FIXLIST=<keys>; "
        "give up: make ai-reject-<project> FIXLIST=<keys>",
}


def seed(con: sqlite3.Connection) -> None:
    """statuses. descr code-owned (обновляется); terminal и resolved —
    DB-owned (сохраняются: пользователь может менять политику, сид не
    должен её затирать)."""
    for name, (descr, terminal, resolved) in STATUSES_META.items():
        con.execute(
            "INSERT INTO statuses (name, descr, terminal, resolved) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(name) DO UPDATE SET descr = excluded.descr",
            (name, descr, int(terminal), int(resolved)))
    for st, text in STATUS_PROPOSALS.items():
        con.execute("UPDATE statuses SET proposals = ? WHERE name = ?",
                    (text, st))
        