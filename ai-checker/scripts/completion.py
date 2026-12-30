#!/usr/bin/env python3
"""Return Make knobs (KEY=) relevant to a given ai-* target."""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MK_FILES = [ROOT / "ai-checker.mk", *sorted((ROOT / "mk").glob("*.mk"))]

_KNOB_RE = re.compile(r"^([A-Z][A-Z0-9_]*)[ \t]*\?=", re.MULTILINE)
_RULE_RE = re.compile(r"^([a-zA-Z0-9_%-]+):([^\n]*)(?:\n\t[^\n]*)*", re.MULTILINE)
_VAR_RE = re.compile(r"\$\(([A-Z][A-Z0-9_]*)\)")


def _parse_all() -> tuple[set[str], dict[str, tuple[list[str], str]]]:
    knobs: set[str] = set()
    rules: dict[str, tuple[list[str], str]] = {}
    for path in MK_FILES:
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        knobs.update(_KNOB_RE.findall(text))
        for m in _RULE_RE.finditer(text):
            tgt = m.group(1)
            deps = [d for d in m.group(2).split() if not d.startswith("#")]
            rules[tgt] = (deps, m.group(0))
    return knobs, rules


def _match_rule(target: str, rules: dict[str, tuple[list[str], str]]) -> str | None:
    if target in rules:
        return target
    for pat in rules:
        if pat.endswith("-%") and target.startswith(pat[:-1]):
            return pat
    return None


def knobs_for(target: str) -> list[str]:
    knobs, rules = _parse_all()
    start = _match_rule(target, rules)
    if not start:
        return sorted(f"{k}=" for k in knobs)

    seen: set[str] = set()
    stack = [start]
    used: set[str] = set()
    while stack:
        cur = stack.pop()
        if cur in seen or cur not in rules:
            continue
        seen.add(cur)
        deps, body = rules[cur]
        used.update(v for v in _VAR_RE.findall(body) if v in knobs)
        for d in deps:
            if (m := _match_rule(d, rules)):
                stack.append(m)
    return sorted(f"{v}=" for v in used)


def main() -> int:
    target = sys.argv[1].strip() if len(sys.argv) > 1 else ""
    for line in knobs_for(target):
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
