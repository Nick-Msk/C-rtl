"""Seed appmodules — справочник модулей инструмента (check, fix, db, ...).
Не путать с модулями проекта (projmodules)."""
from __future__ import annotations

import sqlite3
from datetime import datetime

APPMODULES: dict[str, str] = {
    "check": "AI review pipeline: chunk size, model, prompt budget",
    "fix": "AI fix pipeline: prompt budget, diff limit, default count",
    "db": "Database: schema, migrations, queries",
    "llm": "LM Studio endpoint and model selection",
    "common": "Shared constants, regexes, parser, lock",
    "report": "Report header formatting",
    "track": "Tracker related params",
    "stats": "Common statistics info",
    "test": "Self-test machine: isolation paths (templates, {run} substituted)",
    "ast": "AST-tree parser",
    "doxy": "Automatic doxygen generator",
}


def seed(con: sqlite3.Connection) -> None:
    _now = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    for name, descr in APPMODULES.items():
        con.execute(
            "INSERT OR IGNORE INTO appmodules (name, descr) VALUES (?, ?)",
            (name, descr))