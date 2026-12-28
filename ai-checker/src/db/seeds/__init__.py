"""Реестр сидов. Каждый сид — идемпотентная функция (con), применяемая
при старте/бутстрапе. Версий в коде нет: необходимость работы сида
определяет само состояние БД (наличие строки, is_del)."""
from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass

from . import (
    actors,
    appmodules,
    check_categories,
    data_transfer,
    engines,
    fix_patterns,
    params,
    projdefexclude,
    projfiletypes,
    projmodules,
    prompts,
    statuses,
    strategies,
    tests,
    trackers,
    transition_status,
)

CODE  = "code"    # код владеет: обновляем кодовые колонки при каждом сиде
DB    = "db"      # БД владеет: вставляем только отсутствующее
EMPTY = "empty"   # заполняем только пустую таблицу

@dataclass(frozen=True)
class Seed:
    name: str
    fn: Callable[[sqlite3.Connection], None]
    policy: str

def seed_registry() -> list[Seed]:
    return [
        Seed("statuses",            statuses.seed,                  CODE),
        Seed("actors",              actors.seed,                    CODE),
        Seed("transition_status",   transition_status.seed,         CODE),
        Seed("appmodules",          appmodules.seed,                DB),
        Seed("params",              params.seed,                    CODE),
        Seed("tracker_mapping",     trackers.mapping_seed,          DB),
        Seed("trackers",            trackers.seed,                  CODE),
        Seed("tracker_params",      trackers.params_seed,           CODE),
        Seed("tracker_labels",      trackers.labels_seed,           CODE),
        Seed("tracker_milestones",  trackers.milestones_seed,       CODE),
        Seed("prompt_levels",       prompts.levels_seed,            CODE),
        Seed("prompt_files",        prompts.files_seed,             CODE),
        Seed("data_transfer",       data_transfer.seed,             DB),
        Seed("projfiletypes",       projfiletypes.seed,             CODE),
        # когда будут:
        Seed("projdefexclude",      projdefexclude.seed,            EMPTY),
        Seed("projmodules_default", projmodules.default_seed,       DB),
        Seed("strategy_defaults",   strategies.defaults_seed,       DB),
        Seed("engines",             engines.seed,                   CODE),
        Seed("check_categories",    check_categories.seed,          DB),
        Seed("check_engine_caches", check_categories.caches_seed,   DB),
        Seed("fix_patterns",        fix_patterns.seed,              DB),
        # тестовый каталог: cases/replies ДО expected (он читает их из БД)
        Seed("testcases",           tests.cases_seed,               CODE),
        Seed("testreplies",         tests.replies_seed,             CODE),
        Seed("testexpected",        tests.expected_seed,            CODE),
    ]


def run_all(con: sqlite3.Connection) -> None:
    """Применить реестр. Проверки здесь, а не в seed_registry():
    реестр — чистая декларация, валидация — в момент исполнения,
    ДО первой записи в БД."""
    seeds = seed_registry()

    names = [s.name for s in seeds]
    dupes = sorted({n for n in names if names.count(n) > 1})
    if dupes:
        raise RuntimeError(f"duplicate seeds in registry: {', '.join(dupes)}")

    bad = [f"{s.name}:{s.policy}" for s in seeds
           if s.policy not in (CODE, DB, EMPTY)]
    if bad:
        raise RuntimeError(f"unknown load_policy: {', '.join(bad)}")

    for s in seeds:
        s.fn(con)

