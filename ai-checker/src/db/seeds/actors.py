"""Сид таблицы actors. Данные живут здесь, не в transition_status."""
from __future__ import annotations

import sqlite3

from ..conf import (
    ACT_CARRY,
    ACT_CLASSIFY,
    ACT_COMMIT,
    ACT_DECIDE,
    ACT_MERGE,
    ACT_PROPOSE,
    ACT_REJECT,
    ACT_STALE,
)

# name -> descr (какой python-метод / шаг это делает)
ACTORS: dict[str, str] = {
    ACT_CLASSIFY: "fix.py _classify_with_llm: dry-run классификация находки",
    ACT_COMMIT:   "fix.py _apply_or_report --apply: коммит кэшированного патча",
    ACT_PROPOSE:  "fix.py --propose: форс-патч поверх отказа классификатора",
    ACT_MERGE:    "db.mark_merged / ai-merge: влитие fixed-ветки",
    ACT_REJECT:   "decide.py / ai-reject: человек отклоняет находку",
    ACT_CARRY:    "db.carry_decisions: подавление повтора прошлого решения",
    ACT_STALE:    "db.close_period: вытеснение более свежим отчётом",
    ACT_DECIDE:   "decide by developer",
}


def seed(con: sqlite3.Connection) -> None:
    """actors. descr code-owned (обновляется каждый сид)."""
    for name, descr in ACTORS.items():
        con.execute(
            "INSERT INTO actors (name, descr) VALUES (?, ?) "
            "ON CONFLICT(name) DO UPDATE SET descr = excluded.descr",
            (name, descr))
        