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
from pathlib import Path

import db
import db_testparams
import llm_stub

TOOL = Path(__file__).resolve().parent.parent
TESTS = TOOL / "tests"
sys.path.insert(0, str(TOOL / "src"))

SANDBOX_PARAMS = (("fix", "verify_on_commit", "1"),
                           ("fix", "verify_on_merge", "1"),
                           ("fix", "verify_targets", "all-{project},run-{project}"),
                           ("fix", "keep_failed_worktree", "0"),
                           ("test", "emulate", "1"))

TESTDB = db.test_db_path()

def _p(name: str) -> Path:
    return db.test_path(name)

REPO, OUT, MERGE = _p("repo"), _p("out"), _p("mergearea")
WS_NAME = str(db.get_param("test", "workspace", "selftest.workspace.py"))
PROD = Path(subprocess.run(["git", "rev-parse", "--show-toplevel"],
                           cwd=TOOL, text=True, capture_output=True,
                           check=True).stdout.strip())


def _bootstrap_params(stub_url: str) -> None:
    """runner IS the bootstrap: MAIN test.* -> TEST db ordinary params."""
    real = str(db.get_param("track", "gitea_repo", ""))
    for (mod, name), (src, literal) in db_testparams.OVERRIDES.items():
        val = str(db.get_param("test", src, literal)) if src else literal
        if (mod, name) == ("llm", "url"):
            val = stub_url
        if (mod, name) == ("track", "gitea_repo") and (not val or val == real):
            raise AssertionError(
                f"test.track_repo={val!r} must differ from track.gitea_repo={real!r}")
        db.test_set_param(mod, name, val)
    with db.connect_test() as con:
        con.execute("UPDATE trackers SET enabled = (tracker = 'gitea')")

def _git(cwd: Path, *args: str) -> str:
    r = subprocess.run(["git", *args], check=False, cwd=cwd,
                       text=True, capture_output=True)
    if r.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} in {cwd}: {r.stderr.strip()}")
    return r.stdout.strip()


def _fingerprint() -> str:
    return "\n".join([
        _git(PROD, "rev-parse", "HEAD"),
        _git(PROD, "for-each-ref", "--format=%(refname) %(objectname)"),
        _git(PROD, "worktree", "list", "--porcelain"),
    ])


def _copy_project(src: Path, dst: Path) -> None:
    fixtures = db.test_fixture_files()
    stray = [n for n in fixtures if (src / n).exists()]
    if stray:
        raise AssertionError(
            f"{', '.join(stray)} found in {src} — fixtures belong in "
            f"{_p('fixtures') / src.name}/, not in the project tree")
    shutil.copytree(src, dst, ignore=shutil.ignore_patterns(*fixtures))


def _wipe_sandbox() -> None:
    """Full reset. mergearea FIRST: its worktrees point into REPO/.git,
    killing the repo first orphans them. No ignore_errors — a failed
    wipe must abort, not silently reuse the previous sandbox."""
    for d in (MERGE, OUT, REPO):
        if d.exists():
            shutil.rmtree(d)
    for suffix in ("", "-wal", "-shm"):
        Path(str(TESTDB) + suffix).unlink(missing_ok=True)
    shutil.rmtree(TESTS / "artifacts", ignore_errors=True)
    if REPO.exists():
        raise AssertionError(f"init: cannot wipe {REPO}")


def _install_projects() -> list[str]:
    """Code-only trees into the fresh repo + the matching fixtures must
    exist. One pass over names; fixture filenames come from params."""
    src = _p("projects")
    names = sorted(p.name for p in src.iterdir() if p.is_dir())
    if not names:
        raise AssertionError(f"init: no projects in {src}")
    REPO.mkdir(parents=True)
    fixtures = db.test_fixture_files()
    for n in names:
        _copy_project(src / n, REPO / n)
        for f in fixtures:
            p = _p("fixtures") / n / f
            if not p.is_file():
                raise AssertionError(f"missing fixture: {p}")
    return names


def _git_baseline(names: list[str]) -> None:
    (REPO / WS_NAME).write_text(
        "workspace.projects(" + ", ".join(repr(n) for n in names) + ")\n",
        encoding="utf-8")
    # build interface of the sandbox: mirrors ngutils' root Makefile
    # (forwarding targets). MUST be committed — worktrees check out the
    # baseline sha, a target absent there fails every verify.
    (REPO / "Makefile").write_text(
        "all-%:\n\t@$(MAKE) -C $* all\n"
        "run-%:\n\t@$(MAKE) -C $* run\n"
        "test-%:\n\t@$(MAKE) -C $* test\n",
        encoding="utf-8")
    _git(REPO, "init", "-q", "-b", "master")
    _git(REPO, "add", "-A")
    _git(REPO, "-c", "user.name=selftest", "-c", "user.email=t@t",
         "commit", "-q", "-m", "selftest baseline")
    _git(REPO, "tag", "selftest-base")


def _seed_sandbox_db() -> None:
    db.ensure_test_db()
    drift = db.schema_drift()
    if drift:
        raise AssertionError("schema drift (check.sql vs MAIN):\n  "
                             + "\n  ".join(drift))
    for mod, name, val in SANDBOX_PARAMS:
        db.test_set_param(mod, name, val)


def _baseline_files() -> list[str]:
    """Prove the invariant on the real git index, not on the copy plan."""
    tracked = _git(REPO, "ls-files").splitlines()
    stray = [t for t in tracked if Path(t).name in db.test_fixture_files()]
    if stray:
        raise AssertionError(f"init: fixtures committed into sandbox: {stray}")
    return tracked


# def init() -> None:
#     _wipe_sandbox()
#     names = _install_projects()
#     _git_baseline(names)
#     _seed_sandbox_db()
#     tracked = _baseline_files()
    
#     print(f"[selftest] init: repo={REPO} db={TESTDB} "
#           f"projects={','.join(names)}")
#     print(f"[selftest] baseline: {len(tracked)} file(s): "
#           f"{', '.join(tracked)}")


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


def _eval(expr: str, name: str, journal: Path) -> tuple[bool, str]:
    expr = expr.format(name=name)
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
        names = _git(REPO, "branch", "--list", parts[1],
                     "--format=%(refname:short)").split()
        return len(names) == int(parts[4]), f"got {names}"

    if parts[0] == "remote":
        with db.connect_test() as con:
            if parts[1] == "count":
                n = con.execute(
                    "SELECT COUNT(*) FROM issue_remote rm "
                    "JOIN issue i ON i.id = rm.issue_id "
                    "JOIN report r ON r.id = i.report_id "
                    "WHERE r.project = ? AND rm.dry = 0 "
                    "AND rm.remote_id != ''", (name,)).fetchone()[0]
                return n == int(parts[3]), f"got {n}"
            c, l = (int(x) for x in parts[2].split("/"))
            row = con.execute(
                "SELECT rm.remote_status FROM issue_remote rm "
                "JOIN issue i ON i.id = rm.issue_id "
                "JOIN report r ON r.id = i.report_id "
                "WHERE r.project = ? AND i.chunk_id = ? AND i.local_id = ? "
                "AND rm.dry = 0 ORDER BY rm.rowid DESC LIMIT 1",
                (name, c, l)).fetchone()
        got = row["remote_status"] if row else "(none)"
        return got == parts[4], f"got {got}"
    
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
    r = subprocess.run(["make", target], check=False, cwd=TOOL, env=env,
                       text=True, capture_output=True)
    label = f"case {row['id']} reply {reply['replyid']} make {target}"
    if r.returncode != 0 and row["positive"]:
        raise AssertionError(f"{label} rc={r.returncode}\n"
                             f"{r.stdout}\n{r.stderr}")
    else:
        for stream in (r.stdout, r.stderr):
            for ln in (stream or "").splitlines():
                s = ln.strip()
                if s.startswith(("VERIFY", "COMMITTED", "MERGED", "RECORDED",
                                 "KEPT", "SKIP", "retry", "[tracker]")):
                    print(f"[selftest]   {s}")
                    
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
        assert "merged" not in statuses and "fixed" not in statuses, \
            f"negative case must not land a fix: {statuses}"
        assert statuses & {"no-action", "analyze-by-dev", "failed", "rejected"}, \
            f"negative case wrong end: {statuses}"


def run_case(row: dict) -> None:
    before = _fingerprint()
    name = row["name"]
    _reset_case(name)
    journal = TESTS / "artifacts" / f"{name}.jsonl"
    journal.parent.mkdir(parents=True, exist_ok=True)
    journal.unlink(missing_ok=True)

    srv, url = llm_stub.serve(_p("fixtures"), 
                              journal,
                              {"report": db.test_fixture("report"),
                               "classifier": db.test_fixture("classifier")},
                               project=name)
    try:
        _bootstrap_params(url)
        env = _child_env()
        for reply in db.test_replies(row["category"]):
            exec_step(row, reply, name, journal, env)
        _verdict(row, name)
    finally:
        srv.shutdown()
        srv.server_close()

    after = _fingerprint()
    if after != before:
        raise AssertionError(f"MAIN REPO TOUCHED:\n{before}\n---\n{after}")
    print(f"[selftest] case {row['id']} {name}: OK")

def _ensure_tracker() -> None:
    import tracker_common
    with db.use_test_db():
        if not tracker_common.ensure_tracker_repo():
            raise AssertionError("init: tracker repo not ready "
                                 "(see [tracker] message above)")


def init() -> None:
    _wipe_sandbox()
    names = _install_projects()
    _git_baseline(names)
    _seed_sandbox_db()
    _ensure_tracker()
    tracked = _baseline_files()
    
    print(f"[selftest] init: repo={REPO} db={TESTDB} "
          f"projects={','.join(names)}")
    print(f"[selftest] baseline: {len(tracked)} file(s): "
          f"{', '.join(tracked)}")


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
