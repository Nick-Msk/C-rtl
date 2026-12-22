"""Status state machine: actors + legal transitions.

DDL lives in config/check.sql (actors, transition_status). This module
owns the reference DATA and the queries deriving eligibility / moves.
No CREATE TABLE here. `actor` = a concrete operation, not a command
alias. ai-check is the ORIGIN (inserts 'added'), so it has no actor.
"""
from __future__ import annotations

import sqlite3
import sys

import gitutil

from . import base as db
from . import conf as db_conf

ACT_CLASSIFY = "classify"
ACT_COMMIT   = "commit"
ACT_PROPOSE  = "propose"
ACT_MERGE    = "merge"
ACT_REJECT   = "reject"
ACT_CARRY    = "carry"
ACT_STALE    = "stale"
ACT_DECIDE   = "decide"


# name -> descr (какой python-метод / шаг это делает)
ACTORS: dict[str, str] = {
    ACT_CLASSIFY: "fix.py _classify_with_llm: dry-run классификация находки",
    ACT_COMMIT:   "fix.py _apply_or_report --apply: коммит кэшированного патча",
    ACT_PROPOSE:  "fix.py --propose: форс-патч поверх отказа классификатора",
    ACT_MERGE:    "db.mark_merged / ai-merge: влитие fixed-ветки",
    ACT_REJECT:   "decide.py / ai-reject: человек отклоняет находку",
    ACT_CARRY:    "db.carry_decisions: подавление повтора прошлого решения",
    ACT_STALE:    "db.close_period: вытеснение более свежим отчётом",
    ACT_DECIDE:   "decide by developer"
}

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

DECIDE_ACTOR = {
    db_conf.STATUS_REJECTED:  ACT_REJECT,
    db_conf.STATUS_NO_ACTION: ACT_DECIDE,
    db_conf.STATUS_ADDED:     ACT_DECIDE,
}

def seed(con: sqlite3.Connection) -> None:
    """descr — code-owned (refreshed). allowed — DB-owned (never reset)."""
    for name, descr in ACTORS.items():
        con.execute(
            "INSERT INTO actors (name, descr) VALUES (?, ?) "
            "ON CONFLICT(name) DO UPDATE SET descr = excluded.descr",
            (name, descr))
    for src, actor, dst, descr in TRANSITIONS:
        con.execute(
            "INSERT INTO transition_status (status, actor, new_status, descr) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(status, actor, new_status) "
            "DO UPDATE SET descr = excluded.descr",   # allowed не трогаем
            (src, actor, dst, descr))
    seed_llm_error(con)
    

def fix_actor(args) -> str:
    """Какой actor открывает пайплайн для данного вызова fix.py."""
    if getattr(args, "propose", False):
        return ACT_PROPOSE
    if args.apply:
        return ACT_COMMIT
    return ACT_CLASSIFY


def eligible_statuses(actor: str) -> frozenset[str]:
    with db.connect() as con:
        rows = con.execute(
            "SELECT DISTINCT status FROM transition_status "
            "WHERE actor = ? AND allowed = 'y'", (actor,)).fetchall()
    return frozenset(r["status"] for r in rows)


def report_statuses(report_path) -> dict[tuple[int, int], str]:
    rel = db._rel(report_path)
    with db.connect() as con:
        rows = con.execute(
            "SELECT chunk_id, local_id, status FROM issue "
            "WHERE report_id = (SELECT id FROM report WHERE path = ?)",
            (rel,)).fetchall()
    return {(r["chunk_id"], r["local_id"]): r["status"] for r in rows}

def can_transition_con(con, src: str, actor: str, dst: str) -> bool:
    """Connection-local: для писателей, уже держащих транзакцию.
    Не открывает новое соединение (без вложенности/локов)."""
    
    return con.execute(
        "SELECT 1 FROM transition_status "
        "WHERE status=? AND actor=? AND new_status=? AND allowed='y'",
        (src, actor, dst)).fetchone() is not None


def can_transition(src: str, actor: str, dst: str) -> bool:
    with db.connect() as con:
        return can_transition_con(con, src, actor, dst)


def transition(report_path, finding, actor: str, new_status: str, **kw) -> bool:
    """Валидированный писатель одной находки: get_status -> can_transition
    -> update. Соединения последовательные (flock исключает гонки).
    Для массовых писателей используй гейт / WHERE-подзапрос, не это."""

    cur = db.get_status(report_path, finding) or db.STATUS_ADDED
    if not can_transition(cur, actor, new_status):
        print(f"  warn: illegal transition {cur} -[{actor}]-> {new_status} "
              f"({db.finding_key_str(finding)}); write skipped",
              file=sys.stderr)
        return False
    return db.update_issue_status(report_path, finding, new_status, **kw)


def decide(con, runid: int, chunk: int, local: int,
           new_status: str, reason: str = "") -> tuple[bool, str]:
    """Валидированный UPDATE по ключу на соединении вызывающего.
    Возвращает (ok, message). reason пустой -> не трогаем прежний."""
    
    actor = DECIDE_ACTOR.get(new_status)
    if actor is None:
        return False, f"no actor for target {new_status!r}"
    row = con.execute(
        "SELECT i.status, i.fix_branch, r.module "
        "FROM issue i JOIN report r ON r.id = i.report_id "
        "WHERE i.runid=? AND i.chunk_id=? AND i.local_id=?",
        (runid, chunk, local)).fetchone()
    if row is None:
        return False, "not found"
    cur = row["status"]
    if not can_transition_con(con, cur, actor, new_status):
        return False, f"illegal transition {cur} -[{actor}]-> {new_status}"

    br = row["fix_branch"]
    if cur == db.STATUS_FIXED:
        wt = gitutil.fix_worktree_path(row["module"], runid, chunk, local)
        gitutil.remove_fix_worktree(wt)
        if br:
            gitutil.delete_branch(br, force=True)

    con.execute(
        "UPDATE issue SET status=?, dt=?, "
        "  reason=COALESCE(NULLIF(?,''), reason), "
        "  fix_branch=NULL, fix_commit=NULL, fix_subject=NULL "
        "WHERE runid=? AND chunk_id=? AND local_id=?",
        (new_status, db._now_iso(), reason, runid, chunk, local))
    return True, f"{cur} -> {new_status}"

def all_actors() -> list[dict]:
    """Actors with their descr and how many transitions are enabled."""
    with db.connect() as con:
        rows = con.execute(
            "SELECT a.name, a.descr, "
            "  SUM(CASE WHEN t.allowed = 'y' THEN 1 ELSE 0 END) AS enabled, "
            "  COUNT(t.status) AS total "
            "FROM actors a LEFT JOIN transition_status t ON t.actor = a.name "
            "GROUP BY a.name ORDER BY a.name").fetchall()
    return [dict(r) for r in rows]


def all_transitions(actor: str | None = None, status: str | None = None,
                    enabled_only: bool = False) -> list[dict]:
    """transition_status rows for ai-config, newest policy first-hand.
    `allowed` is DB-owned: seed() refreshes descr but never resets it."""
    q = ("SELECT t.status, t.actor, t.new_status, t.allowed, t.descr "
         "FROM transition_status t WHERE 1=1 ")
    params: list = []
    if actor:
        q += "AND t.actor = ? "
        params.append(actor)
    if status:
        q += "AND t.status = ? "
        params.append(status)
    if enabled_only:
        q += "AND t.allowed = 'y' "
    q += "ORDER BY t.actor, t.status, t.new_status"
    with db.connect() as con:
        return [dict(r) for r in con.execute(q, params)]


def set_allowed(status: str, actor: str, new_status: str,
                allowed: bool) -> bool:
    """Flip ONE transition. False if no such row (typo in the key)."""
    with db.connect() as con:
        cur = con.execute(
            "UPDATE transition_status SET allowed = ? "
            "WHERE status = ? AND actor = ? AND new_status = ?",
            ("y" if allowed else "n", status, actor, new_status))
    return cur.rowcount > 0


def set_actor_allowed(actor: str, allowed: bool) -> int:
    """Flip EVERY transition of an actor — the blunt test switch.
    Returns rows touched (0 = unknown actor)."""
    with db.connect() as con:
        cur = con.execute(
            "UPDATE transition_status SET allowed = ? WHERE actor = ?",
            ("y" if allowed else "n", actor))
    return cur.rowcount


def reset_allowed() -> int:
    """Restore every transition to 'y' after a debugging session."""
    with db.connect() as con:
        cur = con.execute(
            "UPDATE transition_status SET allowed = 'y' WHERE allowed = 'n'")
    return cur.rowcount


def seed_llm_error(con: sqlite3.Connection) -> None:
    """Idempotent INSERT of llm-error transitions with allowed='y'
    (default in check.sql). 'allowed' is DB-owned; we never overwrite."""
    for src, actor, dst, descr in TRANSITIONS:
        if dst == "llm-error" or src == "llm-error":
            con.execute(
                "INSERT OR IGNORE INTO transition_status "
                "(status, actor, new_status, descr) VALUES (?, ?, ?, ?)",
                (src, actor, dst, descr))
            