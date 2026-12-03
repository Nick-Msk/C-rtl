"""Self-test orchestrator. Isolation is PHYSICAL, not env-based:

  <run>/repo/                  fresh `git init` (the only git the tool sees)
    ai-checker/src/            copy of the real src/ (tests current code)
    ai-checker/config/         EMPTY -> check.db created fresh by schema
    testws/testprj1..3         copies of tests/projects/*
    ai-checker.workspace.py    generated descriptor, absolute sandbox paths
    mergearea/                 worktrees of the sandbox repo only

No env override of ROOT/DB is assumed to exist in common.py/db.py:
the copy reproduces the real relative layout, so every default
(config/, reports/, workspace lookup) lands inside the sandbox.
The main repo is fingerprinted before/after; any change = failure.
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

TOOL = Path(__file__).resolve().parent.parent
TESTS = TOOL / "tests"
ARTIFACTS = TESTS / "artifacts"
KEEP = int(os.environ.get("SELFTEST_KEEP", "5"))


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


class Harness:
    def __init__(self, run: Path):
        self.run = run
        self.repo = run / "repo"
        self.tool = self.repo / "ai-checker"
        self.ws = self.repo / "testws"
        self.db: Path | None = None
        self.env = os.environ.copy()
        for k in ("AI_CHECKER_DB", "AI_CHECKER_CONFIG", "AI_CHECKER_OUT",
                  "AI_CHECKER_ROOT", "AI_CHECKER_WORKSPACE",
                  "AI_CHECKER_PROJECTS_ROOT", "AI_CHECKER_MERGEAREA"):
            self.env.pop(k, None)          # no half-known switches leak in
        self.env.update({
            "PYTHONPATH": str(self.tool / "src"),
            "AI_CHECKER_EMULATE_LLM": "1",
            "AI_CHECKER_FIXTURES": str(TESTS / "fixtures"),
            "AI_CHECKER_EMULATE_JOURNAL": str(run / "emulate.jsonl"),
            "AI_CHECKER_MERGEAREA": str(self.repo / "mergearea"),
            "GIT_AUTHOR_NAME": "selftest", "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "selftest", "GIT_COMMITTER_EMAIL": "t@t",
        })

    def sh(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        cmd = [sys.executable, str(self.tool / "src" / args[0]), *args[1:]]
        r = subprocess.run(cmd, cwd=self.repo, env=self.env,
                           text=True, capture_output=True)
        if check and r.returncode != 0:
            raise AssertionError(f"{' '.join(args)} rc={r.returncode}\n"
                                 f"-- stdout --\n{r.stdout}\n"
                                 f"-- stderr --\n{r.stderr}")
        return r

    def git(self, *args: str) -> str:
        return _git(self.repo, *args)

    def find_db(self) -> Path:
        if self.db is None:
            hits = sorted(self.repo.rglob("*.db"))
            if not hits:
                raise AssertionError("no sqlite db created inside sandbox")
            self.db = hits[0]
        return self.db

    def sql(self, query: str, params: tuple = ()) -> list[dict]:
        con = sqlite3.connect(self.find_db())
        con.row_factory = sqlite3.Row
        try:
            rows = [dict(r) for r in con.execute(query, params).fetchall()]
            con.commit()
            return rows
        finally:
            con.close()

    def set_param(self, module: str, name: str, value: str) -> None:
        self.sql("INSERT OR IGNORE INTO modules(name, descr) VALUES (?, '')",
                 (module,))
        self.sql("INSERT INTO params(module, name, value, default_value, dt) "
                 "VALUES (?, ?, ?, ?, datetime('now')) "
                 "ON CONFLICT(module, name) DO UPDATE SET value = excluded.value",
                 (module, name, value, value))

    def out_root(self) -> Path:
        r = subprocess.run(
            [sys.executable, "-c",
             "from common import OUT_ROOT; print(OUT_ROOT)"],
            cwd=self.repo, env=self.env, text=True,
            capture_output=True, check=True)
        return Path(r.stdout.strip())

    def install_check_report(self, project: str) -> Path:
        body = (TESTS / "fixtures" / project / "check.md").read_text("utf-8")
        out = self.out_root() / project
        out.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        p = out / f"{ts}_{project}.md"
        p.write_text(body, encoding="utf-8")
        return p

    def journal(self) -> list[dict]:
        p = Path(self.env["AI_CHECKER_EMULATE_JOURNAL"])
        if not p.is_file():
            return []
        return [json.loads(ln) for ln in
                p.read_text("utf-8").splitlines() if ln.strip()]

    def status_of(self, key: str) -> str:
        c, l = (int(x) for x in key.split("/"))
        rows = self.sql("SELECT status FROM issue WHERE chunk_id=? "
                        "AND local_id=? ORDER BY id DESC LIMIT 1", (c, l))
        return rows[0]["status"] if rows else ""


def _prepare(T: Harness) -> None:
    T.run.mkdir(parents=True, exist_ok=True)
    T.repo.mkdir()
    shutil.copytree(TOOL / "src", T.tool / "src")
    (T.tool / "config").mkdir()                 # EMPTY: fresh db, never prod
    T.ws.mkdir()
    for proj in sorted(p for p in (TESTS / "projects").iterdir() if p.is_dir()):
        shutil.copytree(proj, T.ws / proj.name)
    paths = ", ".join(repr(str(p)) for p in sorted(T.ws.iterdir()) if p.is_dir())
    (T.repo / "ai-checker.workspace.py").write_text(
        "from pathlib import Path\n"
        f"def project_paths():\n    return [Path(p) for p in ({paths},)]\n",
        encoding="utf-8")
    T.git("init", "-q", "-b", "master")
    T.git("add", "-A")
    T.git("commit", "-q", "-m", "baseline")
    T.sh("status.py", "--json", check=False)    # force connect() -> schema
    T.set_param("fix", "verify_on_commit", "0")
    T.set_param("fix", "verify_on_merge", "0")
    T.set_param("track", "mode", "off")


def scenario_names() -> list[str]:
    return sorted(p.stem for p in (TESTS / "scenarios").glob("s*.py"))


def run_one(name: str) -> Path:
    main_repo = Path(_git(TOOL, "rev-parse", "--show-toplevel"))
    before = _fingerprint(main_repo)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    run = ARTIFACTS / f"{stamp}_{name}"
    T = Harness(run)
    _prepare(T)
    spec = importlib.util.spec_from_file_location(
        f"scenario_{name}", TESTS / "scenarios" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    t0 = time.perf_counter()
    try:
        mod.run(T)
    finally:
        after = _fingerprint(main_repo)
        if after != before:
            raise AssertionError(
                f"MAIN REPO TOUCHED by {name}:\n{before}\n---\n{after}")
    print(f"[selftest] {name}: OK ({time.perf_counter() - t0:.1f}s) "
          f"artifacts: {run}")
    _cleanup()
    return run


def _cleanup() -> None:
    if ARTIFACTS.is_dir():
        for old in sorted(ARTIFACTS.iterdir(),
                          key=lambda p: p.stat().st_mtime)[:-KEEP]:
            shutil.rmtree(old, ignore_errors=True)


def main() -> int:
    failed = []
    for n in sys.argv[1:] or scenario_names():
        try:
            run_one(n)
        except BaseException as exc:  # noqa: BLE001
            print(f"[selftest] {n}: {type(exc).__name__}: {exc}",
                  file=sys.stderr)
            failed.append(n)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())