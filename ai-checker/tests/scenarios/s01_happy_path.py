"""Happy path: adopt report -> classify (emulated) -> commit -> merge.

Asserts the whole lifecycle without a single network call:
statuses move added -> proposed-to-fix/analyze-by-dev/no-action ->
fixed -> merged; the LLM journal shows exactly 3 classify calls and
zero calls during commit (cached proposals) and merge.
"""
from __future__ import annotations


def run(T) -> None:
    T.install_check_report("testprj1")

    # 1. classify (dry-run), emulated
    out = T.sh("fix.py", "--project", "testprj1")
    assert "LOCAL:" in out.stdout, out.stdout
    assert T.status_of("1/1") == "proposed-to-fix"
    assert T.status_of("1/2") == "analyze-by-dev"
    assert T.status_of("1/1001") == "no-action"
    calls = [j for j in T.journal() if j["kind"] == "classify"]
    assert len(calls) == 3, calls

    # 2. cached re-run must not touch the LLM
    T.sh("fix.py", "--project", "testprj1")
    assert len(T.journal()) == 3, T.journal()

    # 3. commit the local one
    T.sh("fix.py", "--project", "testprj1", "--apply", "--only", "1/1")
    assert T.status_of("1/1") == "fixed"
    branches = T.git("branch", "--list", "ai-checker-testprj1-*")
    assert branches, "fix branch missing"
    assert len(T.journal()) == 3, "commit must not call the LLM"

    # 4. merge lands it on master
    T.sh("merge.py", "--project", "testprj1")
    assert T.status_of("1/1") == "merged"
    log = T.git("log", "--oneline", "master")
    assert "Check fopen result in parse_int" in log, log
    assert not T.git("branch", "--list", "ai-checker-testprj1-*"), \
        "branch must be deleted after merge"
    src = (T.tool / "testprj1" / "src" / "main.c").read_text(encoding="utf-8")
    assert "if (!f)" in src, src
    