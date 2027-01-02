"""Automatic SQLite schema promotion via migration/<from>_to_<to>_*.py scripts."""
from __future__ import annotations

import argparse
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

from db import conf
from paths import ProjectPaths

_MIG_RE = re.compile(r"^(\d+)_to_(\d+)_.*\.py$")


def discover_migrations(max_ver: int) -> dict[int, tuple[int, Path]]:
    """Return {from_ver: (to_ver, script_path)} for *.py migrations up to max_ver."""
    steps: dict[int, tuple[int, Path]] = {}
    mig_dir = ProjectPaths.global_migration_path
    if not mig_dir.is_dir():
        return steps
    for path in sorted(mig_dir.iterdir()):
        if not path.is_file():
            continue
        m = _MIG_RE.match(path.name)
        if not m:
            continue
        src_v, dst_v = int(m.group(1)), int(m.group(2))
        if src_v >= max_ver:
            continue
        if dst_v != src_v + 1:
            sys.exit(f"ERROR: non-sequential migration {path.name} ({src_v} -> {dst_v})")
        if src_v in steps:
            sys.exit(f"ERROR: duplicate migration from v{src_v}: "
                     f"{steps[src_v][1].name} and {path.name}")
        steps[src_v] = (dst_v, path)
    return steps


def get_user_version(db_path: Path) -> int:
    with sqlite3.connect(db_path) as con:
        return int(con.execute("PRAGMA user_version").fetchone()[0])


def resolve_db_path(name: str) -> Path:
    """Accept project name ('ngutils'), 'check-ngutils.db', or explicit file path."""
    p = Path(name)
    if p.is_file():
        return p.resolve()
    if name.endswith(".db"):
        cand = ProjectPaths.global_runs_path / name
        if cand.is_file():
            return cand
    else:
        cand = ProjectPaths(name=name).db_path
        if cand.is_file():
            return cand
    sys.exit(f"ERROR: database not found for {name!r} in "
             f"{ProjectPaths.global_runs_path}")


def promote_one(db_path: Path, target_ver: int,
                steps: dict[int, tuple[int, Path]]) -> None:
    cur_ver = get_user_version(db_path)
    if cur_ver == target_ver:
        print(f"[autopromote] {db_path.name}: already at v{cur_ver}")
        return
    if cur_ver > target_ver:
        sys.exit(f"ERROR: {db_path.name} is at v{cur_ver} > target v{target_ver} "
                 f"(downgrade is not supported)")

    print(f"[autopromote] {db_path.name}: v{cur_ver} -> v{target_ver}")
    while cur_ver < target_ver:
        if cur_ver not in steps:
            sys.exit(f"ERROR: {db_path.name}: missing .py migration from v{cur_ver} "
                     f"(to reach target v{target_ver})")
        next_ver, script = steps[cur_ver]
        print(f"[autopromote]   running {script.name} ...")
        res = subprocess.run(
            [sys.executable, str(script), str(db_path)],
            cwd=str(ProjectPaths.global_home_path),
            check=False,
        )
        if res.returncode != 0:
            sys.exit(f"ERROR: migration {script.name} failed with exit code {res.returncode}")

        after_ver = get_user_version(db_path)
        if after_ver != next_ver:
            sys.exit(f"ERROR: {script.name} finished, but PRAGMA user_version is "
                     f"{after_ver} (expected {next_ver})")
        cur_ver = after_ver

    print(f"[autopromote] {db_path.name}: done (v{cur_ver})")
    
    if target_ver == conf.SCHEMA_VERSION:
        validate_schema(db_path)


def validate_schema(db_path: Path) -> None:
    validator = ProjectPaths.global_migration_path / "schema_validate.py"
    if not validator.is_file():
        return
    print(f"[autopromote] {db_path.name}: validating schema against check.sql ...")
    res = subprocess.run(
        [sys.executable, str(validator), str(db_path),
         "--sql", str(ProjectPaths.global_schema_path), "--ddl-only"],
        cwd=str(ProjectPaths.global_home_path),
        check=False,
    )
    if res.returncode != 0:
        sys.exit(f"ERROR: schema validation failed for {db_path.name} "
                 f"(consider running: uv run python migration/refill.py {db_path.name})")



def main() -> int:
    ap = argparse.ArgumentParser(
        description="Promote SQLite database(s) through Python migration scripts."
    )
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--init", action="store_true",
                   help="promote template runsdata/check.db only")
    g.add_argument("--db", default="",
                   help="promote specific DB (project name, check-<name>.db, or path)")
    g.add_argument("--all", action="store_true",
                   help="promote template check.db and all check-*.db")
    ap.add_argument("--vers", type=int, default=conf.SCHEMA_VERSION,
                    help=f"target schema version (default: conf.SCHEMA_VERSION={conf.SCHEMA_VERSION})")
    args = ap.parse_args()

    target_ver = args.vers
    steps = discover_migrations(target_ver)

    targets: list[Path] = []
    if args.init:
        tpl = ProjectPaths.global_initdb_path
        if not tpl.is_file():
            sys.exit(f"ERROR: template DB not found: {tpl}")
        targets.append(tpl)
    elif args.db:
        targets.append(resolve_db_path(args.db))
    elif args.all:
        tpl = ProjectPaths.global_initdb_path
        if tpl.is_file():
            targets.append(tpl)
        pat = f"{ProjectPaths.global_db_prefix}*.db"
        targets.extend(sorted(ProjectPaths.global_runs_path.glob(pat)))

    for db_path in targets:
        promote_one(db_path, target_ver, steps)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
