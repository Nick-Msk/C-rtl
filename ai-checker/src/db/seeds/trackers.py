"""Сиды трекерных таблиц: trackers, tracker_mapping, tracker_params,
tracker_labels, tracker_milestones. Данные живут здесь, не в conf."""
from __future__ import annotations

import sqlite3

from ..conf import (
    STATUS_ADDED,
    STATUS_ANALYZE,
    STATUS_FIXED,
    STATUS_LLM_ERROR,
    STATUS_MERGED,
    STATUS_NO_ACTION,
    STATUS_PROPOSED,
    STATUS_REJECTED,
    STATUS_STALE,
    STATUS_SUPPRESSED,
)
from .params import PARAMS

# ─── Данные (перенесено из conf) ─────────────────────────────────
TRACKERS_META: dict[str, str] = {
    "jira": "Atlassian Jira Cloud / Server (REST or json-server mock)",
    "gitea": "Gitea self-hosted: issues, labels, milestones, boards",
}

TRACKER_MAP: dict[tuple[str, str], str] = {
    ("jira", STATUS_ADDED): "To Do",
    ("jira", STATUS_PROPOSED): "In Progress",
    ("jira", STATUS_ANALYZE): "In Progress",
    ("jira", STATUS_FIXED): "In Review",
    ("jira", STATUS_MERGED): "Done",
    ("jira", STATUS_REJECTED): "Done",
    ("jira", STATUS_NO_ACTION): "Done",
    ("jira", STATUS_LLM_ERROR): "To Do",
    ("jira", STATUS_STALE): "Done",
    ("jira", STATUS_SUPPRESSED): "Done",
    ("gitea", STATUS_ADDED): "open",
    ("gitea", STATUS_PROPOSED): "open",
    ("gitea", STATUS_ANALYZE): "open",
    ("gitea", STATUS_FIXED): "open",
    ("gitea", STATUS_MERGED): "closed",
    ("gitea", STATUS_REJECTED): "closed",
    ("gitea", STATUS_NO_ACTION): "closed",
    ("gitea", STATUS_LLM_ERROR): "open",
    ("gitea", STATUS_STALE): "closed",
    ("gitea", STATUS_SUPPRESSED): "closed",
}

TRACKER_PARAMS: dict[tuple[str, str], tuple[str, str]] = {
    ("jira", "issuetype"): ("Bug", "Jira issue type name"),
    ("jira", "api"): ("rest", "rest | plain (json-server)"),
    ("jira", "auth"): ("bearer", "bearer | basic"),
    ("gitea", "labels"): ("", "extra label names, comma-sep"),
    ("gitea", "milestone"): ("auto-fix", "milestone title; '' = none"),
    ("gitea", "board_template"): ("basic_kanban", "basic_kanban|bug_triage|none"),
}

# Один источник меток; раскладывается по всем бэкендам.
_LABEL_SPEC: dict[str, tuple[str, str]] = {
    "ai-checker": ("1d76db", "created by ai-checker integration"),
    "Критично": ("b60205", "ai-checker section: critical"),
    "Важно": ("d93f0b", "ai-checker section: important"),
    "Мелочи": ("fbca04", "ai-checker section: minor"),
    "ai-accepted": ("0e8a16", "human confirmed: defect, fix wanted"),
    "ai-rejected": ("535353", "human declined: not a defect / won't fix"),
}

TRACKER_LABELS: dict[tuple[str, str], tuple[str, str]] = {
    (t, name): spec for t in TRACKERS_META for name, spec in _LABEL_SPEC.items()
}

TRACKER_MILESTONES: dict[tuple[str, str], str] = {
    ("gitea", "auto-fix"): "ai-checker auto-fix pipeline",
}

# ─── Сиды ────────────────────────────────────────────────────────
def mapping_seed(con: sqlite3.Connection) -> None:
    """tracker_mapping. INSERT OR IGNORE: редактируемые маппинги не сбрасываем."""
    for (backend, status), remote in TRACKER_MAP.items():
        con.execute("INSERT OR IGNORE INTO tracker_mapping "
                    "(backend, status, remote_status) VALUES (?, ?, ?)",
                    (backend, status, remote))


def seed(con: sqlite3.Connection) -> None:
    """trackers. descr code-owned (обновляется); enabled DB-owned
    (сохраняется). При ПЕРВОМ сиде включён ровно один бэкенд — дефолт
    из DEFAULTS['track','backend'], чтобы валидатор 'один включённый'
    проходил на свежей БД. Существующие строки сохраняют enabled."""
    default_backend = str(PARAMS.get(("track", "backend"), "jira"))
    for name, descr in TRACKERS_META.items():
        con.execute(
            "INSERT INTO trackers (tracker, descr, enabled) VALUES (?, ?, ?) "
            "ON CONFLICT(tracker) DO UPDATE SET descr = excluded.descr",
            (name, descr, int(name == default_backend)))


def params_seed(con: sqlite3.Connection) -> None:
    """tracker_params. value DB-owned (insert-if-missing, не сбрасывается);
    descr code-owned (обновляется)."""
    for (tracker, param), (default, descr) in TRACKER_PARAMS.items():
        con.execute(
            "INSERT INTO tracker_params (tracker, param, value, descr) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(tracker, param) DO UPDATE SET descr = excluded.descr",
            (tracker, param, default, descr))


def labels_seed(con: sqlite3.Connection) -> None:
    """tracker_labels. color DB-owned (пользователь может перекрасить);
    descr code-owned (обновляется)."""
    for (tracker, name), (color, descr) in TRACKER_LABELS.items():
        con.execute(
            "INSERT INTO tracker_labels (tracker, label_name, color, descr) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(tracker, label_name) DO UPDATE SET descr = excluded.descr",
            (tracker, name, color, descr))


def milestones_seed(con: sqlite3.Connection) -> None:
    """tracker_milestones."""
    for (tracker, name), descr in TRACKER_MILESTONES.items():
        con.execute(
            "INSERT INTO tracker_milestones (tracker, milestone_name, descr) "
            "VALUES (?, ?, ?) "
            "ON CONFLICT(tracker, milestone_name) DO UPDATE SET descr = excluded.descr",
            (tracker, name, descr))
        