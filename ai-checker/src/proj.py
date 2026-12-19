"""Project lifecycle: ensure / attach / switch / list / delete.
Ни одного пути руками: всё берётся из paths.ProjectPaths."""
from __future__ import annotations

import re
import shutil
import sys
from pathlib import Path

import db
from paths import ProjectPaths


def _classify(rel: Path, ext_map: dict[str, str], name_map: dict[str, str],
              excl_dirs: set[str], excl_files: set[str]) -> str | None:
    if any(p in excl_dirs or p.startswith(".") for p in rel.parts):
        return None
    if len(rel.parts) == 1 and rel.name in excl_files:
        return None
    # Type only: exact name first (Makefile), then extension. Whether a
    # file is a test is the user's call, never inferred from directories.
    return name_map.get(rel.name) or ext_map.get(rel.suffix.lower())


def init(projname: str, root: Path | None = None) -> ProjectPaths:
    """Формальное действие: каталоги + клон БД из шаблона. Идемпотентно.
    root=None — проект уже прикреплён, берём путь из lock."""
    pp = (ProjectPaths(name=projname, targetrepo_path=root.resolve())
          if root else ProjectPaths.by_name(projname))
    pp.mkdirs()
    if not pp.db_path.is_file():
        import projapply
        projapply.apply_one(pp.global_initdb_path, pp.db_path)
        print(f"[proj] cloned template -> {pp.db_path.name}", file=sys.stderr)
    return pp


def attach(root_str: str, projname: str) -> None:
    """Реальное действие: init(ensure) + lock + скан репозитория."""
    root = Path(root_str).resolve()
    if not root.is_dir():
        sys.exit(f"ERROR: {root} is not a directory")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", projname):
        sys.exit(f"ERROR: invalid PROJNAME {projname!r}")
    pp = init(projname, root)
    _make_current(pp)
    db.point_at_lock()
    with db.use_db(pp.db_path):
        db.set_project_paths([str(root)], pp.name)
    refresh(pp)


def _make_current(pp: ProjectPaths) -> None:
    """Ровно один lock.current.*: остальные понижаем до lock.*."""
    for other in ProjectPaths.all():
        if other.name == pp.name:
            continue
        if other.current_lockfile_path.exists():
            other.current_lockfile_path.rename(other.lockfile_path)
    pp.current_lockfile_path.write_text(str(pp.targetrepo_path) + "\n")


def use(projname: str) -> None:
    pp = ProjectPaths.by_name(projname)
    _make_current(pp)
    db.point_at_lock()
    print(f"[proj] current: {pp.name}")


def list_all() -> None:
    for pp in ProjectPaths.all():
        mark = "*" if pp.current_lockfile_path.exists() else " "
        print(f"{mark} {pp.name:<16} {pp.targetrepo_path}")


def delete(projname: str) -> None:
    """Стирает каталоги проекта. runsdata (БД + бэкапы) — НИКОГДА."""
    pp = ProjectPaths.by_name(projname)
    import gitutil
    gitutil.remove_ast_checkout(pp.targetrepo_path, pp.name)
    for d in (pp.report_path, pp.mergearea_path,
              pp.astcheckout_path, pp.migration_backup_path):
        if d.exists():
            shutil.rmtree(d, ignore_errors=True)
            print(f"[proj] removed {d}")
    print(f"[proj] {pp.name}: DB kept at {pp.db_path}")


def scan_project(root: Path) -> dict[str, str]:
    if not root.is_dir():
        return {}
    ext_map = db.file_type_by_ext()
    name_map = db.file_type_by_name()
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
    """name -> relativepath. MODULE_ROOT — когда подмодулей нет."""
    excl_dirs, _ = db.proj_excludes()
    mods = {p.name: p.name for p in sorted(root.iterdir())
            if p.is_dir() and not p.name.startswith(".")
            and p.name not in excl_dirs and (p / "src").is_dir()}
    return mods or {ProjectPaths.MODULE_ROOT: ProjectPaths.MODULE_ROOT}


def refresh(project: str | None = None) -> None:
    db.point_at_lock()
    proj = project or db.get_current_project()
    if not proj:
        sys.exit("[ai-proj] no lock file; make ai-proj-attach-<name> first")
    paths = db.get_project_paths()
    if not paths:
        sys.exit(f"[ai-proj] no projpaths rows for {proj}")
    scanned: dict[str, str] = {}
    for root in paths:
        scanned.update(scan_project(Path(root)))
        modules: dict[str, str] = {}

    for root in paths:
        modules.update(scan_modules(Path(root)))
        scanned.update(scan_project(Path(root)))
    _mc = db.projmodules_sync(modules)
    c = db.projfiles_sync(scanned)

    print(f"[ai-proj] {proj}: +{c['added']} added, {c['restored']} restored, "
          f"{c['retyped']} retyped, {c['deleted']} deleted, "
          f"{len(scanned)} active")
        