"""Module-split strategies: dispatcher + contract (mirrors tracker_common).

A strategy is src/split_<name>.py implementing:

    propose(files: list[dict]) -> (modules, assign)
        files   — active inventory rows from db.get_project_files():
                  name/type/module/descr/del/excl/module_excl
        modules — {module_name: relativepath} to create/revive
        assign  — {file_name: module_name}; partial allowed, files
                  not listed keep their current module; '.' resets
                  a pin back to auto-derivation on refresh

Strategies are PURE proposals: they may read the project tree
(db.get_project_paths()) but never write the DB. All persistence
(projmodules_sync + projfiles_assign) happens here, in one place.
"""
from __future__ import annotations

import importlib
import sys

import db
from common import AI_ROOT
from paths import ProjectPaths


def load(name: str):
    mod = importlib.import_module(f"split_{name}")
    if not callable(getattr(mod, "propose", None)):
        raise TypeError(f"split_{name}.propose(files) missing or not callable")
    return mod


def available() -> list[str]:
    return sorted(p.stem[len("split_"):]
                  for p in (AI_ROOT / "src").glob("split_*.py")
                  if p.stem != "split_common")


def run(name: str) -> None:
    db.point_at_lock()
    if not db.get_current_project():
        sys.exit("[ai-proj] no lock file; make ai-proj-attach PROJPATH=<dir> first")
    files = db.get_project_files()
    if not files:
        sys.exit("[ai-proj] empty inventory; make ai-proj-refresh first")
    try:
        strat = load(name)
    except (ImportError, AttributeError, TypeError) as exc:
        sys.exit(f"[ai-proj] unknown split strategy {name!r}: {exc}; "
                 f"available: {', '.join(available()) or '(none)'}")
    modules, assign = strat.propose(files)
    undeclared = set(assign.values()) - set(modules) - {ProjectPaths.MODULE_ROOT}
    if undeclared:
        sys.exit(f"[ai-proj] strategy {name} assigns undeclared modules: "
                 f"{sorted(undeclared)}")
    db.projmodules_sync(modules)
    c = db.projfiles_assign(assign)
    print(f"[ai-proj] split {name}: {len(modules)} module(s), "
          f"{c['moved']} reassigned, {c['kept']} kept")
    