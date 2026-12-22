"""Реестр сидов. Каждый сид — идемпотентная функция (con), применяемая
при старте/бутстрапе. Версий в коде нет: необходимость работы сида
определяет само состояние БД (наличие строки, is_del)."""
from __future__ import annotations

from collections.abc import Callable

from . import (
    actors,
    appmodules,
    data_transfer,
    engines,
    params,
    projdefexclude,
    projfiletypes,
    projmodules,
    prompts,
    statuses,
    strategies,
    trackers,
    transition_status,
)


def seed_registry():
    return [
        ("actors",              actors.seed),
        ("statuses",            statuses.seed),
        ("transition_status",   transition_status.seed),
        ("tracker_mapping",     trackers.mapping_seed),
        ("trackers",            trackers.seed),          # родители для детей
        ("tracker_params",      trackers.params_seed),
        ("tracker_labels",      trackers.labels_seed),
        ("tracker_milestones",  trackers.milestones_seed),
        ("appmodules",          appmodules.seed),
        ("engines",             engines.seed),
        ("params",              params.seed),
        ("prompt_levels",       prompts.levels_seed),
        ("prompt_files",        prompts.files_seed),
        ("data_transfer",       data_transfer.seed),
        ("projmodules_default", projmodules.default_seed),
        ("projfiletypes",       projfiletypes.seed),
        ("projdefexclude",      projdefexclude.seed),
        ("strategy_defaults",   strategies.defaults_seed),
        ("status_transitions",  statuses.transitions_seed),
    ]

def run_all(con):
    for _name, fn in seed_registry():
        fn(con)

