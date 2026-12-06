"""LLM emulation for the self-test machine.

Contract used by fix.py / testbuild.py:
  emulate.enabled()                    — gate instead of network
  emulate.classifier_verdict(proj, id) — verdict dict from fixture
  emulate.MissingFixture               — absent fixture = LLM error
Retries are disabled under emulation by testbuild._retry_model.

Everything configurable lives in test.* params (db is the single
source of truth): fixtures dir, journal path, fixture filenames,
emulate flag. TESTING=1 is only the transport guarantee that makes
children read the TEST db; it also force-enables emulation.
Every emulated call is appended to the journal (jsonl), so scenarios
can assert 'the LLM was called exactly N times'.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import db

_TESTING = os.environ.get("TESTING", "").strip().lower() in ("1", "true", "yes", "on")


class MissingFixture(Exception):
    """No fixture for this project/finding — surfaces as an LLM error."""


def enabled() -> bool:
    return _TESTING or bool(db.test_param("emulate"))


def fixtures_dir() -> Path:
    return db.test_path("fixtures")


def journal_path() -> Path:
    return db.test_path("journal")


def _journal(entry: dict) -> None:
    p = journal_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


def journal_entries() -> list[dict]:
    p = journal_path()
    if not p.is_file():
        return []
    return [json.loads(ln) for ln in
            p.read_text(encoding="utf-8").splitlines() if ln.strip()]


def _load_json(project: str, name: str) -> dict:
    p = fixtures_dir() / project / name
    if not p.is_file():
        raise MissingFixture(f"no fixture {p}")
    return json.loads(p.read_text(encoding="utf-8"))


def classifier_verdict(project: str, finding_id) -> dict:
    """Verdict dict in _ask_classifier's contract: class/reason/edits/..."""
    name = db.test_fixture("classifier")
    data = _load_json(project, name)
    key = str(finding_id)
    if key not in data:
        raise MissingFixture(
            f"{name}[{project}] has no {key!r}; "
            f"keys: {', '.join(sorted(data))}")
    _journal({"kind": "classify", "project": project, "finding": key})
    return data[key]


def check_markdown(project: str) -> str:
    """Ready-made check report body (scenarios install it into OUT_ROOT)."""
    p = fixtures_dir() / project / db.test_fixture("report")
    if not p.is_file():
        raise MissingFixture(f"no fixture {p}")
    _journal({"kind": "check", "project": project})
    return p.read_text(encoding="utf-8")
