"""Status state machine: legal transitions.

DDL lives in config/check.sql (actors, transition_status). This module
owns the reference DATA and the queries deriving eligibility / moves.
No CREATE TABLE here. `actor` = a concrete operation, not a command
alias. ai-check is the ORIGIN (inserts 'added'), so it has no actor.
"""
from __future__ import annotations

import sys

import gitutil

from . import base as db
from . import conf as db_conf
from .conf import (
    ACT_CLASSIFY,
    ACT_COMMIT,
    ACT_DECIDE,
    ACT_PROPOSE,
    ACT_REJECT,
)

DECIDE_ACTOR = {
    db_conf.STATUS_REJECTED:  ACT_REJECT,
    db_conf.STATUS_NO_ACTION: ACT_DECIDE,
    db_conf.STATUS_ADDED:     ACT_DECIDE,
}
    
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


def report_statuses(report_key: str) -> dict[tuple[int, int], str]:
    """Ключ отчёта, не путь: конвертация на границе уже сделана."""
    rows = db.current().con.execute(
        "SELECT chunk_id, local_id, status FROM issue "
        "WHERE report_id = (SELECT id FROM report WHERE path = ?)",
        (report_key,)).fetchall()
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


def transition(report_key: str, 
               finding, actor: str, 
               new_status: 
               str, 
               **kw) -> bool:
    """Валидированный писатель одной находки: get_status -> can_transition
    -> update. Соединения последовательные (flock исключает гонки).
    Для массовых писателей используй гейт / WHERE-подзапрос, не это."""

    cur = db.get_status(report_key, finding) or db.STATUS_ADDED
    if not can_transition(cur, actor, new_status):
        print(f"  warn: illegal transition {cur} -[{actor}]-> {new_status} "
              f"({db.finding_key_str(finding)}); write skipped",
              file=sys.stderr)
        return False
    return db.update_issue_status(report_key, finding, new_status, **kw)


def decide(con, runid: int, 
           chunk: int, 
           local: int,
           new_status: str, 
           reason: str = "") -> tuple[bool, str]:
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
            