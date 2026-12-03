"""Self-test orchestrator: scenarios drive REAL make targets.

Chain: main params test.* -> ensure_test_db (check.sql + _seed_all +
test catalog) -> per-case sandbox (fresh git repo + project copies) ->
subprocess `make ai-<step>-<name>` with TESTING=1 -> testexpected
checkpoints after each step. Main repo fingerprinted before/after.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

TOOL = Path(__file__).resolve().parent.parent
TESTS = TOOL / "tests"
sys.path.insert(0, str(TOOL / "src"))
import db  # noqa: E402

STEPS = {"simulation": ["ai-fix-{name}", "ai-fix-commit-{name}", "ai-merge-{name}"]}


def _git(cwd: Path, *args: str) -> str:
    r = subprocess.run(["git", *args], cwd=cwd, text=True,
                       capture_output=True, check=False)
    return r.stdout.strip()


def _fingerprint(repo: Path) -> str:
    return "\n".join([
        _git(repo, "rev-parse", "HEAD"),
        _git(repo, "for-each-ref", "--format=%(refname) %(objectname)"),
        _git(repo, "worktree", "list", "--porcelain"),
    ])


def _tpl(name: str, run: str) -> Path:
    raw = str(db.get_param("test", name, "")).format(run=run)
    p = Path(raw)
    return p if p.is_absolute() else TOOL / p


class Case:
    def __init__(self, row: dict):
        self.row = row
        self.name = row["name"]
        self.run = TESTS / "artifacts" / (
            datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + self.name)
        self.repo = _tpl("root", self.run.name)
        self.out = _tpl("out", self.run.name)
        self.merge = _tpl("mergearea", self.run.name)
        self.env = os.environ.copy()
        self.env.update({
            "TESTING": "1",
            "AI_CHECKER_TEST_ROOT": str(self.repo),
            "AI_CHECKER_OUT": str(self.out),
            "AI_CHECKER_MERGEAREA": str(self.merge),
            "GIT_AUTHOR_NAME": "selftest", "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "selftest", "GIT_COMMITTER_EMAIL": "t@t",
        })

    def prepare(self) -> None:
        self.run.mkdir(parents=True, exist_ok=True)
        self.repo.mkdir(parents=True)
        src = _tpl("projects", "") / self.name
        shutil.copytree(src, self.repo / self.name)
        _git(self.repo, "init", "-q", "-b", "master")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "baseline")
        with db.connect_test() as con:
            con.execute("DELETE FROM report WHERE project = ?", (self.name,))
        db.test_set_param("verify_on_commit", "0") if False else None
        with db.connect_test() as con:
            for mod, name in (("fix", "verify_on_commit"),
                              ("fix", "verify_on_merge")):
                con.execute("UPDATE params SET value='0' "
                            "WHERE module=? AND name=?", (mod, name))
        db.test_set_param("journal", str(self.run / "emulate.jsonl"))
        body = (TESTS / "fixtures" / self.name / "check.md").read_text("utf-8")
        d = self.out / self.name
        d.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        (d / f"{ts}_{self.name}.md").write_text(body, encoding="utf-8")

    def make(self, target: str) -> subprocess.CompletedProcess:
        return subprocess.run(["make", target], cwd=TOOL, env=self.env,
                              text=True, capture_output=True)

    def journal(self) -> list[dict]:
        p = self.run / "emulate.jsonl"
        if not p.is_file():
            return []
        return [json.loads(ln) for ln in
                p.read_text("utf-8").splitlines() if ln.strip()]

    def check(self, expr: str, descr: str) -> None:
        ok, detail = self._eval(expr)
        if not ok:
            raise AssertionError(f"expect[{expr}] ({descr}): {detail}")

    def _eval(self, expr: str) -> tuple[bool, str]:
        parts = expr.split()
        if parts[0] == "status":
            c, l = (int(x) for x in parts[1].split("/"))
            with db.connect_test() as con:
                row = con.execute(
                    "SELECT i.status FROM issue i JOIN report r "
                    "ON r.id = i.report_id WHERE r.project = ? "
                    "AND i.chunk_id = ? AND i.local_id = ? "
                    "ORDER BY r.id DESC LIMIT 1", (self.name, c, l)).fetchone()
            got = row["status"] if row else "(none)"
            return got == parts[3], f"got {got}"
        if parts[0] == "calls":
            n = sum(1 for j in self.journal() if j["kind"] == parts[1])
            return n == int(parts[3]), f"got {n}"
        if parts[0] == "branch":
            names = _git(self.repo, "branch", "--list", parts[1]).split()
            return len(names) == int(parts[4]), f"got {names}"
        if parts[0] == "master":
            log = _git(self.repo, "log", "--format=%B", "master")
            return " ".join(parts[2:]) in log, "subject not on master"
        if parts[0] == "file":
            text = (self.repo / parts[1]).read_text("utf-8")
            return " ".join(parts[3:]) in text, "text not in file"
        raise AssertionError(f"unknown expectation syntax: {expr}")


def run_case(row: dict) -> None:
    main_repo = Path(_git(TOOL, "rev-parse", "--show-toplevel"))
    before = _fingerprint(main_repo)
    c = Case(row)
    c.prepare()
    for i, tpl in enumerate(STEPS[row["category"]], 1):
        r = c.make(tpl.format(name=c.name))
        if r.returncode != 0 and row["positive"]:
            raise AssertionError(f"step {i} rc={r.returncode}\n"
                                 f"{r.stdout}\n{r.stderr}")
        with db.connect_test() as con:
            exps = [dict(x) for x in con.execute(
                "SELECT expected_result, descr FROM testexpected "
                "WHERE id = ? AND seq = ? ORDER BY rowid", (row["id"], i))]
        for e in exps:
            c.check(e["expected_result"], e["descr"] or "")
    with db.connect_test() as con:
        statuses = {r["status"] for r in con.execute(
            "SELECT i.status FROM issue i JOIN report r ON r.id = i.report_id "
            "WHERE r.project = ?", (c.name,))}
    if row["positive"]:
        assert "merged" in statuses, f"positive case not merged: {statuses}"
    else:
        assert "merged" not in statuses and statuses & {"failed", "rejected"}, \
            f"negative case wrong end: {statuses}"
    after = _fingerprint(main_repo)
    if after != before:
        raise AssertionError(f"MAIN REPO TOUCHED:\n{before}\n---\n{after}")
    print(f"[selftest] case {row['id']} {c.name}: OK  artifacts: {c.run}")


def main() -> int:
    db.ensure_test_db()
    cases = db.test_cases()
    only = sys.argv[1:]
    if only:
        cases = [c for c in cases if c["name"] in only or str(c["id"]) in only]
    failed = []
    for row in cases:
        try:
            run_case(row)
        except BaseException as exc:  # noqa: BLE001
            print(f"[selftest] case {row['id']} {row['name']}: "
                  f"{type(exc).__name__}: {exc}", file=sys.stderr)
            failed.append(row["id"])
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
