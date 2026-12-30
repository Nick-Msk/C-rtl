"""Project lifecycle: ensure dirs+DB, attach files, switch, list, delete.
Ни одного пути руками — всё из paths.ProjectPaths.
Инвентаризация перенесена из proj_old.py: она чистая, путей не считает.
"""
from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import db
import db.propagation
import gitutil
import parsedepends
from common import brief_list, discover_modules
from db.bootstrap import load_db
from paths import MODULE_ROOT, ProjectPaths


# ── инвентаризация ────────────────────────────────────────────────
def _classify(rel: Path, ext_map: dict[str, str], name_map: dict[str, str],
              excl_dirs: set[str], excl_files: set[str]) -> str | None:
    if any(p in excl_dirs or p.startswith(".") for p in rel.parts):
        return None
    if len(rel.parts) == 1 and rel.name in excl_files:
        return None
    return name_map.get(rel.name) or ext_map.get(rel.suffix.lower())


def scan_project(root: Path) -> dict[str, str]:
    if not root.is_dir():
        return {}
    ext_map, name_map = db.file_type_by_ext(), db.file_type_by_name()
    excl_dirs, excl_files = db.proj_excludes()
    out: dict[str, str] = {}
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(root)
        t = _classify(rel, ext_map, name_map, excl_dirs, excl_files)
        if t:
            out[str(rel)] = t
    return out


def scan_modules(root: Path) -> dict[str, str]:
    excl_dirs, _ = db.proj_excludes()
    mods = {p.name: p.name for p in sorted(root.iterdir())
            if p.is_dir() and not p.name.startswith(".")
            and p.name not in excl_dirs and (p / "src").is_dir()}
    return mods or {MODULE_ROOT: MODULE_ROOT}


# ── formal: dirs + DB ─────────────────────────────────────────────
def _ensure_template() -> Path:
    """runsdata/check.db: схема из config/check.sql + сид. На свежем
    клоне runsdata пуст — шаблон надо СОЗДАТЬ, а не предполагать."""
    tpl = ProjectPaths.global_initdb_path
    if tpl.is_file():
        return tpl
    load_db(tpl)    # схема + реестр + валидация
    db.report_params_drift() 

    print(f"[proj] template created: {tpl.name}", file=sys.stderr)
    return tpl


def init(projname: str) -> ProjectPaths:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", projname):
        sys.exit(f"ERROR: invalid PROJNAME {projname!r}")
    pp = ProjectPaths(name=projname)
    pp.mkdirs()
    tpl = _ensure_template()
    if pp.db_path.is_file():
        print(f"[proj] {projname}: db exists — {pp.db_path.name}")
    else:
        load_db(pp.db_path)
        db.propagation.carry_ddls(tpl)
        carried = db.propagation.carry_config_from(tpl)
        db.report_params_drift()

        print(f"[proj] {projname}: cloned {tpl.name} -> {pp.db_path.name}"
              + (f", carried {carried}" if carried else ""),
              file=sys.stderr)
    # НЕ внутри else выше: состояние БД не имеет отношения к факту
    # существования проекта.
    if pp.existing_lockfile_path is None:
        pp.lockfile_path.write_text("")
        print(f"[proj] {projname}: lock created "
              f"({pp.lockfile_path.name}, no target repo yet)",
              file=sys.stderr)
    else:
        print(f"[proj] {projname}: lock exists, untouched")
    return pp


def _validate_target(root_str: str) -> Path:
    """PROJPATH обязателен: пустая строка резолвится в cwd, то есть
    молча делает целевым репозиторием сам инструмент."""
    if not root_str.strip():
        sys.exit("ERROR: PROJPATH is required for attach "
                 "(empty would resolve to cwd — no silent default)")
    root = Path(root_str).resolve()
    if not root.is_dir():
        sys.exit(f"ERROR: {root} is not a directory")
    home = ProjectPaths.global_home_path
    if root == home or home in root.parents:
        sys.exit(f"ERROR: target repo can't be inside the checking utility: "
                 f"{root} is under {home}")
    return root


def _verify_attachment(pp: ProjectPaths) -> list[str]:
    """Сверка БД ↔ репозиторий перед сменой current. Ничего не пишет."""
    problems: list[str] = []
    repo = pp.repo_path                    # init-only -> громкий отказ с attach-подсказкой
    load_db(pp.db_path)               # читаем ЦЕЛЕВОЙ проект, не текущий
    roots = db.get_project_paths()
    if not roots:
        problems.append(f"{pp.db_path.name}: projpaths пуст — "
                        f"make ai-global-attach PROJPATH=<dir> PROJNAME={pp.name}")
    elif {Path(r).resolve() for r in roots} != {repo}:
        problems.append(f"projpaths != lock: db={roots}, lock={repo}")
    alive = {r["name"] for r in db.get_project_files(include_excluded=True)}
    missing = sorted(n for n in alive if not (repo / n).is_file())
    if missing:
        problems.append(f"{len(missing)} inventory file(s) missing on disk: "
                        f"{brief_list(missing)}")
    extra = sorted(set(scan_project(repo)) - alive)
    if extra:
        problems.append(f"{len(extra)} file(s) on disk not in inventory: "
                        f"{brief_list(extra)}")
    return problems


def attach(root_str: str, projname: str) -> None:
    root = _validate_target(root_str)
    if not root.is_dir():
        sys.exit(f"ERROR: {root} is not a directory")
    init(projname)                          # каталоги + БД + lock.<name> (пустой)
    pre = ProjectPaths(name=projname)       # pre-attach: пути тула, репо нет
    pre.lockfile_path.write_text(str(root) + "\n")
    pp = ProjectPaths.from_lock(pre.lockfile_path)   # post-attach: объект = состояние лока
    _make_current(pp)
    refresh()
    print(f"[proj] attached {projname}: root={root} db={pp.db_path.name}",
          file=sys.stderr)
    

# ── real: attach files ────────────────────────────────────────────
def _make_current(pp: ProjectPaths) -> None:
    """Ровно один lock.current.*: этот повышаем, остальные понижаем."""
    for other in ProjectPaths.all():
        if other.name != pp.name and other.current_lockfile_path.exists():
            other.current_lockfile_path.rename(other.lockfile_path)
    if not pp.current_lockfile_path.exists():
        pp.lockfile_path.rename(pp.current_lockfile_path)
    pp.current_lockfile_path.write_text(str(pp.repo_path) + "\n")


def refresh(*, force: bool = False) -> None:
    """Пересканировать ТЕКУЩИЙ проект. db-слой везде опирается на
    current, поэтому refresh намеренно без параметра."""
    pp = ProjectPaths.current()
    load_db(pp.db_path)
    db.report_params_drift() 
    
    scanned = scan_modules(pp.repo_path)
    real = {n: p for n, p in scanned.items()
            if n != MODULE_ROOT}
    named = [m["name"] for m in db.proj_modules(pp.name)
                if m["name"] != MODULE_ROOT
                and m["name"] != db.AST_SYSTEM_SCOPE
                and not m.get("excl")]
    if not real and named:
        sys.exit(f"ERROR: {pp.name}: scan of {pp.repo_path} found no "
                    f"modules, but the project has {len(named)} named "
                    f"module(s) ({', '.join(named[:5])}). Refusing to "
                    f"relabel them into '.' — wrong PROJPATH?")
    db.set_project_paths([str(pp.repo_path)], pp.name)
    db.projmodules_sync(scanned, pp.name)
    db.projcategories_sync(pp.name)

    c = db.projfiles_sync(scan_project(pp.repo_path))

    lk = parsedepends.sync()
    print(f"[proj] {pp.name}: links +{lk['added']} -{lk['deleted']}",
          file=sys.stderr)

    if force:
            purged = db.projfiles_purge_deleted()
            if purged:
                print(f"[proj] {pp.name}: purged {purged} del=1 file(s) from DB",
                      file=sys.stderr)

    print(f"[proj] {pp.name}: +{c['added']} added, {c['restored']} restored, "
          f"{c['retyped']} retyped, {c['deleted']} deleted", file=sys.stderr)


def use(projname: str, 
        *, 
        force: bool = False) -> None:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", projname):
        sys.exit(f"ERROR: PROJNAME is required for ai-global-use "
                 f"(got {projname!r}); attached: make ai-global-list")
    pp = ProjectPaths.by_name(projname)
    problems = _verify_attachment(pp)
    if problems:
        for p in problems:
            print(f"[proj] {pp.name}: {p}", file=sys.stderr)
        if not force:
            sys.exit(f"ERROR: {pp.name}: DB and repo disagree — not switching.\n"
                     f"       FORCE=1 to switch anyway, then make ai-proj-refresh")
        print(f"[proj] {pp.name}: FORCE=1 — switching despite drift", file=sys.stderr)
    _make_current(pp)
    db.report_params_drift()

    db.projcategories_sync(pp.name)

    print(f"[proj] current: {pp.name}")


def list_all() -> None:
    rows = ProjectPaths.all()
    if not rows:
        print("[proj] nothing attached")
        return
    for pp in rows:
        mark = "*" if pp.current_lockfile_path.exists() else " "
        print(f"{mark} {pp.name:<16} {pp.repo_path}")


def delete(projname: str) -> None:
    """Удаляет всё, что от проекта осталось: каталоги, БД (+WAL),
    бэкапы, lock. Работает при ЛЮБОМ состоянии реестра — полу-созданный
    проект (БД без лока) удаляется так же. 'not attached' не причина
    для отказа: cleanup и нужен, когда реестр рассогласован."""
    if not re.fullmatch(r"[A-Za-z0-9_-]+", projname):
        sys.exit(f"ERROR: invalid PROJNAME {projname!r}")
    pp = ProjectPaths(name=projname)
    was_current = pp.current_lockfile_path.exists()

    lock = pp.existing_lockfile_path
    repo = None
    if lock is not None:
        repo = ProjectPaths.from_lock(lock).targetrepo_path
    if repo is not None:
        gitutil.remove_ast_checkout(repo, projname)   # worktree в целевом репо

    removed: list[str] = []
    for d in (pp.report_path, pp.mergearea_path, pp.astcheckout_path,
              pp.migration_backup_path, pp.backup_path):
        if d.exists():
            shutil.rmtree(d, ignore_errors=True)
            removed.append(str(d))
    if repo is not None:
        gitutil.git_in(repo, "worktree", "prune", check=False)
    for suffix in ("", "-wal", "-shm"):
        q = pp.db_path.with_name(pp.db_path.name + suffix)
        if q.exists():
            q.unlink()
            removed.append(q.name)
    for lf in (pp.current_lockfile_path, pp.lockfile_path):
        if lf.exists():
            lf.unlink()
            removed.append(lf.name)

    if not removed:
        print(f"[proj] {projname}: nothing to delete")
        return
    for r in removed:
        print(f"[proj] removed {r}")
    if was_current:
        print(f"[proj] WARNING: удалён ТЕКУЩИЙ проект {projname}; "
              f"текущего больше нет — make ai-proj-use PROJNAME=<proj> "
              f"или make ai-global-attach …", file=sys.stderr)


def list_modules() -> None:
    """Рабочий набор модулей ТЕКУЩЕГО прикрепления — тот же список,
    что видят check/fix/doxy. Реестр (с excl/del) — не отсюда."""
    pp = ProjectPaths.current_or_none()
    if pp is None:
        print("[proj] no current project — make ai-global-use PROJNAME=<proj>",
              file=sys.stderr)
        return
    load_db(pp.db_path)          # ДО discover_modules: он читает projmodules
    try:
        names = discover_modules()
    except RuntimeError as exc:  # «has no modules» — сообщением, не трейсбеком
        sys.exit(f"ERROR: {exc}")
    for name in names:
        print(name)
        

def recreatedb(config_file: str = "") -> None:
    """Пересобрать ШАБЛОН check.db из config/check.sql + сид, затем
    опционально накатить дамп конфига. Проектные БД не трогаются."""

    tpl = ProjectPaths.global_initdb_path
    if tpl.is_file():
        bkp = ProjectPaths.backup_path_for(tpl)
        bkp.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        dst = bkp / f"{tpl.stem}_{ts}{tpl.suffix}"
        shutil.copy2(tpl, dst)
        print(f"[proj] template backed up: {dst}", file=sys.stderr)
        # WAL: удалить ВСЕ три файла. Свежий .db рядом со старым -wal
        # SQLite прочитает как повреждённый/воскресившийся.
        for suffix in ("", "-wal", "-shm"):
            p = tpl.with_name(tpl.name + suffix)
            if p.exists():
                p.unlink()
    load_db(tpl)
    db.report_params_drift()

    print(f"[proj] template rebuilt: {tpl.name} "
          f"(schema v{db.SCHEMA_VERSION})", file=sys.stderr)
    
    if config_file:
        p = Path(config_file).resolve()
        if not p.is_file():
            sys.exit(f"ERROR: config dump not found: {p}")
        db.restore_config_sql(p.read_text(encoding="utf-8"))
        print(f"[proj] config applied: {p.name}", file=sys.stderr)


def arch(out: str = "") -> None:
    """Упаковать отчёты ТЕКУЩЕГО проекта. Путь берётся из paths,
    здесь не собирается: reports/<proj> — единственный владелец.
    Архив кладётся ВНЕ reports/, иначе следующий прогон упакует
    предыдущий архив внутрь себя."""
    pp = ProjectPaths.current()
    src = pp.report_path
    if not src.is_dir() or not any(src.iterdir()):
        print(f"[proj] {pp.name}: nothing to archive ({src})")
        return
    dst = (Path(out).resolve() if out
           else ProjectPaths.global_home_path / f"{pp.name}-reports.tar.zst")
    dst.parent.mkdir(parents=True, exist_ok=True)
    # tar, а не tarfile: zstd в stdlib появился только в 3.14
    subprocess.run(["tar", "-C", str(src.parent), "--zstd",
                    "-cf", str(dst), pp.name], check=True)
    print(f"[proj] {pp.name}: {dst} ({dst.stat().st_size:,} bytes)")


# ── CLI ───────────────────────────────────────────────────────────
def _run(args) -> int:
    if args.cmd == "init":
        init(args.name)
    elif args.cmd == "attach":
        attach(args.root, args.name)
    elif args.cmd == "use":
        use(args.name)
    elif args.cmd == "delete":
        delete(args.name)
    elif args.cmd == "refresh":
        refresh(force=args.force)
    elif args.cmd == "list":
        list_all()
    elif args.cmd == "list-modules":
        list_modules()
    elif args.cmd == "recreatedb":
        recreatedb(args.config)
    elif args.cmd == "arch":
        arch(args.out)
    else:
        sys.exit(f"ERROR: unknown command {args.cmd!r}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="project lifecycle")
    sub = ap.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("attach", help="init + lock + scan repo")
    a.add_argument("root")
    a.add_argument("name")

    u = sub.add_parser("use", help="switch current project")
    u.add_argument("name")
    u.add_argument("--force", action="store_true")

    d = sub.add_parser("delete", help="wipe project dirs (runsdata kept)")
    d.add_argument("name")

    r = sub.add_parser("refresh", help="re-scan current project")
    r.add_argument("--force", action="store_true",
               help="purge del=1 files from DB before rescan")
    sub.add_parser("list", help="all attached projects, current marked")
    sub.add_parser("list-modules", help="modules of current project")

    r = sub.add_parser("recreatedb", help="rebuild template check.db from check.sql")
    r.add_argument("config", nargs="?", default="", help="optional config dump .sql")

    ar = sub.add_parser("arch", help="pack current project's reports into tar.zst")
    ar.add_argument("out", nargs="?", default="",
               help="output file (default: <proj>-reports.tar.zst in tool root)")

    i = sub.add_parser("init", help="create project: dirs + DB + empty lock")
    i.add_argument("name")

    return _run(ap.parse_args())


if __name__ == "__main__":
    raise SystemExit(main())
