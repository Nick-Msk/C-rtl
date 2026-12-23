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

TOOL = Path(__file__).resolve().parent.parent
TESTS = TOOL / "tests"
sys.path.insert(0, str(TOOL / "src"))

import llm_stub  # noqa: E402  tests/, sys.path[0]
from db import base as db  # noqa: E402  main_db_path/get_param/schema_drift/point_at_main
from db import (
    testbase,  # noqa: E402  всё test_* + ensure/use_test_db
    testparams,  # noqa: E402  OVERRIDES (бывш. db_testparams)
)

db.point_at_main()               # runner читает MAIN; TEST — через use_test_db()
TESTDB = testbase.test_db_path()

def _p(name: str) -> Path:
    return testbase.test_path(name)

REPO, OUT, MERGE = _p("repo"), _p("out"), _p("mergearea")
PROD = Path(subprocess.run(["git", "rev-parse", "--show-toplevel"],
                           cwd=TOOL, text=True, capture_output=True,
                           check=True).stdout.strip())


def _bootstrap_params(stub_url: str | None = None) -> None:
    """runner IS the bootstrap: MAIN test.* -> TEST db ordinary params.
    Same map at init (no stub yet) and per case (stub url substituted)."""
    real = str(db.get_param("track", "gitea_repo", ""))
    for (mod, name), (src, literal) in testbase.testparams.OVERRIDES.items():
        if (mod, name) == ("llm", "url"):
            if stub_url is None:
                continue
            val = stub_url
        else:
            val = str(db.get_param("test", src, literal)) if src else literal
        if (mod, name) == ("track", "gitea_repo") and (not val or val == real):
            raise AssertionError(
                f"test.track_repo={val!r} must differ from "
                f"track.gitea_repo={real!r}")
        testbase.test_set_param(mod, name, val)
    testbase.test_sync_tracker_enabled()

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
    fixtures = testbase.test_fixture_files()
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
    fixtures = testbase.test_fixture_files()
    for n in names:
        _copy_project(src / n, REPO / n)
        for f in fixtures:
            p = _p("fixtures") / n / f
            if not p.is_file():
                raise AssertionError(f"missing fixture: {p}")
    return names


def _git_baseline(names: list[str]) -> None:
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
    testbase.ensure_test_db()
    drift = db.schema_drift()
    if drift:
        raise AssertionError("schema drift (check.sql vs MAIN):\n  "
                             + "\n  ".join(drift))
    _bootstrap_params()


def _baseline_files() -> list[str]:
    """Prove the invariant on the real git index, not on the copy plan."""
    tracked = _git(REPO, "ls-files").splitlines()
    stray = [t for t in tracked if Path(t).name in testbase.test_fixture_files()]
    if stray:
        raise AssertionError(f"init: fixtures committed into sandbox: {stray}")
    return tracked


def _child_env() -> dict:
    e = os.environ.copy()
    e.update({
        "TESTING": "1",
        "AI_CHECKER_DB": str(TESTDB),
        "AI_CHECKER_ROOT": str(REPO),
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
    testbase.test_clear_project(name)


def _eval(expr: str, name: str, journal: Path) -> tuple[bool, str]:
    expr = expr.format(name=name)
    parts = expr.split()
    if parts[0] == "status":
        c, l = (int(x) for x in parts[1].split("/"))
        got = testbase.test_issue_status(name, c, l)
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
        if parts[1] == "count":
            n = testbase.test_remote_count(name)
            return n == int(parts[3]), f"got {n}"
        c, l = (int(x) for x in parts[2].split("/"))
        got = testbase.test_remote_status(name, c, l)
        return got == parts[4], f"got {got}"
    if parts[0] == "master":
        log = _git(REPO, "log", "--format=%B", "master")
        return " ".join(parts[2:]) in log, "subject not on master"
    if parts[0] == "file":
        text = (REPO / parts[1]).read_text("utf-8")
        return " ".join(parts[3:]) in text, "text not in file"
    raise AssertionError(f"unknown expectation syntax: {expr}")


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
                    
    for e in testbase.test_expectations(row["id"], reply["replyid"]):
        ok, detail = _eval(e["expected_result"], name, journal)
        if not ok:
            raise AssertionError(
                f"{label} seq {e['seq']} "
                f"expect[{e['expected_result']}] ({e['descr']}): {detail}\n"
                f"-- make stdout --\n{r.stdout}\n"
                f"-- make stderr --\n{r.stderr}")


def _verdict(row: dict, name: str) -> None:
    """Coarse end-of-chain gate; the details live in testexpected."""
    statuses = testbase.test_project_statuses(name)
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
                              {"report": testbase.test_fixture("report"),
                               "classifier": testbase.test_fixture("classifier")},
                               project=name)
    try:
        _bootstrap_params(url)
        env = _child_env()
        for reply in testbase.test_replies(row["category"]):
            exec_step(row, reply, name, journal, env)
        _verdict(row, name)
    finally:
        srv.shutdown()
        srv.server_close()

    after = _fingerprint()
    if after != before:
        raise AssertionError(f"MAIN REPO TOUCHED:\n{before}\n---\n{after}")
    print(f"[selftest] case {row['id']} {name}: OK")


def _reset_tracker() -> None:
    import tracker_common
    with testbase.use_test_db(): # not sure
        dest = (f"{db.get_param('track', 'gitea_owner', '')}/"
                f"{db.get_param('track', 'gitea_repo', '')}")
        if not tracker_common.reset_tracker_repo(dest):
            raise AssertionError("init: tracker sandbox not reset "
                                 "(see [tracker] message above)")


def init() -> None:
    _wipe_sandbox()
    names = _install_projects()
    _git_baseline(names)
    _seed_sandbox_db()
    _reset_tracker()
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
    cases = testbase.test_cases()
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
