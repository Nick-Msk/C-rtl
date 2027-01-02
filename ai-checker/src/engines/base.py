"""Review-engine contract + dispatcher (mirrors split_common/tracker_common).

An engine is src/check_<name>.py exposing:

    META: dict        name/descr — listing and validation
    class Engine:
        __init__(ctx: RunContext)
        units(files) -> list[Unit]     plan: HOW the module is cut
        prompt(unit) -> str            full user message for one LLM call
        render(unit, response) -> str  fragment appended to the report body
        parse(body) -> list[dict]      canonical findings; body is ALREADY
                                       renumbered by the orchestrator
        getstat() -> dict              counters for the run footer
        close()                        release indexes/temp state

The orchestrator (check.py) owns transport (llm.chat), live echo, volume
accounting, DB ingest, carry, tracker, git baselines. Engines never touch
the network or DB writes: pure planning + rendering + parsing.
"""
from __future__ import annotations

import importlib
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar

import db
from common import AI_ROOT, parse_findings


@dataclass(frozen=True)
class Unit:
    """One LLM request's worth of work. uid is engine-defined:
    'chunk-3' for the chunk engine, 'fs2.c:fs2_replace' for an AST one."""
    uid: str
    files: tuple[Path, ...]
    context: str      # shared prepended block: types digest / AST slice
    payload: str      # what is reviewed in this call
    raw_name: str = ""  # name of raw-file (w/o .raw); default -> '<prefix>_<i>'

    def get_raw_stem(self, prefix: str, idx: int) -> str:
        return self.raw_name or f"{prefix}_{idx}"

    def get_issue_name(self, chunk_id: int, local_id: int) -> str:
        """'2/1 - fn_fs2_get' — ключ находки этого юнита для статуса/фиксера."""
        return format_issue_key(chunk_id, local_id, self.raw_name)

@dataclass
class RunContext:
    module: str
    lang: str
    root: Path
    out_root: Path
    budget: int
    tag_chars: int
    full_headers: bool = False
    carry_hint: bool = True
    runid: int = 0
    engine: str = ""                     # engines.type: 'chunk' | 'ast_libclang' | …
    report_dir: Path | None = None       # reports/<proj>/<engine>/, задаёт check.py

    def engine_root(self) -> Path:
        """reports/<module>/<engine>/ — ЕДИНЫЙ корень всех артефактов
        движка: отчёт, rawdata, graphs, ast-error, _types.h, fix.
        check.py задаёт его через report_dir; при запуске движка вне
        оркестратора — фолбэк по имени движка."""

        if self.report_dir is not None:
            return self.report_dir
        if self.engine:
            return self.out_root / self.module / self.engine
        return self.out_root / self.module


class Engine:
    """Базовый класс для всех движков.
    Движки должны переопределить как минимум units().
    Остальные методы имеют разумные реализации по умолчанию."""

    #: Маппинг имени движка -> тип промпта в prompt_files.
    #: Если имя совпадает с типом промпта, запись не нужна.
    PROMPT_TYPE_MAP: ClassVar[dict[str, str]] = {
        "ast_libclang": "ast",
    }

    def __init__(self, ctx: RunContext):
        self.ctx = ctx
        self.stat: dict = {}

    def units(self, files: list[Path]) -> list[Unit]:
        raise NotImplementedError("Engine must implement units()")

    def _prompt_type(self) -> str:
        """Определяет тип промпта для этого движка."""
        name = self.ctx.engine or "check"
        return self.PROMPT_TYPE_MAP.get(name, name)

    def prompt(self, unit: Unit) -> str:
        """Формирует полный промпт для одного юнита.
        Передаёт engine и модуль в db.load_prompt, чтобы та могла
        подставить динамические категории и кэш-файлы движка."""
        
        body = (unit.context + "\n" + unit.payload) if unit.context else unit.payload
        ptype = self._prompt_type()
        return db.load_prompt(ptype, self.ctx.lang,
                              engine=self.ctx.engine,
                              module=self.ctx.module,
                              body=body)

    def render(self, unit: Unit, response: str) -> str:
        return response

    def parse(self, body: str) -> list[dict]:
        return parse_markdown(body)

    def getstat(self) -> dict:
        return dict(self.stat)

    def close(self) -> None:
        pass


ENGINE_DIR = AI_ROOT / "src" / "engines"
_SKIP = {"__init__", "base"}

def available() -> list[str]:
    return sorted(p.stem for p in ENGINE_DIR.glob("*.py")
                  if p.stem not in _SKIP and not p.stem.startswith("_"))

def load(name: str):
    mod = importlib.import_module(f"engines.{name}")
    if not callable(getattr(mod, "Engine", None)):
        raise TypeError(f"engines.{name}.Engine missing or not callable")
    return mod


def create(name: str, ctx: RunContext):
    try:
        mod = load(name)
    except (ImportError, TypeError) as exc:
        sys.exit(f"ERROR: unknown review engine {name!r}: {exc}; "
                 f"available: {', '.join(available()) or '(none)'}")
    return mod.Engine(ctx)


def parse_markdown(body: str) -> list[dict]:
    """Default parser: canonical findings from an ALREADY renumbered
    markdown body. Engines with another response format override
    Engine.parse instead of reusing this."""
    return parse_findings(body)


def suppression_hint(module: str, *, enabled: bool, lang: str) -> str:
    """Previously-rejected findings as a 'do not repeat' block.
    Template text lives in prompts/prompt_check_suppress.<lang>
    (registry: prompt_files); code contributes only the decision list.
    Two INDEPENDENT switches, both must allow it:
        enabled=False            <- --no-carry (this run ignores history)
        check.suppress_hint = 0  <- persistent config
    """
    if not enabled:
        print(f"[ai-checker] {module}: suppression hint OFF (--no-carry)",
              file=sys.stderr)
        return ""
    if not db.get_param("check", "suppress_hint", True):
        print(f"[ai-checker] {module}: suppression hint OFF "
              f"(check.suppress_hint=0)", file=sys.stderr)
        return ""
    try:
        rows = db.standing_decisions(module)
    except Exception as exc:  # noqa: BLE001
        print(f"[ai-checker] warn: standing_decisions failed: {exc}",
              file=sys.stderr)
        return ""
    if not rows:
        print(f"[ai-checker] {module}: suppression hint ON, "
              f"no standing decisions", file=sys.stderr)
        return ""
    print(f"[ai-checker] {module}: suppression hint ON "
          f"({len(rows)} standing decision(s))", file=sys.stderr)
    lines = "\n".join(f"- {r['title']}" for r in rows)
    try:
        return db.load_prompt("check_suppress", lang, lines=lines)
    except (KeyError, FileNotFoundError, OSError) as exc:
        print(f"[ai-checker] warn: suppress template unavailable: {exc}; "
              f"hint skipped", file=sys.stderr)
        return ""

def format_issue_key(chunk_id: int, local_id: int, unit_name: str = "") -> str:
    """Единый отображаемый ключ находки. С именем юнита/графа (AST):
    '2/1 - fn_fs2_get'; без него (чанки): '2/1'.
    Имя НЕ урезается: это адрес, а не проза. Обрезка склеивала
    fn_fs2slice_charsearch и fn_fs2slice_charsearch_nth в одно имя,
    и скопированный из вывода ключ не находился."""
    
    key = f"{chunk_id}/{local_id}"
    return f"{key} - {unit_name}" if unit_name else key
