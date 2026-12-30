"""Record a human decision on issues, selected by FIXLIST.

Uses the SAME key filter as ai-fix (common.parse_fixlist), so
'93/1/2' means exactly what ai-status prints.
"""
from __future__ import annotations

import argparse
import sys

import db
import gitutil
from db import conf as db_conf
from db import transition_state_machine as db_status
from db.bootstrap import load_db
from paths import ProjectPaths


def _discard_git(r: dict) -> None:
    """A rejected fix must not leave a branch + worktree behind."""
    pp = ProjectPaths.current()
    try:
        chunk, local = int(r["chunk_id"]), int(r["local_id"])
    except (ValueError, TypeError):
        chunk, local = 0, 0
    fix = gitutil.FixTreeId(pp, r["module"], r["check_runid"],
                            chunk, local,
                            fix_runid=r.get("fix_runid", 0))
    if fix.discard(force=True):
        print(f"         discarded {r['fix_branch']} + worktree")
    else:
        print(f"  warn: cannot delete branch {r['fix_branch']}",
              file=sys.stderr)

def run(args) -> int:
    # Full keys are globally unique: an operation must see ALL runs.
    # latest_only is a VIEW default, not an operation scope — otherwise
    # ancient 'fixed' issues are invisible here while ai-merge queues them.

    rows = db.list_issues(module=args.module, latest_only=False)

    matcher = db.fixlist_matcher(args.only or "", module=args.module)
    if matcher is not None:
        rows = [r for r in rows
                if matcher((r["check_runid"], r["chunk_id"], r["local_id"]))]
    if not rows:
        print("no issues match"
              + (f" FIXLIST={args.only!r}" if args.only else "")
              + (f" in module '{args.module}'" if args.module else ""),
              file=sys.stderr)
        return 1

    # Bulk guard: '*' across every module is almost never intended.
    if len(rows) > 1 and not args.module and not args.all_modules:
        print(f"refusing to change {len(rows)} issues across ALL modules; "
              f"pass --module NAME or --all-modules", file=sys.stderr)
        return 1

    rc = 0
    for r in rows:
        # A hand-merged fix must be RECORDED, not rejected: marking it
        # rejected would lie about history, and -D would drop the label.
        if (args.status == db_conf.STATUS_REJECTED 
                and r["fix_commit"]
                and gitutil.commit_exists(r["fix_commit"])
                and gitutil.is_ancestor(r["fix_commit"])):
            print(f"{r['module']:<8} {r['key']:<14} already in HEAD — "
                  f"run ai-merge to record it", file=sys.stderr)
            try:
                import tracker_common
                if args.status == db_conf.STATUS_ADDED:
                    tracker_common.reopen_ticket(r["id"], args.reason)
                else:
                    tracker_common.close_decision_ticket(
                        r["id"], args.status, args.reason, args.comment)
            except Exception as exc:  # noqa: BLE001
                print(f"  warn: tracker notify failed: {exc}", file=sys.stderr)
            rc = 1
            continue
        with db.connect() as con:
            ok, msg = db_status.decide(con, r["check_runid"], r["chunk_id"],
                                       r["local_id"], args.status, args.reason)
        if not ok:
            print(f"{r['module']:<8} {r['key']:<14} {msg}", file=sys.stderr)
            rc = 1
            continue
        print(f"{r['module']:<8} {r['key']:<14} {msg}")

        try:
            import tracker_common
            if args.status == db_conf.STATUS_REJECTED:
                body = f"**ai-checker: {args.status}**\n\n"
                if args.reason:
                    body += f"**Reason:** {args.reason}\n\n"
                if args.comment:
                    body += f"**Comment:** {args.comment}\n"
                tracker_common.close_merged_ticket(r["id"], body,
                                                   label=args.status)
            else:
                body = args.reason or ""
                if args.comment:
                    body += f"\n\n**Comment:** {args.comment}"
                tracker_common.comment_status(r["id"], args.status, body)
        except Exception as exc:  # noqa: BLE001
            print(f"  warn: tracker notify failed: {exc}", file=sys.stderr)

        if args.status == db_conf.STATUS_REJECTED and r["fix_branch"]:
            _discard_git(r)
    return rc


def _run(args) -> int:
    pp = ProjectPaths.current_or_none()
    if pp is None:
        sys.exit("ERROR: no current project; "
                 "make ai-global-attach PROJPATH=<dir> PROJNAME=<name>")
    load_db(pp.db_path)
    return run(args)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])

    ap.add_argument("--status", required=True,
                    choices=["rejected", "no-action", "added"])
    ap.add_argument("--only", default="", help="FIXLIST, same syntax as ai-fix")
    ap.add_argument("--module", help="restrict to one module")
    ap.add_argument("--reason", default="")
    ap.add_argument("--all-modules", action="store_true",
                    help="allow a bulk change across every module")
    ap.add_argument("keys", nargs="*",
                    help="positional full keys (shorthand for --only)")
    ap.add_argument("--comment", default="",
                help="extra comment attached when closing the ticket")
    
    args = ap.parse_args()
    if args.keys and not args.only:
        args.only = ",".join(args.keys)     # backward compat: decide.py 93/1/2
    if not args.only:
        ap.error("need FIXLIST (--only) or positional keys")
    return _run(args)


if __name__ == "__main__":
    raise SystemExit(main())
