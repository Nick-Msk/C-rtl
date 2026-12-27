"""Сиды категорий анализа: check_categories, check_engine_caches,
и слепок в check_projcategories. Данные живут здесь, не в conf."""
from __future__ import annotations

import sqlite3

from common import _now

"""Сиды категорий анализа: check_categories, check_engine_caches,
и слепок в check_projcategories. Данные живут здесь, не в conf.

descr — канонический текст на EN. Переводы живут в i18n
(tablename='check_categories', colname='descr'); отсутствие строки
i18n означает fallback на этот descr.

(name, enginetype, enabled, descr)
enginetype ОБЯЗАН совпадать с engines.type, иначе FK и
get_check_categories(engine=...) не найдут ничего.
"""
CATEGORIES: list[tuple[str, str, int, str]] = [
    ("logic-bugs",     "chunk", 1, "Logic errors and potential bugs"),
    ("ub-memory",      "chunk", 1, "UB, memory leaks, double-free, uninitialized data"),
    ("error-handling", "chunk", 1, "Error handling and boundary cases"),
    ("thread-safety",  "chunk", 1, "Thread-safety violations, where applicable"),
    ("api-design",     "chunk", 1, "API rough edges, awkward interfaces"),
    ("portability",    "chunk", 1, "Portability (Linux/macOS x86/macOS Arm)"),
    ("style",          "chunk", 1, "Style inconsistencies, where visible"),
    ("docs-tests",     "chunk", 1, "Gaps in tests and documentation"),
    ("logic-bugs",     "ast_libclang", 1, "Logic errors and potential bugs"),
    ("ub-memory",      "ast_libclang", 1, "UB, memory leaks, double-free"),
    ("error-handling", "ast_libclang", 1, "Error handling and boundary cases"),
    ("thread-safety",  "ast_libclang", 1, "Thread-safety violations, where applicable"),
    ("api-design",     "ast_libclang", 1, "API rough edges, awkward interfaces"),
    ("portability",    "ast_libclang", 1, "Portability (Linux/macOS x86/macOS Arm)"),
    ("style",          "ast_libclang", 1, "Style inconsistencies, where visible"),
    ("docs-tests",     "ast_libclang", 1, "Gaps in tests and documentation"),
]

# Кэш-файлы есть ТОЛЬКО у chunk. У ast строк нет -> {engine-cache}
# схлопнется в пустую строку. (enginetype, pattern, descr)
CACHES: list[tuple[str, str, str]] = [
    ("chunk", "_types.h",      "type definitions and constructor macros"),
    ("chunk", "_machine.json", "tool-generated state machine cache"),
]


def seed(con: sqlite3.Connection) -> None:
    """INSERT OR IGNORE: enabled — выбор проекта, не сбрасываем."""
    now = _now()
    for name, eng, en, descr in CATEGORIES:
        con.execute(
            "INSERT OR IGNORE INTO check_categories "
            "(name, enginetype, enabled, descr, dt) VALUES (?, ?, ?, ?, ?)",
            (name, eng, en, descr, now))


def caches_seed(con: sqlite3.Connection) -> None:
    for eng, pattern, descr in CACHES:
        con.execute(
            "INSERT OR IGNORE INTO check_engine_caches "
            "(enginetype, pattern, descr) VALUES (?, ?, ?)",
            (eng, pattern, descr))


def projcategories_con(con: sqlite3.Connection,
                       projname: str, module: str) -> int:
    """Слепок в проектные переопределения. INSERT OR IGNORE:
    существующая строка — выбор проекта, не трогаем."""
    now = _now()
    try:
        cats = con.execute(
            "SELECT id, descr, enabled FROM check_categories").fetchall()
    except sqlite3.OperationalError:
        return 0                     # таблицы ещё нет в схеме
    added = 0
    for c in cats:
        cur = con.execute(
            "INSERT OR IGNORE INTO check_projcategories "
            "(projname, module, categoryid, enabled, descr, dt) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (projname, module, c["id"], c["enabled"], c["descr"], now))
        added += cur.rowcount
    return added
