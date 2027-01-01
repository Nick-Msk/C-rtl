"""Status state machine: legal transitions.

DDL lives in config/check.sql (actors, transition_status). This module
owns the reference DATA and the queries deriving eligibility / moves.
No CREATE TABLE here. `actor` = a concrete operation, not a command
alias. ai-check is the ORIGIN (inserts 'added'), so it has no actor.
"""
from __future__ import annotations

import sys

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
    rows = db.current().con.execute(
        "SELECT m.chunk_id, m.local_id, i.status FROM issue i "
        "JOIN fixlist_mapping m ON m.id = i.id "
        "WHERE i.report_id = (SELECT id FROM report WHERE path = ?)",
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


def decide(con, issue_id: int, new_status: str,
           reason: str = "") -> tuple[bool, str]:
    """Валидированный UPDATE по ИДЕНТИЧНОСТИ на соединении вызывающего.
    Git-артефакты — забота вызывающего: машина состояний не знает
    про ворктри (и не тянет gitutil в цикл импортов)."""
    actor = DECIDE_ACTOR.get(new_status)
    if actor is None:
        return False, f"no actor for target {new_status!r}"
    row = con.execute("SELECT status FROM issue WHERE id = ?",
                      (issue_id,)).fetchone()
    if row is None:
        return False, "not found"
    cur = row["status"]
    if not can_transition_con(con, cur, actor, new_status):
        return False, f"illegal transition {cur} -[{actor}]-> {new_status}"
    con.execute(
        "UPDATE issue SET status=?, dt=?, "
        "  reason=COALESCE(NULLIF(?,''), reason), "
        "  fix_branch=NULL, fix_commit=NULL, fix_subject=NULL "
        "WHERE id=?",
        (new_status, db._now_iso(), reason, issue_id))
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
            