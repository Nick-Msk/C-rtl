#!/usr/bin/env python3
"""Return Make knobs (KEY=) relevant to a given ai-* target."""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MK_FILES = [ROOT / "ai-checker.mk", *sorted((ROOT / "mk").glob("*.mk"))]

_INTERNAL = {"AI_CHECKER_DIR", "AI_CHECKER_ROOT", "AI_CHECKER_PROJECTS", "AI_RUN", "AI_TRUE_WORDS"}
_KNOB_RE = re.compile(r"^([A-Z][A-Z0-9_]*)[ \t]*\?=", re.MULTILINE)
_ASSIGN_RE = re.compile(r"^([A-Z][A-Z0-9_]*)[ \t]*[:+?]?=[ \t]*((?:[^\n\\]|\\\n)*)", re.MULTILINE)
_DEFINE_RE = re.compile(r"^define[ \t]+([a-zA-Z0-9_-]+)\n(.*?)^endef", re.MULTILINE | re.DOTALL)
_RULE_RE = re.compile(r"^([a-zA-Z0-9_%-]+):([^\n]*)(?:\n\t[^\n]*)*", re.MULTILINE)
_VAR_RE = re.compile(r"\$\(([a-zA-Z0-9_-]+)\)")


def _parse_all() -> tuple[set[str], dict[str, str], dict[str, tuple[list[str], str]]]:
    knobs: set[str] = set()
    macros: dict[str, str] = {}
    rules: dict[str, tuple[list[str], str]] = {}

    for path in MK_FILES:
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        knobs.update(k for k in _KNOB_RE.findall(text) if k not in _INTERNAL)
        for m in _ASSIGN_RE.finditer(text):
            macros[m.group(1)] = macros.get(m.group(1), "") + " " + m.group(2)
        for m in _DEFINE_RE.finditer(text):
            macros[m.group(1)] = macros.get(m.group(1), "") + " " + m.group(2)
        for m in _RULE_RE.finditer(text):
            tgt = m.group(1)
            deps = [d for d in m.group(2).split() if not d.startswith("#")]
            rules[tgt] = (deps, m.group(0))
    return knobs, macros, rules


def _match_rule(target: str, rules: dict[str, tuple[list[str], str]]) -> str | None:
    if target in rules:
        return target
    # Сначала проверяем более длинные шаблоны (ai-fix-propose-% раньше ai-fix-%)
    for pat in sorted(rules, key=len, reverse=True):
        if pat.endswith("-%") and target.startswith(pat[:-1]):
            return pat
    return None


def knobs_for(target: str) -> list[str]:
    knobs, macros, rules = _parse_all()
    if not target:
        return sorted(f"{k}=" for k in knobs)

    start = _match_rule(target, rules)
    if not start:
        return sorted(f"{k}=" for k in knobs)

    seen_rules: set[str] = set()
    seen_vars: set[str] = set()
    rule_stack = [start]
    var_stack: list[str] = []
    used: set[str] = set()

    while rule_stack:
        cur = rule_stack.pop()
        if cur in seen_rules or cur not in rules:
            continue
        seen_rules.add(cur)
        deps, body = rules[cur]
        var_stack.extend(_VAR_RE.findall(body))
        for d in deps:
            if (m := _match_rule(d, rules)):
                rule_stack.append(m)

    while var_stack:
        v = var_stack.pop()
        if v in seen_vars:
            continue
        seen_vars.add(v)
        if v in knobs:
            used.add(v)
        if v in macros:
            var_stack.extend(_VAR_RE.findall(macros[v]))

    return sorted(f"{v}=" for v in used)


def list_modules() -> int:
    sys.path.insert(0, str(ROOT / "src"))
    import db
    from db.bootstrap import load_db
    from paths import ProjectPaths

    pp = ProjectPaths.current()
    load_db(pp.db_path)
    for m in db.proj_modules():
        if not m["excl"]:
            print(m["name"])
    return 0


def main() -> int:
    target = sys.argv[1].strip() if len(sys.argv) > 1 else ""
    if target == "modules":
        return list_modules()
    for line in knobs_for(target):
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
