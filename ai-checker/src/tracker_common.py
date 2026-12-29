"""Bug-tracker integration: contract, dispatch, orchestration.

track.mode     off | dry | live   -- global gate
track.backend  jira | gitea       -- implementation selector
track.<name>_* -- owned by that backend, never read here

Effective dry = (mode == 'dry') or the backend's own <name>_dry_run.
Param defaults live in db.DEFAULTS: db must not import trackers (cycle).
"""
from __future__ import annotations

import argparse
import importlib
import json
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import db
import db.conf as db_conf
from common import discover_modules
from db.bootstrap import load_db
from paths import MODULE_ROOT, ProjectPaths

MODES = ("off", "dry", "live")


@dataclass
class Ticket:
    """One finding, normalized — backend-agnostic."""
    issue_id: int
    key: str            # '166/1/1001'
    project: str
    section: str
    title: str
    text: str
    status: str
    remote_status: str = ""


@dataclass
class PushResult:
    remote_id: str = ""       # 'PROJ-42' / '17'
    remote_url: str = ""
    remote_status: str = ""
    dry: bool = False
    error: str = ""


class Tracker:
    """Contract every backend implements."""
    name = ""
    closed_status = "closed"     # token written back to issue_remote

    def configure(self) -> str | None:
        """Read OWN params; return an error string, or None if usable."""
        raise NotImplementedError

    def force_dry(self) -> bool:
        """Backend-local dry pin (<name>_dry_run)."""
        raise NotImplementedError

    def build(self, t: Ticket) -> dict:
        """Backend-native create payload — also the dry-run artifact."""
        raise NotImplementedError

    def create(self, t: Ticket, payload: dict) -> PushResult:
        """POST payload; fill remote_id/remote_url, or error."""
        raise NotImplementedError

    def ensure_project(self, _project: str) -> str | None:
        """Make sure the remote container for this ai-checker project
        exists (Gitea: a project board). Default: no-op. Return error
        string, or None."""
        return None

    def close(self, link: dict, comment: str) -> tuple[str | None, bool]:
        """Close the remote ticket and append `comment`.
        Returns (error, was_already_closed).
        If the ticket was already closed, skip the state change but
        still add the comment (for audit trail)."""
        raise NotImplementedError

    def comment(self, link: dict, text: str) -> str | None:
        """Append a comment to an existing remote ticket.
        Return error string, or None on success."""
        raise NotImplementedError

    def set_status(self, link: dict, remote_status: str) -> str | None:
        """Update the remote ticket status (Gitea: project column,
        Jira: workflow transition). Return error string, or None."""
        raise NotImplementedError

    def reopen(self, link: dict, comment: str) -> str | None:
        """Reopen a closed ticket and append `comment`."""
        raise NotImplementedError

    def ensure_repo(self) -> str | None:
        """Create the configured repo/project if missing; None when it
        exists or was created. Never deletes. Backends without a repo
        concept return None."""
        raise NotImplementedError

    def reset_repo(self, confirm: str) -> str | None:
        """Recreate the configured destination (destructive). `confirm`
        must equal its identifier — the 'type the repo name' interlock.
        Backends without a repo lifecycle (jira today): no-op."""
        return None


def tracker_scope(module: str) -> str:
    """Идентичность на стороне трекера: <прикрепление>-<модуль>.
    Трекер общий для всех прикреплений, имена модулей пересекаются."""
    
    pp = ProjectPaths.current_or_none()
    if pp is None:
        return module
    return pp.name if module == MODULE_ROOT else f"{pp.name}-{module}"


def _request(method: str, 
             url: str, 
             payload: dict | None,
             headers: dict | None = None, 
             timeout: int = 15) -> tuple[object, str]:
    hdr = {"Accept": "application/json"}
    if payload is not None:
        hdr["Content-Type"] = "application/json"
    hdr.update(headers or {})
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=hdr, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
        return (json.loads(body) if body.strip() else {}), ""
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        return {}, f"HTTP {exc.code} {exc.reason}: {detail}"
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return {}, str(exc)


def post_json(url, payload, headers=None, timeout=15):
    return _request("POST", url, payload, headers, timeout)


def patch_json(url, payload, headers=None, timeout=15):
    return _request("PATCH", url, payload, headers, timeout)


def get_json(url, headers=None, timeout=15):
    return _request("GET", url, None, headers, timeout)


def load(name: str) -> Tracker:
    return importlib.import_module(f"tracker_{name}").tracker()


def remote_status(backend: str, status: str) -> str:
    with db.connect() as con:
        row = con.execute(
            "SELECT remote_status FROM tracker_mapping "
            "WHERE backend = ? AND status = ?", (backend, status)).fetchone()
    return row["remote_status"] if row else ""


def artifact_path(scope: str, backend: str) -> Path:
    return ProjectPaths.current().report_path / "tracker" / f"{scope}-{backend}.json"


def close_old_tickets(keep_runid: int,
                      events: list | None = None) -> int:
    """... `events` (optional): collect (label, key, 'backend:id') instead
    of printing one line per ticket; the caller prints the aggregate.
    Failures always print immediately — loud by contract."""

    mode = str(db.get_param("track", "mode", "off")).strip().lower()
    if mode not in ("dry", "live"):
        return 0
    closed = failed = 0
    for project in db.projects_for_run(keep_runid):
        rows = db.remote_tickets_to_close(project, keep_runid)
        by_backend: dict[str, list[dict]] = {}
        for r in rows:
            by_backend.setdefault(r["backend"], []).append(r)
        for name, links in by_backend.items():
            try:
                be = load(name)
            except (ImportError, AttributeError) as exc:
                print(f"[tracker] unknown backend {name!r}: {exc}",
                      file=sys.stderr)
                continue
            err = be.configure()
            if err:
                print(f"[tracker] {name}: {err}", file=sys.stderr)
                continue
            dry = mode == "dry" or be.force_dry()
            for link in links:
                comment = (f"Closed by new ai-check-{project} run "
                           f"(runid={keep_runid}); superseded by the new "
                           f"review baseline.")
                if dry:
                    if events is None:
                        print(f"[tracker] WOULD CLOSE {name}:{link['remote_id']}  "
                                f"({link['key']})")
                    else:
                        events.append(("WOULD CLOSE", link["key"],
                                        f"{name}:{link['remote_id']}"))
                    continue
                err, was_closed = be.close(link, comment)
                if err:
                    print(f"[tracker] FAILED close {name}:{link['remote_id']}: "
                          f"{err}", file=sys.stderr)
                    failed += 1
                    continue

                db.mark_remote_closed(link["issue_id"], name, be.closed_status)
                status = "already closed" if was_closed else "CLOSED"
                if events is None:
                    print(f"[tracker] {status} {name}:{link['remote_id']}  "
                            f"({link['key']})")
                else:
                    events.append((status, link["key"],
                                    f"{name}:{link['remote_id']}"))
                closed += 1
    if events is None and (closed or failed):
        print(f"[tracker] {closed} ticket(s) closed, {failed} failed")
    return 1 if failed else 0

def push_project(module: str, 
                 *, 
                 force: bool = False,
                 dry_override: bool = False,
                 events: list | None = None) -> int:
    mode = str(db.get_param("track", "mode", "off")).strip().lower()
    if mode not in ("dry", "live"):
        return 0
    name = str(db.get_param("track", "backend", "jira")).strip().lower()
    try:
        be = load(name)
    except (ImportError, AttributeError) as exc:
        print(f"[tracker] unknown backend {name!r}: {exc}", file=sys.stderr)
        return 1
    
    err = be.configure()
    if err:
        print(f"[tracker] {name}: {err}", file=sys.stderr)
        return 1
    
    scope = tracker_scope(module)
    err = be.ensure_project(scope)
    if err:
        print(f"[tracker] {name}: ensure_project({scope}): {err}",
              file=sys.stderr)
        return 1
    
    dry = dry_override or mode == "dry" or be.force_dry()

    rows = [r for r in db.list_issues(module=module, latest_only=True)
            if r["status"] not in (db_conf.STATUS_SUPPRESSED, db_conf.STATUS_STALE)]
    linked = db.remote_links(module, name)

    entries: list[dict] = []
    pushed = skipped = failed = 0
    for r in rows:
        prev = linked.get(r["id"])
        # A live link is final; a dry row must be re-pushable in live mode.
        if not force and prev and not prev["dry"] and prev["remote_id"]:
            skipped += 1
            continue
        t = Ticket(r["id"], r["key"], scope, r["section"], r["title"],
                   r.get("text") or r["title"], r["status"],
                   remote_status(name, r["status"]))
        payload = be.build(t)
        res = (PushResult(dry=True, remote_status=t.remote_status) if dry
               else be.create(t, payload))
        entries.append({"key": t.key, "local_status": t.status,
                        "remote_status": t.remote_status, "dry": res.dry,
                        "remote_id": res.remote_id,
                        "remote_url": res.remote_url,
                        "error": res.error, "payload": payload})
        if res.error:
            print(f"[tracker] FAILED {t.key}: {res.error}", file=sys.stderr)
            failed += 1
            continue
        db.mark_pushed(t.issue_id, name, remote_id=res.remote_id,
                       remote_url=res.remote_url,
                       remote_status=res.remote_status or t.remote_status,
                       dry=res.dry)
        pushed += 1
        label = "DRY" if res.dry else "PUSHED"
        ref = f"{name}:{res.remote_id or '(payload only)'}"
        if events is None:
            print(f"[tracker] {label:<6} {t.key}  {ref}")
        else:
            events.append((label, t.key, ref))

    out = artifact_path(scope, name)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(
        {"project": scope, "backend": name, "mode": mode, "dry": dry,
         "dt": datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
         "issues": entries}, indent=2, ensure_ascii=False), encoding="utf-8")
    return 0

def comment_ticket(issue_id: int, 
                   text: str, 
                   *, 
                   new_status: str = "") -> bool:
    """Forward-sync: comment on the ticket this issue was pushed to.
    Uses the backend the ticket ACTUALLY lives in, not track.backend.
    Best-effort: never raises into the caller."""

    mode = str(db.get_param("track", "mode", "off")).strip().lower()
    if mode not in ("dry", "live"):
        return False
    link = db.remote_link(issue_id)
    if not link or not link["remote_id"]:
        return False                      # never pushed -> nothing to comment
    name = link["backend"]
    try:
        be = load(name)
    except (ImportError, AttributeError) as exc:
        print(f"[tracker] unknown backend {name!r}: {exc}", file=sys.stderr)
        return False
    err = be.configure()
    if err:
        print(f"[tracker] {name}: {err}", file=sys.stderr)
        return False
    if mode == "dry" or be.force_dry():
        print(f"[tracker] WOULD COMMENT {name}:{link['remote_id']}")
        return True
    err = be.comment(link, text)
    if err:
        print(f"[tracker] FAILED comment {name}:{link['remote_id']}: {err}",
              file=sys.stderr)
        return False
    if new_status:
        rs = remote_status(name, new_status)
        if rs:
            db.mark_remote_status(issue_id, name, rs)
    print(f"[tracker] COMMENT {name}:{link['remote_id']}")
    return True


def close_decision_ticket(issue_id: int, 
                          status: str, 
                          reason: str = "",
                          comment: str = "") -> bool:
    """Close the remote ticket for a no-work human/automated decision:
    rejected (won't fix) or no-action (not a defect). The ticket
    mirrors 'is work pending', not the local terminal axis."""

    mode = str(db.get_param("track", "mode", "off")).strip().lower()
    if mode not in ("dry", "live"):
        return False
    link = db.remote_link(issue_id)
    if not link or link["dry"] or not link["remote_id"] or link.get("closed"):
        return False
    name = link["backend"]
    try:
        be = load(name)
    except (ImportError, AttributeError) as exc:
        print(f"[tracker] unknown backend {name!r}: {exc}", file=sys.stderr)
        return False
    err = be.configure()
    if err:
        print(f"[tracker] {name}: {err}", file=sys.stderr)
        return False
    wording = ("rejected — won't fix" if status == db_conf.STATUS_REJECTED
               else "no-action — not a defect, no change needed")
    body = f"**ai-checker: {wording}**\n\n**Reason:** {reason or '(none)'}\n"
    if comment:
        body += f"\n**Comment:** {comment}\n"
    if mode == "dry" or be.force_dry():
        print(f"[tracker] WOULD CLOSE {name}:{link['remote_id']} ({status})")
        return True
    err, was_closed = be.close(link, body)
    if err:
        print(f"[tracker] FAILED close {name}:{link['remote_id']}: {err}",
              file=sys.stderr)
        return False
    db.mark_remote_closed(issue_id, name, be.closed_status)
    print(f"[tracker] {'already closed' if was_closed else 'CLOSED'} "
          f"{name}:{link['remote_id']} ({status})")
    return True


def reopen_ticket(issue_id: int, reason: str = "") -> bool:
    """ai-reopen reversed the local decision — the remote ticket must
    not stay closed and lie about pending work."""

    mode = str(db.get_param("track", "mode", "off")).strip().lower()
    if mode not in ("dry", "live"):
        return False
    link = db.remote_link(issue_id)
    if not link or link["dry"] or not link["remote_id"]:
        return False
    if not link.get("closed"):
        return True
    name = link["backend"]
    try:
        be = load(name)
    except (ImportError, AttributeError) as exc:
        print(f"[tracker] unknown backend {name!r}: {exc}", file=sys.stderr)
        return False
    err = be.configure()
    if err:
        print(f"[tracker] {name}: {err}", file=sys.stderr)
        return False
    body = f"**ai-checker: reopened**\n\n**Reason:** {reason or '(none)'}\n"
    if mode == "dry" or be.force_dry():
        print(f"[tracker] WOULD REOPEN {name}:{link['remote_id']}")
        return True
    err = be.reopen(link, body)
    if err:
        print(f"[tracker] FAILED reopen {name}:{link['remote_id']}: {err}",
              file=sys.stderr)
        return False
    db.mark_remote_reopened(issue_id, name)
    print(f"[tracker] REOPENED {name}:{link['remote_id']}")
    return True


def close_merged_ticket(issue_id: int, comment: str, *,
                        label: str = "merged") -> bool:
    """Forward-sync on merge: close the ticket with a 'merged as <sha>'
    comment. Uses the backend the ticket ACTUALLY lives in.
    Best-effort: never raises into the caller."""

    mode = str(db.get_param("track", "mode", "off")).strip().lower()
    if mode not in ("dry", "live"):
        return False
    link = db.remote_link(issue_id)
    if not link or link["dry"] or not link["remote_id"]:
        return False
    name = link["backend"]
    try:
        be = load(name)
    except (ImportError, AttributeError) as exc:
        print(f"[tracker] unknown backend {name!r}: {exc}", file=sys.stderr)
        return False
    if link.get("closed"):
        return False
    err = be.configure()
    if err:
        print(f"[tracker] {name}: {err}", file=sys.stderr)
        return False
    if mode == "dry" or be.force_dry():
        print(f"[tracker] WOULD CLOSE {name}:{link['remote_id']} ({label})")
        return True
    err, was_closed = be.close(link, comment)
    if err:
        print(f"[tracker] FAILED close {name}:{link['remote_id']}: {err}",
              file=sys.stderr)
        return False
    db.mark_remote_closed(issue_id, name, be.closed_status)
    print(f"[tracker] {'already closed' if was_closed else 'CLOSED'} "
          f"{name}:{link['remote_id']} ({label})")
    return True


def ensure_tracker_repo() -> bool:
    """Make the configured destination exist (bootstrap helper).
    Backend/params come from the CURRENT db like every tracker call —
    no test knowledge here."""

    mode = str(db.get_param("track", "mode", "off")).strip().lower()
    if mode not in ("dry", "live"):
        return False
    name = str(db.get_param("track", "backend", "gitea"))
    try:
        be = load(name)
    except (ImportError, AttributeError) as exc:
        print(f"[tracker] unknown backend {name!r}: {exc}", file=sys.stderr)
        return False
    err = be.configure()
    if err:
        print(f"[tracker] {name}: {err}", file=sys.stderr)
        return False
    if mode == "dry" or be.force_dry():
        print(f"[tracker] WOULD ENSURE repo ({name})")
        return True
    err = be.ensure_repo()
    if err:
        print(f"[tracker] FAILED ensure repo ({name}): {err}",
            file=sys.stderr)
        return False
    print(f"[tracker] repo ready ({name})")
    return True

def reset_tracker_repo(confirm: str) -> bool:
    """Destructive bootstrap helper: recreate the configured destination.
    Reads params from the CURRENT db like every tracker call — callers
    point db at the sandbox first (db.use_test_db). Nothing in prod
    calls this; `confirm` guards against a mis-pointed db."""

    mode = str(db.get_param("track", "mode", "off")).strip().lower()
    if mode not in ("dry", "live"):
        return False
    name = str(db.get_param("track", "backend", "gitea"))
    try:
        be = load(name)
    except (ImportError, AttributeError) as exc:
        print(f"[tracker] unknown backend {name!r}: {exc}", file=sys.stderr)
        return False
    err = be.configure()
    if err:
        print(f"[tracker] {name}: {err}", file=sys.stderr)
        return False
    if mode == "dry" or be.force_dry():
        print(f"[tracker] WOULD RESET {confirm} ({name})")
        return True
    err = be.reset_repo(confirm)
    if err:
        print(f"[tracker] FAILED reset ({name}): {err}", file=sys.stderr)
        return False
    print(f"[tracker] repo reset ({name}: {confirm})")
    return True

def close_ticket_with_reason(issue_id: int, 
                             *, 
                             terminal_status: str,
                             reason: str = "", 
                             comment: str = "") -> bool:
    """Close the remote ticket for a terminal status transition.
    Composes a body with Reason + optional user Comment.
    Uses the backend the ticket actually lives in.
    Idempotent: already-closed tickets are left as-is."""

    mode = str(db.get_param("track", "mode", "off")).strip().lower()
    if mode not in ("dry", "live"):
        return False
    link = db.remote_link(issue_id)
    if not link or link["dry"] or not link["remote_id"]:
        return False
    name = link["backend"]
    try:
        be = load(name)
    except (ImportError, AttributeError) as exc:
        print(f"[tracker] unknown backend {name!r}: {exc}", file=sys.stderr)
        return False
    if link.get("closed"):
        return False
    err = be.configure()
    if err:
        print(f"[tracker] {name}: {err}", file=sys.stderr)
        return False
    body = f"**ai-checker: {terminal_status}**\n\n"
    if reason:
        body += f"**Reason:** {reason}\n\n"
    if comment:
        body += f"**Comment:** {comment}\n"
    if mode == "dry" or be.force_dry():
        print(f"[tracker] WOULD CLOSE {name}:{link['remote_id']} "
              f"({terminal_status})")
        return True
    err, was_closed = be.close(link, body)
    if err:
        print(f"[tracker] FAILED close {name}:{link['remote_id']}: {err}",
              file=sys.stderr)
        return False
    db.mark_remote_closed(issue_id, name, be.closed_status)
    print(f"[tracker] {'already closed' if was_closed else 'CLOSED'} "
          f"{name}:{link['remote_id']} ({terminal_status})")
    return True


def marker(r: dict) -> str:
    """Status suffix for ai-status:
       '^<remote_id>'  pushed (gitea: issue number, jira: PROJ-42)
       '~'             dry-run payload only, no ticket exists
       ''              never pushed
    """

    if not r.get("remote_backend"):
        return ""
    if r.get("remote_dry"):
        return "~"
    rid = str(r.get("remote_id") or "")
    return f"^{rid}" if rid else "^"

def sync_statuses(module: str) -> int:
    """Forward-sync: update remote ticket status to match local.
    Compares issue.status with issue_remote.remote_status (mapped via
    tracker_mapping), calls be.set_status for mismatches.
    Returns count of updated tickets."""
    
    mode = str(db.get_param("track", "mode", "off")).strip().lower()
    if mode not in ("dry", "live"):
        return 0
    name = str(db.get_param("track", "backend", "jira")).strip().lower()
    try:
        be = load(name)
    except (ImportError, AttributeError):
        return 0
    err = be.configure()
    if err:
        return 0
    dry = mode == "dry" or be.force_dry()

    # Load mapping
    with db.connect() as con:
        rows = con.execute(
            "SELECT status, remote_status FROM tracker_mapping "
            "WHERE backend = ?", (name,)).fetchall()
    mapping = {r["status"]: r["remote_status"] for r in rows}

    # Load issues + remote links
    issues = db.list_issues(module=module, latest_only=True)
    updated = 0
    for r in issues:
        link = db.remote_link(r["id"])
        if not link or link["dry"] or not link["remote_id"]:
            continue
        local = r["status"]
        remote_expected = mapping.get(local, "")
        if not remote_expected:
            continue
        if link["remote_status"] == remote_expected:
            continue  # already in sync
        if dry:
            print(f"[tracker] WOULD SYNC {name}:{link['remote_id']} "
                  f"{link['remote_status']} → {remote_expected}")
            updated += 1
            continue
        err = be.set_status(link, remote_expected)
        if err:
            print(f"[tracker] FAILED sync {name}:{link['remote_id']}: {err}",
                  file=sys.stderr)
            continue
        db.mark_remote_status(r["id"], name, remote_expected)
        print(f"[tracker] SYNC {name}:{link['remote_id']} "
              f"{link['remote_status']} → {remote_expected}")
        updated += 1
    return updated


def comment_status(issue_id: int, 
                   status: str, 
                   reason: str = "") -> bool:
    """Forward-sync journal line: local status transition -> comment.
    Body of the ticket stays a creation-time snapshot by design;
    comments are the log."""

    body = (f"**ai-checker: status → {status}**\n\n"
            f"**Reason:** {reason or '(none)'}\n")
    return comment_ticket(issue_id, body, new_status=status)


def _run(args) -> int:
    pp = ProjectPaths.current_or_none()
    if pp is None:
        sys.exit("ERROR: no current project; push needs an attachment "
                 "with findings (make ai-global-attach …)")
    load_db(pp.db_path)
    names = [args.project] if args.project else discover_modules()
    rc = 0
    for n in names:
        rc |= push_project(n, force=args.force, dry_override=args.dry_run)
    return rc


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Push findings to the bug tracker")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--project",
                   help="module name from projmodules ('.', 'log', …)")
    g.add_argument("--all", action="store_true",
                   help="every module of the current attachment (default)")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true",
                    help="re-push even if already linked")
    return _run(ap.parse_args())


if __name__ == "__main__":
    raise SystemExit(main())
