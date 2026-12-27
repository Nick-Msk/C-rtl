"""Единственная точка инициализации БД.

Модуль НЕ знает, что за БД ему дали: начальная check.db, проектная
check-<proj>.db, тестовая. Имя/путь приходит от вызывающего:
    proj.py        -> load_db("check-ngutils")
    ai-global-*    -> load_db("check")
    tests/runner   -> load_db(<песочница>)
Никаких TESTING / lock / params test.db здесь.
"""
from __future__ import annotations

import sys
from pathlib import Path

from paths import ProjectPaths

from ..promptbuilder import PromptBuilder
from .base import DbBase, set_current
from .validate import validate_params


def load_db(target: str | Path) -> DbBase:
    """Зарядить БД: путь -> схема -> реестр сидов -> валидация -> current."""
    path = _resolve(target)
    db = DbBase(path, ProjectPaths.global_schema_path.read_text(encoding="utf-8"))

    with db.getconn():
        pass                      # схема + seeds.run_all + commit

    set_current(db)               # дальше get_param/validate видят её
    errors, critical = validate_params()   # ПОСЛЕ коммита, не внутри
    if critical:
        for e in critical:
            print(f"[ai-checker] ERROR: {e}", file=sys.stderr)
        sys.exit(f"Parameter validation failed ({path.name})")
    for e in errors:
        print(f"[ai-checker] warn: {e}", file=sys.stderr)
    return db


def load_current_project() -> DbBase:
    """CLI-обвязка: имя берётся из current lock. Ядро (load_db/DbBase)
    про lock не знает и знать не должно."""
    return load_db(ProjectPaths.current().db_path)

def _resolve(target):
    if isinstance(target, Path):
        return target
    name = target.removesuffix(".db")
    if not name:
        sys.exit("ERROR: load_db() got an empty db name")
    return ProjectPaths(name="").db_path_by_name(name)


def prompts() -> PromptBuilder:
    global _prompts
    if _prompts is None:
        _prompts = PromptBuilder(ProjectPaths.global_prompt_path)
    return _prompts