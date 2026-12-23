"""Сиды категорий анализа: check_categories, check_engine_caches,
и слепок в check_projcategories. Данные живут здесь, не в conf."""
from __future__ import annotations

import sqlite3
from datetime import datetime

# (name, enginetype, lang, enabled, descr)
# enginetype ОБЯЗАН совпадать с engines.type = имя модуля движка
# (engines.available() -> 'chunk', 'ast_libclang'), иначе FK и
# get_check_categories(engine=ctx.engine) не найдут ничего.
CATEGORIES: list[tuple[str, str, str, int, str]] = [
    ("logic-bugs",     "chunk", "ru", 1, "Ошибки логики и потенциальные баги"),
    ("ub-memory",      "chunk", "ru", 1, "UB, утечки памяти, double-free, неинициализированные данные"),
    ("error-handling", "chunk", "ru", 1, "Обработка ошибок и граничные случаи"),
    ("thread-safety",  "chunk", "ru", 1, "Нарушения thread-safety, если применимо"),
    ("api-design",     "chunk", "ru", 1, "Недоработки API, неудобные интерфейсы"),
    ("portability",    "chunk", "ru", 1, "Переносимость (Linux/macOS x86/macOS Arm)"),
    ("style",          "chunk", "ru", 1, "Несоответствия стилю (если видно)"),
    ("docs-tests",     "chunk", "ru", 1, "Пробелы в тестах/документации"),

    ("logic-bugs",     "ast_libclang", "ru", 1, "Ошибки логики и потенциальные баги"),
    ("ub-memory",      "ast_libclang", "ru", 1, "UB, утечки памяти, double-free"),
    ("error-handling", "ast_libclang", "ru", 1, "Обработка ошибок и граничные случаи"),
    ("thread-safety",  "ast_libclang", "ru", 1, "Нарушения thread-safety, если применимо"),
    ("api-design",     "ast_libclang", "ru", 1, "Недоработки API, неудобные интерфейсы"),
    ("portability",    "ast_libclang", "ru", 1, "Переносимость (Linux/macOS x86/macOS Arm)"),
    ("style",          "ast_libclang", "ru", 1, "Несоответствия стилю (если видно)"),
    ("docs-tests",     "ast_libclang", "ru", 1, "Пробелы в тестах/документации"),
]

# Кэш-файлы есть ТОЛЬКО у chunk: _types.h/_machine.json генерит он.
# У ast строк нет -> {engine-cache} схлопнется в пустую строку.
CACHES: list[tuple[str, str, str, str]] = [
    ("chunk", "ru", "_types.h",      "type definitions and constructor macros"),
    ("chunk", "ru", "_machine.json", "tool-generated state machine cache"),
    ("chunk", "en", "_types.h",      "type definitions and constructor macros"),
    ("chunk", "en", "_machine.json", "tool-generated state machine cache"),
]


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


def seed(con: sqlite3.Connection) -> None:
    """check_categories. INSERT OR IGNORE: enabled — выбор проекта."""
    now = _now()
    for name, eng, lang, en, descr in CATEGORIES:
        con.execute(
            "INSERT OR IGNORE INTO check_categories "
            "(name, enginetype, lang, enabled, descr, dt) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (name, eng, lang, en, descr, now))


def caches_seed(con: sqlite3.Connection) -> None:
    for eng, lang, pattern, descr in CACHES:
        con.execute(
            "INSERT OR IGNORE INTO check_engine_caches "
            "(enginetype, lang, pattern, descr) VALUES (?, ?, ?, ?)",
            (eng, lang, pattern, descr))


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
