"""Сид таблицы projdefexclude — что не сканировать в целевом репозитории.
Данные живут здесь, не в conf.

Политика гибридная, и это осознанно:
- строки появляются ТОЛЬКО в пустую таблицу (EMPTY): insert-if-missing
  воскресил бы правило, которое пользователь удалил секунду назад;
- descr известных имён обновляется ВСЕГДА (code-owned).
"""
from __future__ import annotations

import sqlite3
from datetime import datetime

# (name, isfile, descr): isfile=0 — компонент каталога, 1 — имя файла
PROJ_DEF_EXCLUDE: list[tuple[str, int, str]] = [
    ("build",           0, "build artifacts"),
    ("bkp",             0, "backups"),
    ("docs",            0, "documentation"),
    ("scripts",         0, "helper scripts"),
    ("ai-checker",      0, "the tool itself"),
    ("skeleton",        0, "project templates"),
    (".git",            0, "git internals"),
    (".github",         0, "CI config"),
    (".vscode",         0, "editor config"),
    ("__pycache__",     0, "python bytecode"),
    ("node_modules",    0, "npm deps"),
    ("venv",            0, "python venv"),
    (".venv",           0, "python venv"),
    ("Makefile",        1, "root build file"),
    ("Makefile.common", 1, "shared build file"),
    ("Doxyfile",        1, "doxygen config"),
    ("Dockerfile.dev",  1, "dev image"),
    ("README.md",       1, "documentation"),
    ("CHANGELOG.md",    1, "documentation"),
    ("DISCLAIMER.md",   1, "documentation"),
    ("LICENSE",         1, "legal"),
    (".gitignore",      1, "git config"),
]


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


def seed(con: sqlite3.Connection) -> None:
    now = _now()
    if con.execute("SELECT COUNT(*) FROM projdefexclude").fetchone()[0] == 0:
        for name, isfile, descr in PROJ_DEF_EXCLUDE:
            con.execute(
                "INSERT INTO projdefexclude (name, isfile, descr, dt) "
                "VALUES (?, ?, ?, ?)", (name, isfile, descr, now))
    for name, _isfile, descr in PROJ_DEF_EXCLUDE:
        con.execute("UPDATE projdefexclude SET descr = ? WHERE name = ?",
                    (descr, name))
        