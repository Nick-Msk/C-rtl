"""Self-test orchestrator: real make targets against an isolated sandbox.

All sandbox paths come from MAIN params test.*:
  test.repo       tests/repo         local git repo (projects copied in)
  test.out        tests/reports      AI_CHECKER_OUT for children
  test.mergearea  tests/mergearea    worktrees of the sandbox repo
  test.db         config/test_check.db (children bootstrap via TESTING=1)

make ai-init-selftest -> --init: full reset (repo + DB + seeds + tag).
make ai-selftest      -> per case: reset repo to tag selftest-base,
clean project rows, install check.md, run make steps with TESTING=1,
check testexpected after each step. Prod repo fingerprinted before/
after every case: any change = failure.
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
TESTDB = db.test_db_path()


def _p(name: str) -> Path:
    p = Path(str(db.get_param("test", name, "")))
    return p if p.is_absolute() else TOOL / p


REPO, OUT, MERGE = _p("repo"), _p("out"), _p("mergearea")
WS_NAME = str(db.get_param("test", "workspace", "selftest.workspace.py"))
PROD = Path(subprocess.run(["git", "rev-parse", "--show-toplevel"],
                           cwd=TOOL, text=True, capture_output=True,
                           check=True).stdout.strip())


def _git(cwd: Path, *args: str) -> str:
    r = subprocess.run(["git", *args], cwd=cwd, text=True, capture_output=True)
    if r.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} in {cwd}: {r.stderr.strip()}")
    return r.stdout.strip()


def _fingerprint() -> str:
    return "\n".join([
        _git(PROD, "rev-parse", "HEAD"),
        _git(PROD, "for-each-ref", "--format=%(refname) %(objectname)"),
        _git(PROD, "worktree", "list", "--porcelain"),
    ])


def init() -> None:
    for d in (REPO, OUT, MERGE):
        shutil.rmtree(d, ignore_errors=True)
    for suffix in ("", "-wal", "-shm"):
        Path(str(TESTDB) + suffix).unlink(missing_ok=True)
    REPO.mkdir(parents=True)
    src = _p("projects")
    names = sorted(p.name for p in src.iterdir() if p.is_dir())
    for n in names:
        shutil.copytree(src / n, REPO / n)
    # ↓ вот сюда: имена проектов уже известны, sandbox ещё не в git
    for n in names:
        for f in ("check.md", "classifier.json"):
            p = TESTS / "fixtures" / n / f
            if not p.is_file():
                raise AssertionError(f"missing fixture: {p}")
    (REPO / WS_NAME).write_text(
        "workspace.projects(" + ", ".join(repr(n) for n in names) + ")\n",
        encoding="utf-8")
    
    _git(REPO, "init", "-q", "-b", "master")
    _git(REPO, "add", "-A")
    _git(REPO, "-c", "user.name=selftest", "-c", "user.email=t@t",
         "commit", "-q", "-m", "selftest baseline")
    _git(REPO, "tag", "selftest-base")
    db.ensure_test_db()
    for mod, name, val in (("fix", "verify_on_commit", "0"),
                           ("fix", "verify_on_merge", "0"),
                           ("track", "mode", "off"),
                           ("test", "emulate", "1")):
        db.test_set_param(mod, name, val)
    print(f"[selftest] init: repo={REPO} db={TESTDB} "
          f"projects={','.join(names)}")


def _child_env() -> dict:
    e = os.environ.copy()
    e.update({
        "TESTING": "1",
        "AI_CHECKER_DB": str(TESTDB),
        "AI_CHECKER_WORKSPACE": str(REPO / WS_NAME),
        "AI_CHECKER_OUT": str(OUT),
        "AI_CHECKER_MERGEAREA": str(MERGE),
        "GIT_AUTHOR_NAME": "selftest", "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "selftest", "GIT_COMMITTER_EMAIL": "t@t",
    })
    return e


def _reset_case(name: str) -> None:
    _git(REPO, "checkout", "-q", "-f", "master")
    _git(REPO, "reset", "-q", "--hard", "selftest-base")
    _git(REPO, "clean", "-qfd")
    for b in _git(REPO, "for-each-ref", "--format=%(refname:short)",
                  "refs/heads/").split():
        if b.startswith(("ai-checker-", "ai-baseline/")):
            _git(REPO, "branch", "-D", b)
    _git(REPO, "worktree", "prune")
    shutil.rmtree(MERGE, ignore_errors=True)
    shutil.rmtree(OUT / name, ignore_errors=True)
    with db.connect_test() as con:
        con.execute("DELETE FROM report WHERE project = ?", (name,))


def _install_report(name: str) -> None:
    body = (TESTS / "fixtures" / name / "check.md").read_text("utf-8")
    d = OUT / name
    d.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    (d / f"{ts}_{name}.md").write_text(body, encoding="utf-8")


def _eval(expr: str, name: str, journal: Path) -> tuple[bool, str]:
    parts = expr.split()
    if parts[0] == "status":
        c, l = (int(x) for x in parts[1].split("/"))
        with db.connect_test() as con:
            row = con.execute(
                "SELECT i.status FROM issue i JOIN report r "
                "ON r.id = i.report_id WHERE r.project=? AND i.chunk_id=? "
                "AND i.local_id=? ORDER BY r.id DESC LIMIT 1",
                (name, c, l)).fetchone()
        got = row["status"] if row else "(none)"
        return got == parts[3], f"got {got}"
    if parts[0] == "calls":
        entries = ([json.loads(ln) for ln in
                    journal.read_text("utf-8").splitlines() if ln.strip()]
                   if journal.is_file() else [])
        n = sum(1 for j in entries if j["kind"] == parts[1])
        return n == int(parts[3]), f"got {n}"
    if parts[0] == "branch":
        names = _git(REPO, "branch", "--list", parts[1]).split()
        return len(names) == int(parts[4]), f"got {names}"
    if parts[0] == "master":
        log = _git(REPO, "log", "--format=%B", "master")
        return " ".join(parts[2:]) in log, "subject not on master"
    if parts[0] == "file":
        text = (REPO / parts[1]).read_text("utf-8")
        return " ".join(parts[3:]) in text, "text not in file"
    raise AssertionError(f"unknown expectation syntax: {expr}")

def _dump(name: str, last) -> None:
    print(f"[selftest] --- diagnostics: {name} ---", file=sys.stderr)
    if last is not None:
        print(f"[selftest] last: make {last.args[1]} rc={last.returncode}",
              file=sys.stderr)
        print((last.stdout or "")[-4000:], file=sys.stderr)
        print((last.stderr or "")[-4000:], file=sys.stderr)
    with db.connect_test() as con:
        for r in con.execute(
                "SELECT i.chunk_id, i.local_id, i.status, i.reason "
                "FROM issue i JOIN report r ON r.id = i.report_id "
                "WHERE r.project = ? ORDER BY i.chunk_id, i.local_id",
                (name,)):
            print(f"[selftest] issue {r['chunk_id']}/{r['local_id']} "
                  f"{r['status']}: {(r['reason'] or '')[:300]}",
                  file=sys.stderr)

def exec_step(row: dict, reply: dict, name: str, journal: Path,
              env: dict) -> None:
    """One scenario reply: run the make target, then evaluate every
    testexpected row bound to (case, reply). On any failure the
    assertion carries the full make output — a rc=0 run with failed
    findings must not hide its reason."""
    target = reply["target"].format(name=name)
    r = subprocess.run(["make", target], cwd=TOOL, env=env,
                       text=True, capture_output=True)
    label = f"case {row['id']} reply {reply['replyid']} make {target}"
    if r.returncode != 0 and row["positive"]:
        raise AssertionError(f"{label} rc={r.returncode}\n"
                             f"{r.stdout}\n{r.stderr}")
    for e in db.test_expectations(row["id"], reply["replyid"]):
        ok, detail = _eval(e["expected_result"], name, journal)
        if not ok:
            raise AssertionError(
                f"{label} seq {e['seq']} "
                f"expect[{e['expected_result']}] ({e['descr']}): {detail}\n"
                f"-- make stdout --\n{r.stdout}\n"
                f"-- make stderr --\n{r.stderr}")


def _verdict(row: dict, name: str) -> None:
    """Coarse end-of-chain gate; the details live in testexpected."""
    with db.connect_test() as con:
        statuses = {r["status"] for r in con.execute(
            "SELECT i.status FROM issue i JOIN report r ON r.id=i.report_id "
            "WHERE r.project=?", (name,))}
    if row["positive"]:
        assert "merged" in statuses, f"positive case not merged: {statuses}"
    else:
        assert "merged" not in statuses and statuses & {"failed", "rejected"}, \
            f"negative case wrong end: {statuses}"


def run_case(row: dict) -> None:
    before = _fingerprint()
    name = row["name"]
    _reset_case(name)
    _install_report(name)
    journal = TESTS / "artifacts" / f"{name}.jsonl"
    journal.parent.mkdir(parents=True, exist_ok=True)
    journal.unlink(missing_ok=True)
    db.test_set_param("test", "journal", str(journal))
    env = _child_env()
    for reply in db.test_replies(row["category"]):
        exec_step(row, reply, name, journal, env)
    _verdict(row, name)
    after = _fingerprint()
    if after != before:
        raise AssertionError(f"MAIN REPO TOUCHED:\n{before}\n---\n{after}")
    print(f"[selftest] case {row['id']} {name}: OK")


def main() -> int:
    args = sys.argv[1:]
    if "--init" in args:
        init()
        return 0
    if not REPO.is_dir() or not TESTDB.is_file():
        print("[selftest] sandbox missing -> init")
        init()
    cases = db.test_cases()
    if args:
        cases = [c for c in cases if c["name"] in args or str(c["id"]) in args]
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
