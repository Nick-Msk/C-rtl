"""Deliver template changes into project databases.

    make ai-projapply PROJECT=ngutils   # one project
    make ai-projapply                   # every runsdata/check-<name>.db

Source is the template (db.main_db_path()); targets are the per-project
DBs. Per target: carry_ddls (schema) then carry_config_from (config).
Local overrides survive both — that guard lives in db_propagation.
A missing target is an error, never an invitation to create a DB.
Apply template schema and config to all project databases.
Source is the template (db.main_db_path()); targets are the per-project
databases. Each target is loaded as current for the duration of the
apply operation."""
from __future__ import annotations

import sys
from pathlib import Path

import db
import db.propagation
from common import rel_display
from db.base import DbBase, current, set_current
from paths import ProjectPaths


def apply_one(src: Path, target: Path) -> bool:
    """Load target as current DB, carry schema + config from src.
    True on success."""
    old_db = current() if db._current is not None else None
    
    # Load target as current
    target_db = DbBase(target, ProjectPaths.global_schema_path.read_text(encoding="utf-8"))
    set_current(target_db)
    
    print(f"\n[apply] === {rel_display(target)} ===", file=sys.stderr)
    try:
        db.propagation.carry_ddls(src)
        stats = db.propagation.carry_config_from(src)
        if stats:
            print("[apply] config: " + ", ".join(
                f"{k}={v}" for k, v in sorted(stats.items())), file=sys.stderr)
        return True
    except Exception as exc:  # noqa: BLE001
        print(f"[apply] FAILED {rel_display(target)}: {exc}", file=sys.stderr)
        return False
    finally:
        # Restore previous DB
        if old_db is not None:
            set_current(old_db)


def main() -> int:
    """Apply template to all attached project databases."""
    src = ProjectPaths.global_initdb_path
    if not src.is_file():
        print(f"[apply] ERROR: template not found: {src}", file=sys.stderr)
        return 1
    
    targets = [pp.db_path for pp in ProjectPaths.all()
               if pp.db_path != src and pp.db_path.is_file()]
    if not targets:
        print("[apply] no project databases found", file=sys.stderr)
        return 0
    
    print(f"[apply] template: {src.name}", file=sys.stderr)
    print(f"[apply] targets: {len(targets)} database(s)", file=sys.stderr)
    
    ok = sum(apply_one(src, t) for t in targets)
    print(f"\n[apply] {ok}/{len(targets)} succeeded", file=sys.stderr)
    return 0 if ok == len(targets) else 1


if __name__ == "__main__":
    raise SystemExit(main())
