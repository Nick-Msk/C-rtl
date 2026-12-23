"""Сид стратегии 'standard': ast_strategies + ast_strategy_params +
ast_strategy_values. Родители раньше детей (FK у values на обе).

INSERT OR IGNORE: value — выбор проекта (в data_transfer он помечен
DB-owned), код его не перезатирает."""
from __future__ import annotations

import sqlite3

STRATEGY = "standard"
STRATEGY_DESCR = "one object per request, no packing"

# name -> descr
PARAMS: dict[str, str] = {
    "review_kinds":    "object kinds that get their own LLM request",
    "macro_min_lines": "min extent lines for a macro (functions always sent)",
    "packtype":        "unit | chunk",
    "unitmaxsize":     "hard cap on context+payload of ONE unit",
    "loadexternal":    "1 = put libc/brew declarations into slice context",
}

VALUES: dict[str, str] = {
    "review_kinds":    "fn,macro,struct,union",
    "macro_min_lines": "3",
    "packtype":        "unit",
    "unitmaxsize":     "25000",
    "loadexternal":    "1",
}


def defaults_seed(con: sqlite3.Connection) -> None:
    con.execute(
        "INSERT OR IGNORE INTO ast_strategies (name, descr) VALUES (?, ?)",
        (STRATEGY, STRATEGY_DESCR))
    for name, descr in PARAMS.items():
        con.execute("INSERT OR IGNORE INTO ast_strategy_params (name, descr) "
                    "VALUES (?, ?)", (name, descr))
    for param, val in VALUES.items():
        con.execute(
            "INSERT OR IGNORE INTO ast_strategy_values "
            "(strategyname, paramname, value) VALUES (?, ?, ?)",
            (STRATEGY, param, val))
        