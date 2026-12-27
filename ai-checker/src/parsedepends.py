"""Зависимости по #include: чистый разбор + одна точка записи.
Резолв по инвентарю, не по ФС: -I не нужны, кандидаты даёт projfiles.
Не препроцессор: #ifdef и macro-includes не разбираются.
"""
from __future__ import annotations

import re
from pathlib import Path

import db
from paths import ProjectPaths

_INCLUDE_RE = re.compile(r'^[ \t]*#[ \t]*include[ \t]*[<"]([^">]+)[">]', re.MULTILINE)


def scan(files: list[str]) -> list[tuple[str, str]]:
    """(file, linkedfile) — прямые включения, оба конца из инвентаря."""
    root = ProjectPaths.current().repo_path
    by_base: dict[str, list[str]] = {}
    for rel in files:
        by_base.setdefault(Path(rel).name, []).append(rel)
    out: set[tuple[str, str]] = set()
    for rel in files:
        try:
            text = (root / rel).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for inc in _INCLUDE_RE.findall(text):
            cand = by_base.get(Path(inc).name, [])
            if len(cand) == 1 and cand[0] != rel:   # два common.h — не угадываем
                out.add((rel, cand[0]))
    return sorted(out)


def sync() -> dict[str, int]:
    files = [r["name"] for r in db.get_project_files()]
    return db.projfilelinks_sync(scan(files))
