"""Сиды локальных фиксов: fix_category (таксономия) + fix_patterns
(конкретные паттерны, per-engine). descr — канонический EN, переводы
в i18n. Категория от движка не зависит; зависит то, что движок
считает доказуемо локальным.
"""
from __future__ import annotations

import sqlite3

from common import _now

FIX_CATEGORIES: list[tuple[str, str]] = [
    ("guard",      "Missing defensive check"),
    ("resource",   "Resource released incorrectly or not at all"),
    ("arithmetic", "Off-by-one, wrong constant, wrong bound"),
    ("init",       "Uninitialized or stale value"),
    ("format",     "Wrong format specifier or conversion"),
    ("text",       "Typo in comment, literal or include"),
]

# (name, enginetype, category, enabled, descr)
FIX_PATTERNS: list[tuple[str, str, str, int, str]] = [
    ("missing-null-check",   "chunk", "guard",      1, "missing NULL check before dereference"),
    ("missing-bounds-check", "chunk", "guard",      1, "missing bounds check on index or length"),
    ("missing-free",         "chunk", "resource",   1, "missing free on an error path"),
    ("missing-fclose",       "chunk", "resource",   1, "missing fclose on an error path"),
    ("off-by-one",           "chunk", "arithmetic", 1, "off-by-one in a loop bound or index"),
    ("wrong-constant",       "chunk", "arithmetic", 1, "wrong numeric constant or limit"),
    ("uninitialized-var",    "chunk", "init",       1, "variable read before initialization"),
    ("wrong-format-spec",    "chunk", "format",     1, "printf/scanf specifier mismatches the argument"),
    ("typo",                 "chunk", "text",       1, "typo in a comment or string literal"),
    ("include-typo",         "chunk", "text",       1, "typo in an existing #include line"),

    ("missing-null-check",   "ast_libclang", "guard",      1, "missing NULL check before dereference"),
    ("missing-bounds-check", "ast_libclang", "guard",      1, "missing bounds check on index or length"),
    ("missing-free",         "ast_libclang", "resource",   1, "missing free on an error path"),
    ("missing-fclose",       "ast_libclang", "resource",   1, "missing fclose on an error path"),
    ("off-by-one",           "ast_libclang", "arithmetic", 1, "off-by-one in a loop bound or index"),
    ("wrong-constant",       "ast_libclang", "arithmetic", 1, "wrong numeric constant or limit"),
    ("uninitialized-var",    "ast_libclang", "init",       1, "variable read before initialization"),
    ("wrong-format-spec",    "ast_libclang", "format",     1, "printf/scanf specifier mismatches the argument"),
    ("typo",                 "ast_libclang", "text",       1, "typo in a comment or string literal"),
    ("include-typo",         "ast_libclang", "text",       1, "typo in an existing #include line"),
    ("wrong-sizeof-operand", "ast_libclang", "arithmetic", 1, "sizeof applied to a pointer instead of the object"),
]


def seed(con: sqlite3.Connection) -> None:
    now = _now()
    for name, descr in FIX_CATEGORIES:
        con.execute(
            "INSERT OR IGNORE INTO fix_category (name, descr, dt) "
            "VALUES (?, ?, ?)", (name, descr, now))

    ids = {r["name"]: r["id"]
           for r in con.execute("SELECT id, name FROM fix_category")}
    for name, eng, cat, en, descr in FIX_PATTERNS:
        if cat not in ids:
            raise RuntimeError(
                f"fix_patterns seed: unknown fix_category {cat!r} "
                f"for pattern {name!r}")
        con.execute(
            "INSERT OR IGNORE INTO fix_patterns "
            "(name, enginetype, category_id, enabled, descr, dt) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (name, eng, ids[cat], en, descr, now))
        