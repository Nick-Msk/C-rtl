"""Сид `params`. Источник объявления параметров — db_conf.PARAMS.

Правила:
- наличие в таблице — источник истины для VALUE (она DB-owned);
- descr и default_value — code-owned, обновляются каждый сид;
- value никогда не перезаписывается; если оно отличается от дефолта —
  только предупреждение в лог (иначе можно сломать чужую настройку);
- is_del: 0 = активен. Строка, вернувшаяся в PARAMS, воскрешается
  (is_del -> 0). Строки, которых нет в PARAMS, не трогаем вовсе.
"""
from __future__ import annotations

import sqlite3
import sys

from common import _canon, _now

# ─── Params ────────────────────────────────────────────────────────
PARAMS: dict[tuple[str, str], int | float | bool | str] = {
    ("check", "max_chars")              : 80_000,
    ("check", "temperature")            : 0.2,
    ("check", "tag_context_chars")      : 20_000,
    ("check", "carry_statuses")         : "rejected,no-action",
    ("check", "carry_similarity")       : 0.80,
    ("check", "suppress_hint")          : True,
    ("check", "extensions")             : ".c,.h",
    ("check", "prompt_lang")            : "ru",
    ("check", "engine")                 : "chunk",
    ("check", "rawlog")                 : 0,           # 1 = dump raw user prompts to reports/<proj>/rawdata/chunk_N.raw
    ("check", "ddl_allow_drop")         : 1,
    ("check", "default_module_label")   : "<not splitted>", # "как показывать корневой модуль '.' в статусах/сводках"
    ("fix", "max_source_chars")     : 100_000,
    ("fix", "default_limit")        : 50,
    ("fix", "max_diff_lines")       : 20,
    ("fix", "temperature")          : 0.0,
    ("fix", "verify_targets")       : "test-{module},analyze-{module}", # "цели верификации после коммита"
    ("fix", "verify_on_merge")      : False,
    ("fix", "verify_on_commit")     : True,
    ("fix", "keep_failed_worktree") : "1",
    ("fix", "engine")               : "chunk",  # "движок fix-прогона (chunk|ast_libclang)"),
    ("fix", "dump_prompt")          : "0",   # "дампить реальные промпты в fix/<module>/<engine>/prompt_dumps"),
    ("fix", "reason_max_chars")     : "200", # "лимит reason в вердикте"),
    ("fix", "subject_max_chars")    : "60", # "лимит commit_subject"),
    ("fix", "snippet_max_lines")    : "3",  # "лимит строк old_snippet"),
    ("fix", "code_language")        : "C/C++", #"язык кода в промптах фиксера"),
    ("fix", "rule_strict_maxfiles") : "2", #"максимум файлов в одной правке (strict mode)"),
    ("fix", "raise_on_warning")     : "1", #"падать на ошибках БД/трекера/git (1) или печатать warn и продолжать (0)"),
    ("fix", "project_kind")         : "small systems library", # "как описать проект модели"),
    ("fix", "retry_output_lines")   : "80",  #"строк вывода сборки в retry-промпте"),
    ("llm", "url")                  : "http://127.0.0.1:1234",
    ("llm", "model_name")           : "",
    ("llm", "api-key")              : "test1",
    ("llm", "retry_rebuild_count")  : "2",
    ("llm", "api_prefix")           : "/v1",
    ("llm", "models_path")          : "/models",
    ("llm", "chat_path")            : "/chat/completions",
    ("llm", "timeout")              : 2400,
    ("llm", "health_timeout")       : 10,
    ("llm", "model_prefer")         : "qwen",
    ("track", "mode")               : "off",
    ("track", "backend")            : "jira",
    ("track", "jira_link")          : "",
    ("track", "jira_project")       : "",
    ("track", "jira_token")         : "",
    ("track", "jira_auth")          : "bearer",
    ("track", "jira_user")          : "",
    ("track", "jira_issuetype")     : "Bug",
    ("track", "jira_api")           : "rest",
    ("track", "jira_dry_run")       : True,
    ("track", "gitea_link")         : "",
    ("track", "gitea_owner")        : "",
    ("track", "gitea_repo")         : "",
    ("track", "gitea_token")        : "",
    ("track", "gitea_labels")       : "",
    ("track", "gitea_dry_run")      : True,
    ("track", "autoupload")         : False,
    ("stats", "count")              : "5",
    ("test", "db")                  : "runsdata/test_check.db",
    ("test", "repo")                : "tests/repo",
    ("test", "out")                 : "tests/reports",
    ("test", "mergearea")           : "tests/mergearea",
    ("test", "projects")            : "tests/projects",
    ("test", "fixtures")            : "tests/fixtures",
    ("test", "journal")             : "tests/artifacts/emulate.jsonl",
    ("test", "track_repo")          : "test-sandbox",
    ("test", "verify_targets")      : "all-{module},run-{module}",
    ("test", "report_fixture")      : "check.md",
    ("test", "classifier_fixture")  : "classifier.json",
    ("test", "stub_host")           : "127.0.0.1",
    ("test", "stub_port")           : 0,
    ("test", "stub_chunk")          : 256,
    ("test", "stub_model")          : "emulated",
    ("ast", "strict")               : False,       # 1 = abort if ALL files fail to parse
    ("ast", "branch")               : "",     # empty = defined from origin/HEAD
    ("ast", "libclang")             : "/opt/homebrew/opt/llvm/lib/libclang.dylib",   # empty  = bundled pip wheel; otherwise dylib path
    ("ast", "logging")              : "1",   # verbose per-function/per-emit lines
    ("doxy", "verify_targets")      : "test-{module}",
    ("doxy", "macro_min_lines")     : 2,
    ("doxy", "engine")              : "ast_libclang",
    ("doxy", "timeout")             : 120,
    ("doxy", "lang")                : "en",
}

def seed(con: sqlite3.Connection) -> None:
    now = _now()
    have = {(r["module"], r["name"]): r for r in con.execute(
        "SELECT module, name, value, is_del FROM params")}

    for (mod, name), default in PARAMS.items():
        sv = _canon(default)
        descr = "";   # = PARAM_DESCR.get((mod, name), "")
        cur = have.pop((mod, name), None)      # остаётся только «лишнее»
        if cur is None:
            con.execute(
                "INSERT INTO params "
                "(module, name, value, default_value, descr, is_del, dt) "
                "VALUES (?, ?, ?, ?, ?, 0, ?)",
                (mod, name, sv, sv, descr, now))
            continue
        # значение НЕ трогаем; обновляем code-owned, воскрешаем
        con.execute(
            "UPDATE params SET default_value=?, descr=?, is_del=0 "
            "WHERE module=? AND name=?", (sv, descr, mod, name))

    # отсутствующие в PARAMS — мягкое удаление
    for (mod, name) in have:
        con.execute("UPDATE params SET is_del=1 WHERE module=? AND name=?",
                    (mod, name))
        # TODO: need logging system by level
        #print(f"[ai-checker] seed: params {mod}.{name} no longer in "
        #      f"PARAMS — marked is_del=1 (value kept)", file=sys.stderr)


def report_drift(con: sqlite3.Connection) -> None:
    """Печатает различия между value и default_value + мягко удалённые.
    Вызывается из proj.py при refresh/attach/use/recreatedb/init."""
    for r in con.execute(
        "SELECT module, name, value, default_value, is_del FROM params "
        "ORDER BY module, name"):
        if r["is_del"]:
            if (r["module"], r["name"]) not in PARAMS:
                print(f"[ai-checker] seed: params {r['module']}.{r['name']} "
                      f"no longer in PARAMS — marked is_del=1 (value kept)",
                      file=sys.stderr)
        elif r["value"] != r["default_value"]:
            print(f"[ai-checker] seed: params {r['module']}.{r['name']} "
                  f"value {r['value']!r} differs from default "
                  f"{r['default_value']!r} — kept", file=sys.stderr)
            