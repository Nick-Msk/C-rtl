"""Сид таблицы data_transfer — политика переноса конфигурации
(что копируется между БД при ai-config-save/restore).
Данные живут здесь, не в conf.

Полика здесь НЕ такая, как у остальных сидов: ВСЕ колонки, включая
descr, — DB-owned. Правило изменено в БД — ресид его не трогает.
Цена: правка описания в коде не долетит до существующих БД."""
from __future__ import annotations

import sqlite3
from datetime import datetime

# (tname, colname, value, descr, direction)
DATA_TRANSFER: list[tuple[str, str, str, str, str]] = [
    ("statuses",            "terminal,resolved",          "name",
     "status policy: terminal/resolved flags are local decisions", "oneway"),
    ("trackers",            "enabled",                    "tracker",
     "which tracker backend is active", "oneway"),
    ("tracker_params",      "value",                      "tracker,param",
     "tracker credentials and endpoint settings", "oneway"),
    ("tracker_labels",      "color",                      "tracker,label_name",
     "label colors may be customized per install", "oneway"),
    ("transition_status",   "allowed",                    "status,actor,new_status",
     "workflow transitions enabled/disabled", "oneway"),
    ("data_transfer",       "value,descr,direction,dt",   "tname,colname",
     "data transfer policy rules", "oneway"),
    ("ast_strategies",      "descr",                      "name",
     "AST review strategy dictionary", "oneway"),
    ("ast_strategy_params", "descr",                      "name",
     "AST strategy parameter dictionary", "oneway"),
    ("ast_strategy_values", "value",                      "strategyname,paramname",
     "per-strategy review policy: kinds, limits, packing", "oneway"),
]


def seed(con: sqlite3.Connection) -> None:
    """INSERT OR IGNORE: строка появляется один раз, дальше живёт
    своей жизнью. Это осознанно: политика переноса — настройка
    инсталляции, а не производная кода."""
    now = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    for tname, colname, value, descr, direction in DATA_TRANSFER:
        con.execute(
            "INSERT OR IGNORE INTO data_transfer "
            "(tname, colname, value, descr, direction, dt) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (tname, colname, value, descr, direction, now))
        