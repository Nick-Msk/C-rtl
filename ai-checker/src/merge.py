"""Close the loop: merge ai-checker fix branches, record 'merged'.

Two phases, always in this order:
  reconcile — branch already an ancestor of HEAD -> record merged
  merge     — branch not yet in HEAD -> git merge --no-ff, then record
Reconciliation runs first so a hand-merged branch is never re-merged.
"""
from __future__ import annotations

import argparse
import re
import sys

import db
import gitutil
from common import acquire_lock, release_lock
from db.bootstrap import load_db
from paths import ProjectPaths


def _key(r: dict) -> str:
    return f"{r['runid']}/{r['chunk_id']}/{r['local_id']}"


def _notify_merged(r: dict, sha: str, base: str,
                   msg: str = "", how: str = "ai-merge") -> None:
    body = (f"Merged into `{base}` as `{sha}` via {how} "
            f"(ai-checker key `{_key(r)}`).")
    if msg:
        quoted = "\n".join(f"> {ln}" for ln in msg.splitlines())
        body += f"\n\n**Merge commit message:**\n{quoted}\n"
    try:
        import tracker_common
        tracker_common.close_merged_ticket(r["id"], body)
    except Exception as exc:  # noqa: BLE001
        print(f"  warn: tracker close failed: {exc}", file=sys.stderr)


def _cleanup_fix(r: dict, br: str, args) -> None:
    """Unmount worktree, then delete branch. Silent when already gone."""
    
    if args.keep or not br:
        return
    by_branch, _ = gitutil.worktree_map()
    wt = by_branch.get(br)
    if wt is not None:
        gitutil.remove_worktree_at(wt)
    if gitutil.branch_exists(br) and not gitutil.delete_branch(br):
        print(f"  warn: cannot delete branch {br}", file=sys.stderr)


def _upstream(base: str) -> str | None:
    """'origin/master' for a local base that tracks a remote, else None."""

    res = gitutil.git("rev-parse", "--quiet", "--abbrev-ref",
                      f"{base}@{{upstream}}", check=False)
    up = res.stdout.strip() if res.returncode == 0 else ""
    return up if "/" in up else None


def _contains(fix_sha: str, ref: str) -> bool:
    return gitutil.git("merge-base", "--is-ancestor", fix_sha, ref,
                       check=False).returncode == 0


def _merge_info(fix_sha: str, ref: str) -> tuple[str, str]:
    """(short sha, full message) of the commit that introduced the fix
    into ref: oldest merge on the ancestry path; ff/direct → the fix
    commit itself."""

    res = gitutil.git("rev-list", "--ancestry-path", "--merges",
                      f"{fix_sha}..{ref}", check=False)
    merges = res.stdout.split() if res.returncode == 0 else []
    sha = merges[-1] if merges else fix_sha
    short = gitutil.git("rev-parse", "--short", sha).stdout.strip()
    msg = gitutil.git("log", "-1", "--format=%B", sha).stdout.strip()
    return short, msg


def run(args) -> int:
    latest_only = not args.all_baselines
    rows = db.fixed_issues(args.module, latest_only=latest_only)
    if args.only:
        ids = db.fixlist_select(args.module, args.only)
        if ids is None:
            raise RuntimeError(f"ERROR: cannot parse --key {args.only!r}")
        keep = set(ids)
        rows = [r for r in rows if r["id"] in keep]
        if not rows:
            print(f"[ai-merge] nothing matches --key {args.only!r}")
            return 0

    if not rows:
        print("nothing awaiting merge")
        return 0
    base = gitutil.git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    if base == "HEAD":
        sys.exit("ERROR: detached HEAD, checkout a branch first")
    print(f"[ai-merge] base={base}  {len(rows)} fixed issue(s)")

    upstream = _upstream(base)
    if upstream and gitutil.git(
            "fetch", "--quiet", upstream.split("/", 1)[0],
            check=False).returncode != 0:
        print("[ai-merge] warn: fetch failed; local refs only",
              file=sys.stderr)
        upstream = None

    targets = [t.strip() for t in
               db.get_param("fix", "verify_targets",
                            "test-{module},analyze-{module}").split(",")
               if t.strip()]
    verify_on = db.get_param("fix", "verify_on_merge", True)
    merged = reconciled = lost = failed = skipped = 0
    seen: set[int] = set()
    for r in rows:
        if r["id"] in seen:
            continue
        seen.add(r["id"])
        key, fix_sha, br = _key(r), r["fix_commit"], r["fix_branch"]
        latest = db.latest_runid_by_module().get(r["module"])
        if latest and r["runid"] != latest:
            print(f"  STALE    {key}  baseline run {r['runid']}, "
                  f"latest {latest} — conflict likely", file=sys.stderr)
            if not args.only:
                skipped += 1
                continue
        if not fix_sha or not gitutil.commit_exists(fix_sha):
            print(f"  GONE     {key}  {fix_sha or '(no sha)'} "
                  f"(commit unreachable — never merged, branch deleted)")
            lost += 1
            continue

        ref = base if _contains(fix_sha, base) else (
            upstream if upstream and _contains(fix_sha, upstream) else None)
        if ref is not None:
            short, msg = _merge_info(fix_sha, ref)
            pr = re.search(r"Merge pull request #(\d+)", msg)
            how = f"PR #{pr.group(1)}" if pr else "existing history"
            if not args.dry_run:
                db.mark_merged(r["id"], short)
                _cleanup_fix(r, br, args)
                _notify_merged(r, short, ref, msg, how)
            print(f"  RECORDED {key}  {short} already in {ref}")
            if ref != base:
                print(f"    note: local {base} is behind {ref}; "
                      f"git pull to catch up")
            reconciled += 1
            continue
        if args.sync_only:
            where = base + (f" / {upstream}" if upstream else "")
            print(f"  PENDING  {key}  {fix_sha} (not in {where})")
            continue
        if args.dry_run:
            print(f"  WOULD    {key}  git merge --no-ff {fix_sha}")
            continue

        try:
            fix = gitutil.FixTreeId.from_issue(r)
        except RuntimeError as exc:
            print(f"  BROKEN   {key}  {exc}", file=sys.stderr)
            failed += 1
            continue
        try:
            fix.relabel(fix_sha)
            verify = (fix.verifier(targets,
                                   log_dir=fix.pp.fix_logs_path(
                                       r["module"], r["engine"] or "chunk"))
                      if verify_on else None)
            sha, _ = fix.merge(base=base, verify=verify, delete=not args.keep)
        except RuntimeError as exc:
            print(f"  CONFLICT {key}  {exc}", file=sys.stderr)
            failed += 1
            continue
        db.mark_merged(r["id"], sha)
        msg = gitutil.git("log", "-1", "--format=%B", sha).stdout.strip()
        _notify_merged(r, sha, base)
        print(f"  MERGED   {key}  {sha}")
        merged += 1
    tail = f", {skipped} stale skipped" if skipped else ""
    print(f"\n[ai-merge] {merged} merged, {reconciled} recorded, "
          f"{lost} lost, {failed} conflict(s){tail}")
    return 1 if failed else 0


def _run(args) -> int:
    pp = ProjectPaths.current_or_none()
    if pp is None:
        sys.exit("ERROR: no current project; "
                 "make ai-global-attach PROJPATH=<dir> PROJNAME=<name>")
    load_db(pp.db_path)
    if args.module:
        known = db.known_modules()
        if args.module not in known:
            sys.exit(f"ERROR: unknown module {args.module!r}; "
                     f"known: {', '.join(known)}")
    lock = acquire_lock()
    try:
        return run(args)
    finally:
        release_lock(lock)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--all", action="store_true")
    g.add_argument("--module")
    ap.add_argument("--only", dest="only", default="",
                    help="FIXLIST: '604/12/1', '12/1-5', 'fn_x/1', '*'")
    ap.add_argument("--sync-only", action="store_true",
                    help="reconcile only, never run git merge")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--keep", action="store_true",
                    help="keep the fix branch after merge (default: delete)")
    ap.add_argument("--all-baselines", action="store_true",
                    help="include fixes from ALL baselines (default: latest only)")

    return _run(ap.parse_args())


if __name__ == "__main__":
    raise SystemExit(main())
