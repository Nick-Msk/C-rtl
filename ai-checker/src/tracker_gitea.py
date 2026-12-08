"""Gitea self-hosted backend. Reads ONLY track.gitea_* .

gitea_link    http://localhost:3000
gitea_owner   user or org
gitea_repo    repository name
gitea_token   access token (or env GITEA_TOKEN), scope write:issue
gitea_labels  comma-separated NUMERIC label IDs (Gitea API wants IDs, not names)
gitea_dry_run pin this backend to dry
"""
from __future__ import annotations

import os
import sys

import db
from tracker_common import (
    PushResult,
    Ticket,
    Tracker,
    get_json,
    patch_json,
    post_json,
)


def _no_api(err: str) -> bool:
    return any(c in err for c in ("HTTP 404", "HTTP 405", "HTTP 501"))

class GiteaTracker(Tracker):
    name = "gitea"

    def configure(self) -> str | None:
        self.link = db.get_param("track", "gitea_link", "").rstrip("/")
        self.owner = db.get_param("track", "gitea_owner", "")
        self.repo = db.get_param("track", "gitea_repo", "")
        self.token = (os.environ.get("GITEA_TOKEN")
                      or db.get_param("track", "gitea_token", ""))
        
        # Backend-specific params from DB
        params = db.tracker_params("gitea")
        raw_labels = params.get("labels", "")
        self.labels = [x.strip() for x in raw_labels.split(",") if x.strip()]
        self.milestone = params.get("milestone", "")
        self.board_template = params.get("board_template", "basic_kanban")

        self._label_ids: dict[str, int] = {}
        self._milestone_id = None
        self._proj_id = None

        self._proj_id = None
        self._col_id = None

        missing = [k for k, v in (("gitea_link", self.link),
                                  ("gitea_owner", self.owner),
                                  ("gitea_repo", self.repo),
                                  ("gitea_token", self.token)) if not v]
        if missing:
            return "empty: " + ", ".join("track." + m for m in missing)
        return None

    def force_dry(self) -> bool:
        return db.get_param("track", "gitea_dry_run", False)

    def build(self, t: Ticket) -> dict:
        body = (f"ai-checker key: `{t.key}`\n"
                f"project: `{t.project}`  section: {t.section}\n"
                f"local status: `{t.status}`\n\n{t.text}\n")
        payload = {"title": f"[{t.project}] {t.title}"[:255], "body": body}
        # Attach labels: ai-checker + section + any from self.labels
        label_names = ["ai-checker", t.section] + self.labels
        labels = [self._label_ids[n] for n in label_names
                  if self._label_ids.get(n)]
        if labels:
            payload["labels"] = labels
        if self._milestone_id:
            payload["milestone"] = self._milestone_id
        return payload

    def _headers(self):
        return {"Authorization": f"token {self.token}"}

    def _base(self):
        return f"{self.link}/api/v1/repos/{self.owner}/{self.repo}"

    def ensure_project(self, project: str) -> str | None:
        """One Gitea project board per ai-checker project, idempotent.
        Degrades to 'no board' if this Gitea lacks the projects API."""
        base, hdr = self._base(), self._headers()
        rows, err = get_json(f"{base}/projects?limit=100", hdr)
        if err:
            if _no_api(err):
                print("[tracker] warn: Gitea projects API unavailable; "
                      "issues won't be grouped into boards", file=sys.stderr)
                return None
            return err
        pid = next((p["id"] for p in rows if p.get("title") == project), None)
        if pid is None:
            data, err = post_json(f"{base}/projects", {
                "title": project,
                "description": f"ai-checker findings for {project}",
                "template_type": self.board_template,
            }, hdr)
            if err:
                if _no_api(err):
                    return None
                return err
            pid = data.get("id")
        self._proj_id = pid
        cols, err = get_json(f"{base}/projects/{pid}/columns", hdr)
        self._col_id = cols[0]["id"] if (not err and cols) else None
        # labels/milestone — всегда, независимо от доски
        self._ensure_labels(base, hdr)
        self._ensure_milestone(base, hdr)

        return None

    def _ensure_labels(self, base: str, hdr: dict) -> None:
        """Create labels from tracker_labels table if missing."""
        rows, err = get_json(f"{base}/labels?limit=100", hdr)
        have = {r["name"]: r["id"] for r in rows} if not err else {}
        
        # Labels to create: intersection of (self.labels ∪ tracker_labels) - have
        label_specs = db.tracker_labels("gitea")
        label_map = {r["name"]: r for r in label_specs}
        
        for name in self.labels + list(label_map):
            if name in have:
                continue
            spec = label_map.get(name, {"color": "ededed", "descr": ""})
            data, err = post_json(f"{base}/labels", {
                "name": name, "color": spec["color"],
                "description": spec.get("descr", "")
            }, hdr)
            if err:
                print(f"[tracker] warn: label {name}: {err}", file=sys.stderr)
            elif data.get("id") is not None:
                have[name] = data["id"]
        self._label_ids = have

    def _ensure_milestone(self, base: str, hdr: dict) -> None:
        if not self.milestone:
            self._milestone_id = None
            return
        rows, err = get_json(f"{base}/milestones?state=open&limit=100", hdr)
        mid = (next((m["id"] for m in rows if m.get("title") == self.milestone), None)
               if not err else None)
        if mid is None:
            data, err = post_json(f"{base}/milestones", {
                "title": self.milestone,
                "description": "ai-checker auto-fix pipeline"
            }, hdr)
            if err:
                print(f"[tracker] warn: milestone {self.milestone}: {err}",
                      file=sys.stderr)
            else:
                mid = data.get("id")
        self._milestone_id = mid


    def create(self, t: Ticket, payload: dict) -> PushResult:
        base, hdr = self._base(), self._headers()
        data, err = post_json(f"{base}/issues", payload, hdr)
        if err:
            return PushResult(error=err, remote_status=t.remote_status)
        num = data.get("number")
        gid = data.get("id")          # GLOBAL id — нужен для привязки к доске
        if self._proj_id and self._col_id and gid:
            _, lerr = post_json(
                f"{base}/projects/{self._proj_id}/columns/"
                f"{self._col_id}/issues/{gid}", {}, hdr)
            if lerr:
                print(f"[tracker] warn: board link {t.key}: {lerr}",
                      file=sys.stderr)   # тикет создан; привязка best-effort
        return PushResult(remote_id=str(num) if num is not None else "",
                          remote_url=data.get("html_url", ""),
                          remote_status=t.remote_status or "open")

    closed_status = "closed"

    def close(self, link: dict, comment: str) -> tuple[str | None, bool]:
        base, hdr = self._base(), self._headers()
        num = link["remote_id"]
        # Check current state BEFORE attempting to close
        data, err = get_json(f"{base}/issues/{num}", hdr)
        if err:
            return err, False
        is_closed = data.get("state") == "closed"
        if not is_closed:
            _, err = patch_json(f"{base}/issues/{num}",
                                {"state": "closed"}, hdr)
            if err:
                return err, False
        _, err = post_json(f"{base}/issues/{num}/comments",
                           {"body": comment}, hdr)
        if err:
            return err, is_closed
        return None, is_closed

    def comment(self, link: dict, text: str) -> str | None:
        _, err = post_json(
            f"{self._base()}/issues/{link['remote_id']}/comments",
            {"body": text}, self._headers())
        return err

    def set_status(self, link: dict, remote_status: str) -> str | None:
        """Move issue to the project column matching remote_status."""
        if not self._proj_id:
            return None  # no project board -> nothing to update
        cols, err = get_json(
            f"{self._base()}/projects/{self._proj_id}/columns",
            self._headers())
        if err:
            return err
        col = next((c for c in cols if c.get("title") == remote_status), None)
        if not col:
            return f"column {remote_status!r} not found in project"
        # Move issue to this column
        _, err = post_json(
            f"{self._base()}/projects/{self._proj_id}/issues/"
            f"{link['remote_id']}/move",
            {"column_id": col["id"]}, self._headers())
        return err

    def reopen(self, link: dict, comment: str) -> str | None:
        base, hdr = self._base(), self._headers()
        _, err = patch_json(f"{base}/issues/{link['remote_id']}",
                            {"state": "open"}, hdr)
        if err:
            return err
        _, err = post_json(f"{base}/issues/{link['remote_id']}/comments",
                           {"body": comment}, hdr)
        return err

    def reset_repo(self, confirm: str) -> str | None:
        import json as _json
        import urllib.error
        import urllib.request
        link = str(db.get_param("track", "gitea_link", "")).rstrip("/")
        owner = str(db.get_param("track", "gitea_owner", ""))
        repo = str(db.get_param("track", "gitea_repo", ""))
        token = str(db.get_param("track", "gitea_token", ""))
        if not (link and owner and repo and token):
            return "gitea link/owner/repo/token not set"
        if confirm != f"{owner}/{repo}":
            return f"confirm {confirm!r} != configured {owner}/{repo}"
        hdr = {"Authorization": f"token {token}",
               "Content-Type": "application/json"}

        def req(method: str, url: str, payload=None):
            data = _json.dumps(payload).encode() if payload is not None else None
            r = urllib.request.Request(url, data=data, headers=hdr, method=method)
            try:
                with urllib.request.urlopen(r, timeout=10) as resp:
                    return resp.status, resp.read().decode()
            except urllib.error.HTTPError as e:
                return e.code, e.read().decode()
            except OSError as e:
                return 0, str(e)

        base = f"{link}/api/v1/repos/{owner}/{repo}"
        code, body = req("DELETE", base)
        if code in (204, 404):
            return self.ensure_repo()          # recreate fresh
        if code != 403:
            return f"HTTP {code}: {body[:200]}"
        # No write:repository: degrade to closing every OPEN issue.
        # Always page 1 — closing shrinks the open list under us.
        closed = 0
        while True:
            code, body = req("GET", f"{base}/issues"
                             "?state=open&type=issues&limit=50&page=1")
            if code != 200:
                return f"HTTP {code}: {body[:200]}"
            items = _json.loads(body)
            if not items:
                break
            for it in items:
                c2, b2 = req("PATCH", f"{base}/issues/{it['number']}",
                             {"state": "closed"})
                if c2 not in (200, 201):
                    return f"close #{it['number']}: HTTP {c2}: {b2[:120]}"
                closed += 1
        print(f"[tracker] reset degraded: closed {closed} open issue(s); "
              f"add write:repository to the token for full recreation",
              file=sys.stderr)
        return None

    def ensure_repo(self) -> str | None:
        import json as _json
        import urllib.error
        import urllib.request
        link = str(db.get_param("track", "gitea_link", "")).rstrip("/")
        owner = str(db.get_param("track", "gitea_owner", ""))
        repo = str(db.get_param("track", "gitea_repo", ""))
        token = str(db.get_param("track", "gitea_token", ""))
        if not (link and owner and repo and token):
            return "gitea link/owner/repo/token not set"
        hdr = {"Authorization": f"token {token}",
               "Content-Type": "application/json"}

        def req(method: str, url: str, payload=None):
            data = _json.dumps(payload).encode() if payload is not None else None
            r = urllib.request.Request(url, data=data, headers=hdr, method=method)
            try:
                with urllib.request.urlopen(r, timeout=10) as resp:
                    return resp.status, resp.read().decode()
            except urllib.error.HTTPError as e:
                return e.code, e.read().decode()
            except OSError as e:
                return 0, str(e)

        base = f"{link}/api/v1/repos/{owner}/{repo}"
        code, _ = req("GET", base)
        if code == 200:
            return None
        # Without read:repository Gitea answers 404 for an EXISTING
        # private repo. Issues need only read:issue (write:issue
        # implies it) — a probe this token can actually pass.
        code, _ = req("GET", f"{base}/issues?limit=1&type=issues")
        if code == 200:
            return None
        payload = {"name": repo, "private": True, "auto_init": False}
        for url in (f"{link}/api/v1/user/repos",
                    f"{link}/api/v1/admin/users/{owner}/repos"):
            code, body = req("POST", url, payload)
            # 'already exists' IS the goal state, not a failure
            if code in (200, 201, 409) or "already exists" in body:
                return None
            if "write:repository" not in body:
                break            # not a scope issue: admin won't help
        return f"HTTP {code}: {body[:200]}"


def tracker() -> Tracker:
    return GiteaTracker()
