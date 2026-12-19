"""Единственный источник правды о путях. Соглашение: global_* не зависит
от проекта; прочее выводится из name (+ module/engine/runid).
Не импортирует common/db: лежит ниже их в графе зависимостей.
Путей в БД больше нет — всё выводимо отсюда."""
from __future__ import annotations

import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import ClassVar

AI_ROOT = Path(__file__).resolve().parent.parent
RUNS = AI_ROOT / "runsdata"
MERGE = AI_ROOT / "mergearea"
_LOCK, _LOCK_CUR = "lock.", "lock.current."


@dataclass(frozen=True)
class ProjectPaths:
    name: str                  # 'ngutils'
    targetrepo_path: Path      # 1.

    global_initdb_path:      ClassVar[Path] = RUNS / "check.db"
    global_migration_path:   ClassVar[Path] = AI_ROOT / "migration"
    global_prompt_path:      ClassVar[Path] = AI_ROOT / "prompts"
    global_test_path:        ClassVar[Path] = AI_ROOT / "tests"
    global_reports_root:     ClassVar[Path] = AI_ROOT / "reports"
    global_mergearea_root:   ClassVar[Path] = MERGE
    global_astcheckout_root: ClassVar[Path] = MERGE / "ast-checkout"

    @property
    def lockfile_path(self) -> Path:
        return RUNS / f"{_LOCK}{self.name}"

    @property
    def current_lockfile_path(self) -> Path:
        return RUNS / f"{_LOCK_CUR}{self.name}"

    @property
    def report_path(self) -> Path:                      # 2
        return self.global_reports_root / self.name

    @property
    def db_path(self) -> Path:                          # 3
        return RUNS / f"check-{self.name}.db"

    @property
    def backup_path(self) -> Path:                      # 3.1
        return RUNS / "check_db_bkps" / self.name

    @property
    def mergearea_path(self) -> Path:                   # 6
        return MERGE / self.name

    @property
    def astcheckout_path(self) -> Path:                 # 4
        return self.global_astcheckout_root / self.name

    def baseline_container(self, runid: int) -> Path:
        return self.mergearea_path / str(runid)

    @property
    def migration_backup_path(self) -> Path:            # 5.1
        return self.global_migration_path / "backups" / self.name

    def engine_path(self, module: str, engine: str) -> Path:        # 9
        return self.report_path / module / engine

    def engine_graph_path(self, module: str, engine: str, runid: int) -> Path:
        return self.engine_path(module, engine) / "graphs" / str(runid)

    def engine_raw_path(self, module: str, engine: str, runid: int) -> Path:
        return self.engine_path(module, engine) / "rawdata" / str(runid)

    def engine_hist_path(self, module: str, engine: str) -> Path:
        return self.engine_path(module, engine) / "hist"

    @property
    def fix_path(self) -> Path:                         # 10 (пока проектный)
        return self.report_path / "fix"

    # ── отчёт: имя детерминировано, путь выводим без БД ────────
    def report_file(self, module: str, engine: str, runid: int,
                    started: datetime) -> Path:
        ts = started.strftime("%Y-%m-%d_%H-%M-%S")
        return self.engine_path(module, engine) / f"{runid}_{ts}_{module}.md"

    def find_report(self, module: str, engine: str, runid: int) -> Path | None:
        pat = f"{runid}_*_{module}.md"
        for d in (self.engine_path(module, engine),
                  self.engine_hist_path(module, engine)):
            hit = sorted(d.glob(pat))
            if hit:
                return hit[-1]
        return None

    def mkdirs(self) -> None:
        for d in (self.report_path, self.backup_path,
                  self.migration_backup_path, self.mergearea_path,
                  self.global_astcheckout_root):
            d.mkdir(parents=True, exist_ok=True)

    @classmethod
    def from_lock(cls, lock: Path) -> "ProjectPaths":
        n = lock.name
        name = n[len(_LOCK_CUR):] if n.startswith(_LOCK_CUR) else n[len(_LOCK):]
        raw = lock.read_text(encoding="utf-8").strip()
        p = Path(raw)
        if not p.is_absolute() or not p.is_dir():
            sys.exit(f"ERROR: {lock.name} points to a bad path: {raw!r}")
        return cls(name=name, targetrepo_path=p.resolve())

    @classmethod
    def all(cls) -> list["ProjectPaths"]:
        seen: dict[str, ProjectPaths] = {}
        for lf in sorted(RUNS.glob(f"{_LOCK}*")):
            if lf.is_file():
                pp = cls.from_lock(lf)
                seen.setdefault(pp.name, pp)
        return list(seen.values())

    @classmethod
    def current(cls) -> "ProjectPaths":
        cur = [p for p in cls.all() if p.current_lockfile_path.exists()]
        if len(cur) != 1:
            sys.exit("ERROR: expected exactly one lock.current.*; "
                     f"found {len(cur)} — make ai-proj-use PROJNAME=<proj>")
        return cur[0]

    @classmethod
    def by_name(cls, name: str) -> ProjectPaths:
        for pp in cls.all():
            if pp.name == name:
                return pp
        sys.exit(f"ERROR: project {name!r} not attached; "
                 f"make ai-global-attach PROJPATH=<dir> PROJNAME={name}")
        