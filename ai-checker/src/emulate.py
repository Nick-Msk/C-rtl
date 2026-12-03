"""LLM emulation for the self-test machine.

fix.py/testbuild.py already call this module at three points:
  emulate.enabled()                       — gate instead of network
  emulate.classifier_verdict(proj, id)    — verdict dict from fixture
  emulate.MissingFixture                  — absent fixture = LLM error
Retries are disabled under emulation by testbuild._retry_model.

Fixtures live in tests/fixtures/<project>/:
  classifier.json   {finding_id: verdict}   — classify/propose answers
  check.md          ready-made check report — installed by scenarios
Every emulated call is appended to AI_CHECKER_EMULATE_JOURNAL (jsonl),
so scenarios can assert 'the LLM was called exactly N times'.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import db
from common import AI_ROOT

_TRUTHY = {"1", "true", "yes", "on"}

_TESTING = os.environ.get("TESTING", "").strip().lower() in ("1", "true", "yes", "on")


def enabled() -> bool:
    return _TESTING or bool(db.get_param("test", "emulate", False))


def fixtures_dir() -> Path:
    p = Path(str(db.get_param("test", "fixtures", "tests/fixtures")))
    return p if p.is_absolute() else AI_ROOT / p


def journal_path() -> Path:
    p = Path(str(db.get_param("test", "journal", "tests/artifacts/emulate.jsonl")))
    return p if p.is_absolute() else AI_ROOT / p


class MissingFixture(Exception):
    """No fixture for this project/finding — surfaces as an LLM error."""


def _journal(entry: dict) -> None:
    p = journal_path()
    if p is None:
        return
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


def journal_entries() -> list[dict]:
    p = journal_path()
    if p is None or not p.is_file():
        return []
    return [json.loads(ln) for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()]


def _load_json(project: str, name: str) -> dict:
    p = fixtures_dir() / project / name
    if not p.is_file():
        raise MissingFixture(f"no fixture {p}")
    return json.loads(p.read_text(encoding="utf-8"))


def classifier_verdict(project: str, finding_id) -> dict:
    """Verdict dict in _ask_classifier's contract: class/reason/edits/..."""
    data = _load_json(project, "classifier.json")
    key = str(finding_id)
    if key not in data:
        raise MissingFixture(
            f"classifier.json[{project}] has no {key!r}; "
            f"keys: {', '.join(sorted(data))}")
    _journal({"kind": "classify", "project": project, "finding": key})
    return data[key]


def check_markdown(project: str) -> str:
    """Ready-made check report body (scenarios install it into OUT_ROOT)."""
    p = fixtures_dir() / project / "check.md"
    if not p.is_file():
        raise MissingFixture(f"no fixture {p}")
    _journal({"kind": "check", "project": project})
    return p.read_text(encoding="utf-8")