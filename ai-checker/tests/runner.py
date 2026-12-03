"""Self-test orchestrator: one sandbox per scenario, zero shared state.

Sandbox layout (tests/artifacts/<stamp>_<scenario>/):
  repo/                 git toplevel (fresh init, no origin)
    ai-checker/         copy of src/  = tool ROOT for this run
      testprj1/...      pristine project copies (ROOT-relative edits)
  config/               test DB lives here
  reports/              AI_CHECKER_OUT
  mergearea/            AI_CHECKER_MERGEAREA
  emulate.jsonl         LLM call journal

A scenario is a module tests/scenarios/s*.py with run(T). T wraps the
sandbox: T.sh() runs tool CLIs as subprocesses (fresh import-time
constants per step), T.sql()/T.set_param() touch the test DB directly.
"""
from __future__ import annotations

import importlib.util
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

TOOL = Path(__file__).resolve().parent.parent          # ai-checker/
TESTS = TOOL / "tests"
ARTIFACTS = TESTS / "artifacts"
KEEP = int(os.environ.get("SELFTEST_KEEP", "5"))

ENV_KEYS = ("AI_CHECKER_PROJECTS_ROOT", "AI_CHECKER_WORKSPACE",
            "AI_CHECKER_OUT", "AI_CHECKER_CONFIG", "AI_CHECKER_DB",
            "AI_CHECKER_MERGEAREA", "AI_CHECKER_EMULATE_LLM",
            "AI_CHECKER_FIXTURES", "AI_CHECKER_EMULATE_JOURNAL")


class Harness:
    def __init__(self, run: Path):
        self.run = run
        self.repo = run / "repo"
        self.tool = self.repo / "ai-checker"
        self.env = os.environ.copy()
        for k in ENV_KEYS:
            self.env.pop(k, None)
        self.env.update({
            "AI_CHECKER_PROJECTS_ROOT": str(self.tool),
            "AI_CHECKER_WORKSPACE": str(TESTS / "workspace-test.py"),
            "AI_CHECKER_OUT": str(self.run / "reports"),
            "AI_CHECKER_CONFIG": str(self.run / "config"),
            "AI_CHECKER_DB": str(self.run / "config" / "check.db"),
            "AI_CHECKER_MERGEAREA": str(self.run / "mergearea"),
            "AI_CHECKER_EMULATE_LLM": "1",
            "AI_CHECKER_FIXTURES": str(TESTS / "fixtures"),
            "AI_CHECKER_EMULATE_JOURNAL": str(self.run / "emulate.jsonl"),
            "GIT_AUTHOR_NAME": "selftest", "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "selftest", "GIT_COMMITTER_EMAIL": "t@t",
        })

    # ── commands ────────────────────────────────────────────────────
    def sh(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        """Run a tool CLI: first arg is a src/ module name."""
        cmd = [sys.executable, str(self.tool / "src" / args[0]), *args[1:]]
        r = subprocess.run(cmd, cwd=self.repo, env=self.env,
                           text=True, capture_output=True)
        if check and r.returncode != 0:
            raise AssertionError(
                f"{' '.join(args)} rc={r.returncode}\n"
                f"-- stdout --\n{r.stdout}\n-- stderr --\n{r.stderr}")
        return r

    def git(self, *args: str) -> str:
        r = subprocess.run(["git", *args], cwd=self.repo, env=self.env,
                           text=True, capture_output=True, check=True)
        return r.stdout.strip()

    # ── db ──────────────────────────────────────────────────────────
    def sql(self, query: str, params: tuple = ()) -> list[dict]:
        con = sqlite3.connect(self.env["AI_CHECKER_DB"])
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

    # ── fixtures ────────────────────────────────────────────────────
    def install_check_report(self, project: str) -> Path:
        """Place fixtures/<proj>/check.md into OUT_ROOT so fix.py adopts it."""
        sys.path.insert(0, str(TOOL / "src"))
        try:
            import emulate
            body = emulate.check_markdown(project)
        finally:
            sys.path.pop(0)
        out = Path(self.env["AI_CHECKER_OUT"]) / project
        out.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        path = out / f"{ts}_{project}.md"
        path.write_text(body, encoding="utf-8")
        return path

    def journal(self) -> list[dict]:
        p = Path(self.env["AI_CHECKER_EMULATE_JOURNAL"])
        if not p.is_file():
            return []
        import json
        return [json.loads(ln) for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()]

    def status_of(self, key: str) -> str:
        """key = '<chunk>/<local>' of the latest run."""
        rows = self.sql("SELECT status FROM issue WHERE chunk_id = ? "
                        "AND local_id = ? ORDER BY id DESC LIMIT 1",
                        tuple(int(x) for x in key.split("/")))
        return rows[0]["status"] if rows else ""


def _prepare(T: Harness) -> None:
    """Fresh git repo + pristine projects + tool copy + empty config."""
    T.run.mkdir(parents=True, exist_ok=True)
    shutil.copytree(TOOL / "src", T.tool / "src")
    for proj in sorted(p for p in (TESTS / "projects").iterdir() if p.is_dir()):
        shutil.copytree(proj, T.tool / proj.name)
    T.git("init", "-q", "-b", "master")
    T.git("add", "-A")
    T.git("commit", "-q", "-m", "baseline")
    (T.run / "config").mkdir(parents=True, exist_ok=True)
    # verify off by default: test projects have no make targets
    T.set_param("fix", "verify_on_commit", "0")
    T.set_param("fix", "verify_on_merge", "0")
    T.set_param("track", "mode", "off")


def scenario_names() -> list[str]:
    return sorted(p.stem for p in (TESTS / "scenarios").glob("s*.py"))


def run_one(name: str) -> Path:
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
    except BaseException:
        _dump(T)
        raise
    print(f"[selftest] {name}: OK ({time.perf_counter() - t0:.1f}s) "
          f"artifacts: {run}")
    _cleanup()
    return run


def _dump(T: Harness) -> None:
    print(f"[selftest] FAILED artifacts: {T.run}", file=sys.stderr)
    for line in T.sql("SELECT runid, chunk_id, local_id, status FROM issue"):
        print(f"    issue {line['runid']}/{line['chunk_id']}/"
              f"{line['local_id']} = {line['status']}", file=sys.stderr)
    r = subprocess.run(["git", "log", "--oneline", "--all"], cwd=T.repo,
                       env=T.env, text=True, capture_output=True)
    print(f"    git log --all:\n{r.stdout}", file=sys.stderr)


def _cleanup() -> None:
    if not ARTIFACTS.is_dir():
        return
    for old in sorted(ARTIFACTS.iterdir(),
                      key=lambda p: p.stat().st_mtime)[:-KEEP]:
        shutil.rmtree(old, ignore_errors=True)


def main() -> int:
    names = sys.argv[1:] or scenario_names()
    failed = []
    for n in names:
        try:
            run_one(n)
        except BaseException as exc:  # noqa: BLE001
            print(f"[selftest] {n}: {type(exc).__name__}: {exc}",
                  file=sys.stderr)
            failed.append(n)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
