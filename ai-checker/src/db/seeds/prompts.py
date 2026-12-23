"""Сиды реестра промптов: таблицы prompt_levels + prompt_files.
Данные живут здесь, не в conf. load_prompt/all_prompt_levels читают
уже из БД, так что после сида словари нужны только для посева."""
from __future__ import annotations

import sqlite3

# ─── Данные (перенесено из conf) ─────────────────────────────────
# (lang, level, name, descr). level задаёт ПОРЯДОК размещения секций
# в промпте (get_prompt_levels делает ORDER BY level).
PROMPT_LEVELS: list[tuple[str, int, str, str]] = [
    ("ru", 1, "Критично",  "критические дефекты: корректность, безопасность, падения"),
    ("ru", 2, "Важно",     "важные проблемы: API дизайн, потокобезопасность, переносимость"),
    ("ru", 3, "Мелочи",    "мелкие замечания: стиль, опечатки, документация"),
    ("en", 1, "Critical",  "critical defects: correctness, security, crashes"),
    ("en", 2, "Important", "important issues: API design, thread-safety, portability"),
    ("en", 3, "Minor",     "minor nits: style, typos, documentation"),
]

# (type, lang) -> (filename, descr). Это реестр файлов в prompts/,
# ключ (type, lang) — то, что принимает db.load_prompt.
PROMPT_FILES_META: dict[tuple[str, str], tuple[str, str]] = {
    ("check", "ru"):          ("prompt_check.ru", "ai-check system prompt"),
    ("check", "en"):          ("prompt_check.en", "ai-check system prompt"),
    ("check_suppress", "ru"): ("prompt_check_suppress.ru", "suppression hint template"),
    ("check_suppress", "en"): ("prompt_check_suppress.en", "suppression hint template"),
    ("ast", "ru"):            ("ast/user.ru",   "ast engine: user-message wrapper"),
    ("ast", "en"):            ("ast/user.en",   "ast engine: user-message wrapper"),
    ("chunk", "ru"):          ("chunk/user.ru", "chunk engine: user-message wrapper"),
    ("chunk", "en"):          ("chunk/user.en", "chunk engine: user-message wrapper"),
}


def levels_seed(con: sqlite3.Connection) -> None:
    """prompt_levels. name и descr — code-owned (обновляются каждый сид),
    ключ (lang, level). Имена секций парсер берёт из БД
    (all_prompt_levels), поэтому обновление здесь — источник истины."""
    for lang, level, name, descr in PROMPT_LEVELS:
        con.execute(
            "INSERT INTO prompt_levels (lang, level, name, descr) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(lang, level) DO UPDATE SET "
            "  name = excluded.name, descr = excluded.descr",
            (lang, level, name, descr))


def files_seed(con: sqlite3.Connection) -> None:
    """prompt_files. filename и descr — code-owned (обновляются);
    ключ (type, lang). Файл переехал — реестр следует за кодом.
    Отсутствие самого файла ловит уже load_prompt (громко)."""
    for (ptype, lang), (filename, descr) in PROMPT_FILES_META.items():
        con.execute(
            "INSERT INTO prompt_files (type, lang, filename, descr) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(type, lang) DO UPDATE SET "
            "  filename = excluded.filename, descr = excluded.descr",
            (ptype, lang, filename, descr))

        