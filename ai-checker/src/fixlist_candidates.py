"""Print finding keys eligible for fix/propose, for shell completion.
Usage: fixlist_candidates.py [module]
Output: one key per line, '<runid>/<chunk>/<local>', sorted.
Never fails: completion must not break the shell — errors to stderr,
exit code always 0.
"""
from __future__ import annotations

import argparse
import sys

import db
import db.conf
from db.bootstrap import load_db
from paths import ProjectPaths

ELIGIBLE = {db.conf.STATUS_ADDED, db.conf.STATUS_PROPOSED,
            db.conf.STATUS_ANALYZE, db.conf.STATUS_NO_ACTION}


def _run(args) -> int:
    try:
        pp = ProjectPaths.current_or_none()
        if pp is None:
            print("[fixlist] no current project", file=sys.stderr)
            return 0
        load_db(pp.db_path)          # ДО list_issues: он читает БД
        rows = db.list_issues(module=args.module, latest_only=True)
        keys = sorted(f"{r['check_runid']}/{r['chunk_id']}/{r['local_id']}"
                      for r in rows if r["status"] in ELIGIBLE)
        if keys:
            print("\n".join(keys))
    except Exception as exc:  # noqa: BLE001
        print(f"[fixlist] warn: {exc}", file=sys.stderr)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("module", nargs="?", help="restrict to one module")
    return _run(ap.parse_args())


if __name__ == "__main__":
    raise SystemExit(main())
