"""Сид таблицы transition_status (матрица переходов).
Данные живут здесь, не в машине состояний."""

from __future__ import annotations

import sqlite3

import db_conf

from ..conf import (
    ACT_CARRY,
    ACT_CLASSIFY,
    ACT_COMMIT,
    ACT_DECIDE,
    ACT_MERGE,
    ACT_PROPOSE,
    ACT_REJECT,
    ACT_STALE,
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

# (source, actor, target, descr) — descr поясняет суть перехода человеку
TRANSITIONS: list[tuple[str, str, str, str]] = [
    # classify (dry-run)
    (db_conf.STATUS_ADDED,       ACT_CLASSIFY,   db_conf.STATUS_PROPOSED,     "validated local patch cached"),
    (db_conf.STATUS_ADDED,       ACT_CLASSIFY,   db_conf.STATUS_ANALYZE,      "real defect, non-local fix"),
    (db_conf.STATUS_ADDED,       ACT_CLASSIFY,   db_conf.STATUS_NO_ACTION,    "verified not a defect"),
    (db_conf.STATUS_ADDED,       ACT_CLASSIFY,   db_conf.STATUS_FAILED,       "LLM/validation error"),
    (db_conf.STATUS_PROPOSED,    ACT_CLASSIFY,   db_conf.STATUS_PROPOSED,     "re-validated cached proposal"),
    (db_conf.STATUS_PROPOSED,    ACT_CLASSIFY,   db_conf.STATUS_ANALYZE,      "refetch -> non-local"),
    (db_conf.STATUS_PROPOSED,    ACT_CLASSIFY,   db_conf.STATUS_NO_ACTION,    "refetch -> not a defect"),
    (db_conf.STATUS_PROPOSED,    ACT_CLASSIFY,   db_conf.STATUS_FAILED,       "cached proposal went stale"),
    (db_conf.STATUS_FAILED,      ACT_CLASSIFY,   db_conf.STATUS_PROPOSED,     "retry after a transient failure"),
    (db_conf.STATUS_FAILED,      ACT_CLASSIFY,   db_conf.STATUS_NO_ACTION,    "retry after a transient failure"),
    (db_conf.STATUS_FAILED,      ACT_CLASSIFY,   db_conf.STATUS_ANALYZE,      "retry after a transient failure"),
    # commit (apply)
    (db_conf.STATUS_PROPOSED,    ACT_COMMIT,     db_conf.STATUS_FIXED,        "successful commit of a proposal"),
    (db_conf.STATUS_PROPOSED,    ACT_COMMIT,     db_conf.STATUS_FAILED,       "commit failed"),
    (db_conf.STATUS_FAILED,      ACT_COMMIT,     db_conf.STATUS_FIXED,        "retry commit of a cached proposal after a transient verify failure"),
    (db_conf.STATUS_FAILED,      ACT_COMMIT,     db_conf.STATUS_FAILED,       "retry commit failed again"),
    # propose (force over refusal) — FIXED достигается шагом commit, не тут
    (db_conf.STATUS_ANALYZE,     ACT_PROPOSE,    db_conf.STATUS_PROPOSED,     "forced patch for a non-local finding"),
    (db_conf.STATUS_ANALYZE,     ACT_PROPOSE,    db_conf.STATUS_FAILED,       "forced proposal failed validation"),
    (db_conf.STATUS_NO_ACTION,   ACT_PROPOSE,    db_conf.STATUS_PROPOSED,     "forced patch for a not-a-defect finding"),
    (db_conf.STATUS_NO_ACTION,   ACT_PROPOSE,    db_conf.STATUS_FAILED,       "forced proposal failed validation"),
    (db_conf.STATUS_FAILED,      ACT_PROPOSE,    db_conf.STATUS_PROPOSED,     "forced failed to reanalyze"),
    # NEW: propose mode can confirm no_action/needs_review after refetch
    (db_conf.STATUS_FAILED,      ACT_PROPOSE,    db_conf.STATUS_NO_ACTION,     "propose confirmed not a defect"),
    (db_conf.STATUS_FAILED,      ACT_PROPOSE,    db_conf.STATUS_ANALYZE,       "propose confirmed non-local defect"),
    (db_conf.STATUS_ANALYZE,     ACT_PROPOSE,    db_conf.STATUS_NO_ACTION,     "propose refetch confirmed not a defect"),
    # propose straight from added: the user insists on a patch draft
    # without paying for a classify pass that may refuse
    (db_conf.STATUS_ADDED,     ACT_PROPOSE,  db_conf.STATUS_PROPOSED,
     "forced patch without prior classify"),
    (db_conf.STATUS_ADDED,     ACT_PROPOSE,  db_conf.STATUS_FAILED,
     "forced proposal failed validation"),
    (db_conf.STATUS_ADDED,     ACT_PROPOSE,  db_conf.STATUS_NO_ACTION,
     "propose confirmed not a defect"),
    (db_conf.STATUS_ADDED,     ACT_PROPOSE,  db_conf.STATUS_ANALYZE,
     "propose confirmed non-local defect"),
    # merge
    (db_conf.STATUS_FIXED, ACT_MERGE,            db_conf.STATUS_MERGED,       "patch merged into base"),
    # reject (origin-agnostic)
    (db_conf.STATUS_ADDED,       ACT_REJECT,     db_conf.STATUS_REJECTED,     "human rejected"),
    (db_conf.STATUS_PROPOSED,    ACT_REJECT,     db_conf.STATUS_REJECTED,     "human rejected the proposal"),
    (db_conf.STATUS_ANALYZE,     ACT_REJECT,     db_conf.STATUS_REJECTED,     "human rejected"),
    (db_conf.STATUS_FIXED,       ACT_REJECT,     db_conf.STATUS_REJECTED,     "human rejected the committed patch"),
    (db_conf.STATUS_NO_ACTION,   ACT_REJECT,     db_conf.STATUS_REJECTED,     "human rejected"),
    (db_conf.STATUS_FAILED,      ACT_REJECT,     db_conf.STATUS_REJECTED,     "human closed a failed finding"),
    # carry / stale
    (db_conf.STATUS_ADDED,       ACT_CARRY,      db_conf.STATUS_SUPPRESSED,   "matches an earlier rejected/no-action"),
    (db_conf.STATUS_ADDED,       ACT_STALE,      db_conf.STATUS_STALE,        "superseded by newer report"),
    (db_conf.STATUS_PROPOSED,    ACT_STALE,      db_conf.STATUS_STALE,        "superseded by newer report"),
    # decide
    (db_conf.STATUS_ADDED,       ACT_DECIDE,     db_conf.STATUS_NO_ACTION,    "human: not a defect"),
    (db_conf.STATUS_PROPOSED,    ACT_DECIDE,     db_conf.STATUS_NO_ACTION,    "human: not a defect"),
    (db_conf.STATUS_ANALYZE,     ACT_DECIDE,     db_conf.STATUS_NO_ACTION,    "human: not a defect"),
    (db_conf.STATUS_FAILED,      ACT_DECIDE,     db_conf.STATUS_NO_ACTION,    "human: not a defect"),
    (db_conf.STATUS_REJECTED,    ACT_DECIDE,     db_conf.STATUS_ADDED,        "human reopen"),
    (db_conf.STATUS_NO_ACTION,   ACT_DECIDE,     db_conf.STATUS_ADDED,        "human reopen"),
    (db_conf.STATUS_STALE,       ACT_DECIDE,     db_conf.STATUS_ADDED,        "human reopen"),
    (db_conf.STATUS_SUPPRESSED,  ACT_DECIDE,     db_conf.STATUS_ADDED,        "human reopen"),
    (db_conf.STATUS_FAILED,      ACT_DECIDE,     db_conf.STATUS_ADDED,        "human reopen"),
    # — classify LLM error (net, 5xx, timeout) —
    (db_conf.STATUS_ADDED,       ACT_CLASSIFY,   db_conf.STATUS_LLM_ERROR,    "LLM/network unavailable on first pass"),
    (db_conf.STATUS_PROPOSED,    ACT_CLASSIFY,   db_conf.STATUS_LLM_ERROR,    "cached proposal re-validated, LLM unavailable"),
    (db_conf.STATUS_LLM_ERROR,   ACT_CLASSIFY,   db_conf.STATUS_PROPOSED,     "retry succeeded: local proposal cached"),
    (db_conf.STATUS_LLM_ERROR,   ACT_CLASSIFY,   db_conf.STATUS_ANALYZE,      "retry succeeded: non-local defect"),
    (db_conf.STATUS_LLM_ERROR,   ACT_CLASSIFY,   db_conf.STATUS_NO_ACTION,    "retry succeeded: not a defect"),
    (db_conf.STATUS_LLM_ERROR,   ACT_CLASSIFY,   db_conf.STATUS_LLM_ERROR,    "retry failed again: still unavailable"),
    (db_conf.STATUS_LLM_ERROR,   ACT_CLASSIFY,   db_conf.STATUS_FAILED,       "retry gave up: permanent LLM error"),
]


def seed(con: sqlite3.Connection) -> None:
    """transition_status. descr code-owned (обновляется);
    allowed DB-owned (никогда не сбрасывается)."""

    for src, actor, dst, descr in TRANSITIONS:
        con.execute(
            "INSERT INTO transition_status (status, actor, new_status, descr) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(status, actor, new_status) "
            "DO UPDATE SET descr = excluded.descr",   # allowed не трогаем
            (src, actor, dst, descr))
    seed_llm_error(con)


def seed_llm_error(con: sqlite3.Connection) -> None:
    """Идемпотентный доводчик переходов через/в llm-error."""
    
    for src, actor, dst, descr in TRANSITIONS:
        if dst == STATUS_LLM_ERROR or src == STATUS_LLM_ERROR:
            con.execute(
                "INSERT OR IGNORE INTO transition_status "
                "(status, actor, new_status, descr) VALUES (?, ?, ?, ?)",
                (src, actor, dst, descr))
            