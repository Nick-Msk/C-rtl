"""Единственный источник правды о путях ai-checker.

Соглашение: global_* — инфраструктура, от проекта не зависит;
прочее — проектное, выводится из name (+ module/engine/runid).
Модуль не импортирует common/db: он ниже их в графе зависимостей.
Арифметики путей снаружи быть не должно — ни RUNS / "lock.current."+name,
ни OUT_ROOT / project / engine."""
from __future__ import annotations

import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import ClassVar

MODULE_ROOT = "."

def _find_home() -> Path:
    """Корень ai-checker = ближайший предок с маркерами инструмента.
    НЕ фиксированное число .parent: файл может переехать, ai-checker
    станет отдельной репой — глубина не должна иметь значения."""
    markers = ("ai-checker.mk", "config/check.sql")
    for p in Path(__file__).resolve().parents:
        if all((p / m).exists() for m in markers):
            return p
    raise RuntimeError(f"ERROR: ai-checker home not found above {__file__}; "
             f"need an ancestor with {' + '.join(markers)}")

@dataclass(frozen=True)
class ProjectPaths:
    name: str
    targetrepo_path: Path | None = None
    data_root: Path | None = None

    _lock_cache:                ClassVar[dict[Path, tuple[int, int, ProjectPaths]]] = {}

    # ── код инструмента + реестр: фиксировано в home ────────────
    global_home_path:           ClassVar[Path] = _find_home()
    global_runs_path:           ClassVar[Path] = global_home_path / "runsdata"
    global_initdb_path:         ClassVar[Path] = global_runs_path / "check.db"
    global_db_backup_path:      ClassVar[Path] = global_runs_path / "check_db_bkps"
    global_lock_dir:            ClassVar[Path] = global_home_path / "lock"
    global_lock_path:           ClassVar[Path] = global_lock_dir / "ai-checker.lock"
    global_reports_path:        ClassVar[Path] = global_home_path / "reports"
    global_mergearea_path:      ClassVar[Path] = global_home_path / "mergearea"
    global_astcheckout_path:    ClassVar[Path] = global_mergearea_path / "ast-checkout"
    global_prompt_path:         ClassVar[Path] = global_home_path / "prompts"
    global_config_path:         ClassVar[Path] = global_home_path / "config"
    global_schema_path:         ClassVar[Path] = global_config_path / "check.sql"
    global_migration_path:      ClassVar[Path] = global_home_path / "migration"
    global_test_path:           ClassVar[Path] = global_home_path / "tests"
    global_db_prefix:           ClassVar[str] = "check-"
    global_lock_prefix:         ClassVar[str] = "lock."
    global_lock_current_prefix: ClassVar[str] = "lock.current."
    global_machine_info_path:   ClassVar[Path] = global_reports_path / "_machine.json"

    # ── данные исполнения: из data_root ────────────────────────────
    @property
    def _workspace(self) -> Path:
        return self.data_root if self.data_root is not None else self.global_home_path

    @property
    def reports_root(self) -> Path:
        return self._workspace / "reports"

    @property
    def mergearea_root(self) -> Path:
        return self._workspace / "mergearea"

    # 2. рабочая область результата
    @property
    def report_path(self) -> Path:
        return self.reports_root / self.name

    # 4/6. всё гитовое — в mergearea        
    @property
    def mergearea_path(self) -> Path:
        return self.mergearea_root / self.name

    @property
    def astcheckout_path(self) -> Path:
        return self.mergearea_root / "ast-checkout" / self.name

    @property
    def files_root(self) -> Path:
        """Отчёты одиночных файлов (--file): вне проектной разбивки."""
        return self.reports_root / "_files"

    @property
    def gittree(self):
        """Корень дерева git-артефактов; внутреннюю кухню paths не знает."""
        from gitutil import FixTreeId  # лениво: gitutil тянет paths
        return FixTreeId(self)

    # 0. lock
    @property
    def lockfile_path(self) -> Path:
        return self.global_lock_dir / f"{self.global_lock_prefix}{self.name}"

    @property
    def current_lockfile_path(self) -> Path:
        return (self.global_lock_dir
                / f"{self.global_lock_current_prefix}{self.name}")

    @property
    def repo_path(self) -> Path:
        """Корень целевого репозитория; громкий отказ для init-only."""
        if self.targetrepo_path is None:
            raise RuntimeError(f"ERROR: project {self.name!r} has no target repo; "
                        f"run ai-global-attach PROJPATH=<dir> PROJNAME={self.name}")
        return self.targetrepo_path



    # 3. БД проекта + бэкапы
    @property
    def db_path(self) -> Path:
        return self.global_runs_path / f"{self.global_db_prefix}{self.name}.db"
    
    @property
    def backup_path(self) -> Path:
        return self.global_db_backup_path / self.name

    # 5.1
    @property
    def migration_backup_path(self) -> Path:
        return self.global_migration_path / "backups" / self.name

    # 9. движок
    def engine_path(self, module: str, engine: str) -> Path:
        return self.report_path / module / engine

    def engine_graph_path(self, module: str, engine: str,
                          runid: int | str) -> Path:
        return self.engine_path(module, engine) / "graphs" / str(runid)

    def engine_raw_path(self, module: str, engine: str,
                        runid: int | str) -> Path:
        return self.engine_path(module, engine) / "rawdata" / str(runid)

    def engine_hist_path(self, module: str, engine: str) -> Path:
        return self.engine_path(module, engine) / "hist"

        # 10. fix — reports/<project>/fix/<module>/<engine>, симметрично engine_path
    def fix_path(self, module: str, engine: str) -> Path:
        return self.report_path / "fix" / module / engine

    def fix_hist_path(self, module: str, engine: str) -> Path:
        return self.fix_path(module, engine) / "hist"

    def fix_logs_path(self, module: str, engine: str) -> Path:
        return self.fix_path(module, engine) / "logs"

    def fix_report_file(self, module: str, engine: str, fix_runid: int,
                        started: datetime, *, apply: bool = False) -> Path:
        ts = started.strftime("%Y-%m-%d_%H-%M-%S")
        suffix = "_commit" if apply else ""
        return self.fix_path(module, engine) / f"{fix_runid}_{ts}{suffix}.md"

    def fix_log_file(self, module: str, engine: str, fix_runid: int,
                     ts: str, label: str) -> Path:
        return self.fix_logs_path(module, engine) / f"{fix_runid}_{ts}_{label}.json"

    def find_fix_report(self, module: str, engine: str,
                        fix_runid: int) -> Path | None:
        pat = f"{fix_runid}_*.md"
        for d in (self.fix_path(module, engine),
                  self.fix_hist_path(module, engine)):
            hit = sorted(d.glob(pat))
            if hit:
                return hit[-1]
        return None

    @classmethod
    def name_from_db(cls, db_path: Path) -> str:
        """'check-iproj2.db' -> 'iproj2'; 'check.db' -> '' (шаблон)."""
        stem = db_path.stem
        return (stem[len(cls.global_db_prefix):]
                if stem.startswith(cls.global_db_prefix) else "")

    @classmethod
    def backup_path_for(cls, db_path: Path) -> Path:
        return cls.global_db_backup_path / (cls.name_from_db(db_path) or "template")

    @classmethod
    def db_path_by_name(cls, dbname: str) -> Path:
        return cls.global_runs_path / f"{dbname}.db"

    # отчёт: имя детерминировано, путь выводим без БД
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
                  self.astcheckout_path, self.global_lock_dir):
            d.mkdir(parents=True, exist_ok=True)

    # ── отладка: полная карта путей ─────────────────────────────
    def selfprint(self, out=sys.stdout, *, module: str = "{module}",
                  engine: str = "{engine}", runid: str = "{runid}",
                  fix_runid: str = "{fix_runid}",
                  label: str = "{label}") -> None:
        """Исчерпывающая карта путей. tpl = шаблон с подстановкой,
        ok/-- = существует/нет, err = взять не удалось (init-only)."""
        now = datetime.now()
        ts = now.strftime("%Y-%m-%d_%H-%M-%S")
        e: list[tuple[str, object]] = [
            ("global_home_path",         lambda: self.global_home_path),
            ("global_runs_path",         lambda: self.global_runs_path),
            ("global_lock_dir",          lambda: self.global_lock_dir),
            ("global_lock_path",         lambda: self.global_lock_path),
            ("global_reports_path",      lambda: self.global_reports_path),
            ("global_mergearea_path",    lambda: self.global_mergearea_path),
            ("global_astcheckout_path",  lambda: self.global_astcheckout_path),
            ("global_prompt_path",       lambda: self.global_prompt_path),
            ("global_config_path",       lambda: self.global_config_path),
            ("global_schema_path",       lambda: self.global_schema_path),
            ("global_migration_path",    lambda: self.global_migration_path),
            ("global_test_path",         lambda: self.global_test_path),
            ("global_initdb_path",       lambda: self.global_initdb_path),
            ("global_db_backup_path",    lambda: self.global_db_backup_path),
            ("lockfile_path",            lambda: self.lockfile_path),
            ("current_lockfile_path",    lambda: self.current_lockfile_path),
            ("existing_lockfile_path",   lambda: self.existing_lockfile_path),
            ("targetrepo_path",          lambda: self.targetrepo_path),
            ("repo_path",                lambda: self.repo_path),
            ("report_path",              lambda: self.report_path),
            ("files_root",               lambda: self.files_root),
            ("db_path",                  lambda: self.db_path),
            ("backup_path",              lambda: self.backup_path),
            ("backup_path_for(db)",      lambda: self.backup_path_for(self.db_path)),
            ("mergearea_path",           lambda: self.mergearea_path),
            ("astcheckout_path",         lambda: self.astcheckout_path),
            ("migration_backup_path",    lambda: self.migration_backup_path),
            ("module_root",              lambda: self.module_root(module)),
            ("module_root_rel",          lambda: self.module_root_rel(module)),
            ("checkout_module_root",     lambda: self.checkout_module_root(module)),
            ("module_report_path",       lambda: self.module_report_path(module)),
            ("baseline_container",       lambda: self.baseline_container(module, runid)),
            ("engine_path",              lambda: self.engine_path(module, engine)),
            ("engine_hist_path",         lambda: self.engine_hist_path(module, engine)),
            ("engine_graph_path",        lambda: self.engine_graph_path(module, engine, runid)),
            ("engine_raw_path",          lambda: self.engine_raw_path(module, engine, runid)),
            ("types_digest_path",        lambda: self.types_digest_path(module, engine)),
            ("report_file",              lambda: self.report_file(module, engine, runid, now)),
            ("find_report",              lambda: self.find_report(module, engine, runid)),
            ("fix_path",                 lambda: self.fix_path(module, engine)),
            ("fix_hist_path",            lambda: self.fix_hist_path(module, engine)),
            ("fix_logs_path",            lambda: self.fix_logs_path(module, engine)),
            ("fix_prompt_dump_path",     lambda: self.fix_prompt_dump_path(module, engine)),
            ("fix_report_file",          lambda: self.fix_report_file(module, engine, fix_runid, now)),
            ("fix_log_file",             lambda: self.fix_log_file(module, engine, fix_runid, ts, label)),
            ("find_fix_report",          lambda: self.find_fix_report(module, engine, fix_runid)),
        ]
        rows: list[tuple[str, str, str]] = []
        for name, fn in e:
            try:
                p = fn()
            except Exception as exc:                      # noqa: BLE001
                rows.append((name, "err", str(exc).splitlines()[0]))
                continue
            if p is None:
                rows.append((name, "--", "(none)"))
                continue
            s = str(p)
            rows.append((name, "tpl", s) if "{" in s else
                        (name, "ok" if p.exists() else "--", s))
        w = max(len(n) for n, _, _ in rows)
        print(f"project: {self.name}   "
              f"data_root={self.data_root or '(home)'}", file=out)
        for n, st, s in rows:
            print(f"  {n:<{w}}  {st:<3}  {s}", file=out)

    # ── конструирование ─────────────────────────────────────────
    @classmethod
    def from_lock(cls, lock: Path) -> ProjectPaths:
        st = lock.stat()
        hit = cls._lock_cache.get(lock)
        if hit is not None and hit[:2] == (st.st_mtime_ns, st.st_size):
            return hit[2]
        raw = lock.read_text(encoding="utf-8").strip()
        name = cls.name_from_lock(lock)        # вместо повторного разбора
        target = None
        if raw:
            p = Path(raw)
            if not p.is_absolute() or not p.is_dir():
                raise RuntimeError(
                    f"ERROR: {lock.name} points to a bad path: {raw!r}")
            target = p.resolve()
        pp = cls(name=name, targetrepo_path=target)
        cls._lock_cache[lock] = (st.st_mtime_ns, st.st_size, pp)
        return pp

    @property
    def existing_lockfile_path(self) -> Path | None:
        if self.current_lockfile_path.exists():
            return self.current_lockfile_path
        if self.lockfile_path.exists():
            return self.lockfile_path
        return None

    @classmethod
    def all(cls) -> list[ProjectPaths]:
        seen: dict[str, ProjectPaths] = {}
        for lf in sorted(cls.global_lock_dir.glob(f"{cls.global_lock_prefix}*")):
            if lf.is_file():
                pp = cls.from_lock(lf)
                seen.setdefault(pp.name, pp)
        return list(seen.values())

    @classmethod
    def current(cls) -> ProjectPaths:
        cur = [p for p in cls.all() if p.current_lockfile_path.exists()]
        if len(cur) != 1:
            raise RuntimeError(f"ERROR: expected exactly one current project, found "
                     f"{len(cur)}; make ai-proj-use PROJNAME=<proj>")
        return cur[0]

    @classmethod
    def by_name(cls, name: str) -> ProjectPaths:
        if not name.strip():
            raise RuntimeError("ERROR: empty project name; attached: make ai-global-list")
        for pp in cls.all():
            if pp.name == name:
                return pp
        raise RuntimeError(f"ERROR: project {name!r} not attached; "
                 f"make ai-global-attach PROJPATH=<dir> PROJNAME={name}")

    def types_digest_path(self, module: str, engine: str) -> Path:
        """Кэш типов chunk-движка: reports/<proj>/<module>/<engine>/_types.h."""
        return self.engine_path(module, engine) / "_types.h"

    @classmethod
    def name_from_lock(cls, lock: Path) -> str:
        """Чистый разбор имени, без I/O — общий для common и from_lock."""
        n = lock.name
        return (n[len(cls.global_lock_current_prefix):]
                if n.startswith(cls.global_lock_current_prefix)
                else n[len(cls.global_lock_prefix):])

    @classmethod
    def current_or_none(cls) -> ProjectPaths | None:
        cur = [p for p in cls.all() if p.current_lockfile_path.exists()]
        if len(cur) > 1:
            raise RuntimeError("ERROR: several current locks: "
                     + ", ".join(p.name for p in cur))
        return cur[0] if cur else None

    # paths.py
    @classmethod
    def report_key(cls, path: Path | str) -> str:
        p = Path(path).resolve()
        try:
            return str(p.relative_to(cls.global_reports_path))
        except ValueError:
            raise ValueError(f"report outside reports root: {p} "
                            f"(root={cls.global_reports_path})")

    def module_root(self, module: str) -> Path:
        r = self.repo_path
        return r if module == MODULE_ROOT else r / module

    def module_root_rel(self, relpath: str) -> Path:
        r = self.repo_path
        return r if relpath == MODULE_ROOT else r / relpath

    def checkout_module_root(self, module: str) -> Path:
        return (self.astcheckout_path if module == MODULE_ROOT
                else self.astcheckout_path / module)

    def module_report_path(self, module: str) -> Path:
        """Каталог отчётов модуля, без привязки к движку."""
        return self.report_path / module

    def fix_prompt_dump_path(self, module: str, engine: str) -> Path:
        return self.fix_path(module, engine) / "prompt_dumps"

    def baseline_container(self, module: str, runid: int | str) -> Path:
        seg = "" if module == MODULE_ROOT else f"{module}-"
        return self.mergearea_path / f"{self.name}-{seg}{runid}"

    def fix_worktree_path(self, module: str, runid: int,
                          chunk_id: int, local_id: int) -> Path:
        seg = "" if module == MODULE_ROOT else f"{module}-"
        return (self.baseline_container(module, runid)
                / f"{self.name}-{seg}{runid}_{chunk_id}_{local_id}")
    