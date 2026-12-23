"""Deliver template changes into project databases.

    make ai-projapply PROJECT=ngutils   # one project
    make ai-projapply                   # every runsdata/check-<name>.db

Source is the template (db.main_db_path()); targets are the per-project
DBs. Per target: carry_ddls (schema) then carry_config_from (config).
Local overrides survive both — that guard lives in db_propagation.
A missing target is an error, never an invitation to create a DB.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import db
import db.propagation
from common import AI_ROOT, rel_display

RUNS = AI_ROOT / "runsdata"
PREFIX = "check-"


def targets(project: str) -> list[Path]:
    """One named DB, or every check-<name>.db with a NON-EMPTY name."""
    if project:
        p = RUNS / f"{PREFIX}{project}.db"
        if not p.is_file():
            sys.exit(f"ERROR: no such database: {rel_display(p)}")
        return [p]
    found = [p for p in sorted(RUNS.glob(f"{PREFIX}*.db"))
             if p.stem[len(PREFIX):]]      # 'check-.db' is not a project
    if not found:
        sys.exit(f"ERROR: no {PREFIX}<name>.db under {rel_display(RUNS)}")
    return found


def apply_one(src: Path, target: Path) -> bool:
    """Point db at the target, carry schema + config. True on success."""
    db.DB_PATH = target
    print(f"\n[apply] === {rel_display(target)} ===", file=sys.stderr)
    try:
        db_propagation.carry_ddls(src)
        stats = db_propagation.carry_config_from(src)
        if stats:
            print("[apply] config: " + ", ".join(
                f"{k}={v}" for k, v in sorted(stats.items())), file=sys.stderr)
        return True
    except Exception as exc:  # noqa: BLE001
        print(f"[apply] FAILED {rel_display(target)}: {exc}", file=sys.stderr)
        return False


def main() -> int:
    ap = argparse.ArgumentParser(description="carry template into project DBs")
    ap.add_argument("--project", default="",
                    help="project name; empty = every check-<name>.db")
    a = ap.parse_args()
    name = a.project.strip()
    if name and ("/" in name or "\\" in name or name in (".", "..")):
        sys.exit(f"ERROR: invalid project name: {name!r}")

    src = db.main_db_path()
    if not src.is_file():
        sys.exit(f"ERROR: template not found: {rel_display(src)}")
    dbs = targets(name)
    print(f"[apply] template: {rel_display(src)}", file=sys.stderr)
    print(f"[apply] targets: {len(dbs)}", file=sys.stderr)

    failed = [p for p in dbs if not apply_one(src, p)]
    print(f"\n[apply] done: {len(dbs) - len(failed)} ok, {len(failed)} failed",
          file=sys.stderr)
    for p in failed:
        print(f"  FAILED {rel_display(p)}", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
