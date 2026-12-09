"""Read-only viewer: one status of one project, with its payload.
Payload by status family:
  proposed-to-fix  cached proposal: diff, subject, cache date
  merged           fix/merge commits + subject + inspect hint
  failed           full reason + next-step guidance
Anything else: plain rows (title, reason, tracker link).
No lock, no writes — safe alongside ai-check/ai-fix.
"""
from __future__ import annotations

import argparse

import db
from common import OUT_ROOT, ROOT


def _remote(row: dict) -> str:
    if not row.get("remote_id"):
        return ""
    tag = "dry" if row.get("remote_dry") else "live"
    return f"    ticket [{tag}]: {row['remote_url'] or row['remote_id']}"


def _indent(text: str, prefix: str) -> None:
    lines = (text or "(none)").splitlines() or ["(none)"]
    print(f"{prefix}{lines[0]}")
    for ln in lines[1:]:
        print(" " * len(prefix) + ln)


def _print_proposed(row: dict) -> None:
    from fix import make_diff  # heavy import only where needed
    prop = db.load_proposal(OUT_ROOT / row["report_rel"], row["chunk_key"])
    if prop is None:
        print("    proposal: (none cached)")
        return
    edits = [(ROOT / e["file"], e["old_snippet"], e["new_snippet"],
              int(e.get("count", 1))) for e in prop["edits"]]
    print(f"    cached {prop['dt']}  fix_runid={prop['fix_runid']}  "
          f"subject: {prop['commit_subject'] or '(none)'}")
    for line in make_diff(edits).splitlines():
        print(f"    {line}")
    print(f"    commit: make ai-fix-commit-{row['project']} "
          f"FIXLIST=\"{row['key']}\"")


def _print_merged(row: dict) -> None:
    print(f"    fix commit:   {row['fix_commit'] or '(none)'}")
    print(f"    merge commit: {row['merge_commit'] or '(none)'}")
    if row["fix_subject"]:
        print(f"    subject:      {row['fix_subject']}")
    if row["merge_commit"]:
        print(f"    inspect:      git show {row['merge_commit']}")


def _print_failed(row: dict) -> None:
    _indent(row["reason"], "    reason: ")
    props = db.status_proposals(row["status"], project=row["project"],
                                keys=row["key"])
    if props:
        _indent(props, "    next:   ")


_PAYLOAD = {
    "proposed-to-fix": _print_proposed,
    "merged": _print_merged,
    "failed": _print_failed,
}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--project", default="",
                    help="project name; empty = every project")
    ap.add_argument("--status", required=True)
    ap.add_argument("--all-runs", action="store_true",
                    help="include superseded reports (default: latest only)")
    args = ap.parse_args()
    rows = db.list_issues(project=args.project or None,
                          status=args.status,
                          latest_only=not args.all_runs)
    scope = args.project or "all projects"
    if not rows:
        print(f"{scope}: no '{args.status}' issues "
              f"({'latest report' if not args.all_runs else 'any report'})")
        return 0
    print(f"{scope}: {len(rows)} '{args.status}' issue(s)")
    payload = _PAYLOAD.get(args.status)
    for r in rows:
        print(f"\n  {r['key']}  [{r['section']}] {r['title']}")
        rem = _remote(r)
        if rem:
            print(rem)
        if payload is not None:
            payload(r)
        elif r.get("reason"):
            _indent(r["reason"], "    reason: ")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
