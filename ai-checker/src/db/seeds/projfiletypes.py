"""Сид таблицы projfiletypes — справочник типов файлов проекта.
Данные живут здесь, не в conf. Политика: code (обновляет кодовые колонки)."""
from __future__ import annotations

import sqlite3
from datetime import datetime

# ─── Данные (перенесено из conf) ─────────────────────────────────
# расширение -> тип
FILE_TYPE_MAP: dict[str, str] = {
    ".c": "source", ".cpp": "source", ".cc": "source", ".cxx": "source",
    ".h": "include", ".hpp": "include", ".hxx": "include", ".inl": "include",
    ".mk": "make",
}

# имя файла -> тип (без расширения)
FILE_TYPE_NAMES: dict[str, str] = {
    "Makefile": "make", "makefile": "make", "GNUmakefile": "make",
    "Makefile.common": "make",
}

# тип -> описание
PROJ_FILE_TYPES: dict[str, str] = {
    "source": "C/C++ implementation files",
    "include": "Header files (declarations, macros, inline)",
    "make": "Makefiles and make fragments (build description)",
}


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


def seed(con: sqlite3.Connection) -> None:
    """projfiletypes. Ключ (type). descr и extension — code-owned
    (обновляются): расширение, добавленное в код, должно долетать
    до существующих БД, иначе новый формат останется невидим."""
    now = _now()
    tokens: dict[str, list[str]] = {}
    for ext, t in FILE_TYPE_MAP.items():
        tokens.setdefault(t, []).append(ext)
    for name, t in FILE_TYPE_NAMES.items():
        tokens.setdefault(t, []).append(name)
    for t, descr in PROJ_FILE_TYPES.items():
        con.execute(
            "INSERT INTO projfiletypes (type, extension, descr, dt) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(type) DO UPDATE SET "
            "  extension = excluded.extension, descr = excluded.descr",
            (t, ",".join(sorted(tokens.get(t, []))), descr, now))
        