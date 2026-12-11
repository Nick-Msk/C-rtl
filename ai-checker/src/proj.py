"""Project file inventory: walk the filesystem, call db helpers.
Dictionaries (extension->type, default exclusions) live in db.py and
are seeded into projfiletypes / projdefexclude; no SQL in this module.
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

import db
import db_propagation
from common import AI_ROOT


def _classify(rel: Path, ext_map: dict[str, str], name_map: dict[str, str],
              excl_dirs: set[str], excl_files: set[str]) -> str | None:
    if any(p in excl_dirs or p.startswith(".") for p in rel.parts):
        return None
    if len(rel.parts) == 1 and rel.name in excl_files:
        return None
    # Type only: exact name first (Makefile), then extension. Whether a
    # file is a test is the user's call, never inferred from directories.
    return name_map.get(rel.name) or ext_map.get(rel.suffix.lower())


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


def list_modules() -> None:
    """Print module names from current project's DB (one per line)."""
    db.point_at_lock()
    proj = db.get_current_project()
    if not proj:
        return
    for m in db.proj_modules():
        print(m["name"])


def attach(root: str | Path, name: str = "") -> None:
    raw = str(root).strip()
    if not raw:
        sys.exit("[ai-proj] usage: make ai-proj-attach PROJPATH=<dir> [NAME=<name>]")
    root = Path(raw).expanduser().resolve()
    if not root.is_dir():
        sys.exit(f"[ai-proj] not a directory: {root}")
    name = (name or root.name).strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name):
        sys.exit(f"[ai-proj] bad project name {name!r} (from {root}); "
                 f"pass NAME=<identifier>")
    path = db.project_db_path(name)
    with db.use_db(path):
        with db.connect():
            pass                      # first touch: schema + all seeds
        ddl = db_propagation.carry_ddls(db.main_db_path())
        if any(ddl.values()):
            print("[ai-proj] carried ddl: "
                  + ", ".join(f"{k}={v}" for k, v in sorted(ddl.items()) if v))
        carried = db_propagation.carry_config_from(db.main_db_path())
        db.set_project_paths([str(root)])
    for lf in AI_ROOT.glob("lock.*"):  # exactly ONE current project
        lf.unlink()
    (AI_ROOT / f"lock.{name}").write_text(str(root) + "\n", encoding="utf-8")
    print(f"[ai-proj] attached {name}: root={root} db={path} lock=lock.{name}")
    if carried:
        print("[ai-proj] carried from check.db: "
              + ", ".join(f"{k}={v}" for k, v in sorted(carried.items())))
    refresh(name)

def detach() -> None:
    locks = sorted(AI_ROOT.glob("lock.*"))
    if not locks:
        print("[ai-proj] no lock file", file=sys.stderr)
        return
    for lf in locks:
        lf.unlink()
        print(f"[ai-proj] removed {lf.name}")
    db.point_at_lock()


def scan_modules(root: Path) -> dict[str, str]:
    excl_dirs, _ = db.proj_excludes()
    mods = {p.name: p.name for p in sorted(root.iterdir())
            if p.is_dir() and not p.name.startswith(".")
            and p.name not in excl_dirs and (p / "src").is_dir()}
    return mods or {db.PROJ_MODULE_DEFAULT: db.PROJ_MODULE_DEFAULT}


def _run(args) -> int:
    if args.cmd == "attach":
        attach(args.root, args.name)
    elif args.cmd == "refresh":
        refresh()
    elif args.cmd == "reset":
        detach()
    elif args.cmd == "split":
        import split_common
        split_common.run(args.strategy)
    elif args.cmd == "splits":
        import split_common
        print(", ".join(split_common.available()) or "(none)")
    elif args.cmd == "list-modules":
        list_modules()
    else:
        proj = db.get_current_project()
        if not proj:
            print("[ai-proj] no lock file")
            return 0
        counts: dict[str, int] = {}
        for f in db.get_project_files():
            counts[f["type"]] = counts.get(f["type"], 0) + 1
        print(f"[ai-proj] {proj}: {sum(counts.values())} active file(s): "
              + ", ".join(f"{t}={n}" for t, n in sorted(counts.items())))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="project inventory management")
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("attach", help="attach a project from any path")
    a.add_argument("root", help="project dir, absolute or relative to cwd")
    a.add_argument("name", nargs="?", default="",
                   help="override project name (default: dir basename)")
    sub.add_parser("refresh", help="re-scan projpaths -> projfiles")
    sub.add_parser("reset", help="remove lock file (DB preserved)")
    sub.add_parser("list", help="current project + per-type counts")
    s = sub.add_parser("split", help="assign modules via a strategy")
    s.add_argument("strategy")
    sub.add_parser("splits", help="list available split strategies")
    sub.add_parser("list-modules", help="list modules of current project")
    return _run(ap.parse_args())

if __name__ == "__main__":
    raise SystemExit(main())
