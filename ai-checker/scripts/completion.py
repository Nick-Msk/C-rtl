#!/usr/bin/env python3
"""Shell completion & help helper for ai-checker Make targets and knobs."""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MK_FILES = [ROOT / "ai-checker.mk", *sorted((ROOT / "mk").glob("*.mk"))]

_INTERNAL = {"AI_CHECKER_DIR", "AI_CHECKER_ROOT", 
             "AI_CHECKER_PROJECTS", "AI_RUN", "AI_TRUE_WORDS",
             "AI_RUNS_DIR", "EMBED_PG_DIR"}

_KNOB_RE = re.compile(r"^([A-Z][A-Z0-9_]*)[ \t]*\?=", re.MULTILINE)
_KNOB_DOC_RE = re.compile(
    r"^([A-Z][A-Z0-9_]*)[ \t]*\?=[ \t]*[^#\n]*(?:##[ \t]*(.+))?$",
    re.MULTILINE,
)
_ASSIGN_RE = re.compile(r"^([A-Z][A-Z0-9_]*)[ \t]*[:+?]?=[ \t]*((?:[^\n\\]|\\\n)*)", re.MULTILINE)
_DEFINE_RE = re.compile(r"^define[ \t]+([a-zA-Z0-9_-]+)\n(.*?)^endef", re.MULTILINE | re.DOTALL)
_RULE_RE = re.compile(r"^([a-zA-Z0-9_%-]+):([^\n]*)(?:\n\t[^\n]*)*", re.MULTILINE)
_VAR_RE = re.compile(r"\$\(([a-zA-Z0-9_-]+)\)")


def _parse_all() -> tuple[set[str], dict[str, str], dict[str, str], dict[str, tuple[list[str], str]]]:
    knobs: set[str] = set()
    docs: dict[str, str] = {}
    macros: dict[str, str] = {}
    rules: dict[str, tuple[list[str], str]] = {}

    for path in MK_FILES:
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        knobs.update(k for k in _KNOB_RE.findall(text) if k not in _INTERNAL)
        for name, doc in _KNOB_DOC_RE.findall(text):
            if name not in _INTERNAL and doc.strip():
                docs[name] = doc.strip()
        for m in _ASSIGN_RE.finditer(text):
            macros[m.group(1)] = macros.get(m.group(1), "") + " " + m.group(2)
        for m in _DEFINE_RE.finditer(text):
            macros[m.group(1)] = macros.get(m.group(1), "") + " " + m.group(2)
        for m in _RULE_RE.finditer(text):
            tgt = m.group(1)
            deps = [d for d in m.group(2).split() if not d.startswith("#")]
            rules[tgt] = (deps, m.group(0))
    return knobs, docs, macros, rules


def _match_rule(target: str, rules: dict[str, tuple[list[str], str]]) -> str | None:
    if target in rules:
        return target
    for pat in sorted(rules, key=len, reverse=True):
        if pat.endswith("-%") and target.startswith(pat[:-1]):
            return pat
    return None


def knobs_for(target: str) -> list[str]:
    knobs, _, macros, rules = _parse_all()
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


def cmd_knobs(args: argparse.Namespace) -> int:
    for line in knobs_for(args.target):
        print(line)
    return 0


def cmd_describe(args: argparse.Namespace) -> int:
    _, docs, _, _ = _parse_all()
    used: set[str] = set()
    for t in args.targets:
        used.update(k.rstrip("=") for k in knobs_for(t))
    for k in sorted(used):
        desc = docs.get(k, "")
        print(f"  {k + '=':<22} {desc}".rstrip())
    return 0


def cmd_modules(_args: argparse.Namespace) -> int:
    sys.path.insert(0, str(ROOT / "src"))
    import db
    from db.bootstrap import load_db
    from paths import MODULE_ROOT, ProjectPaths

    pp = ProjectPaths.current()
    load_db(pp.db_path)
    for m in db.proj_modules(pp.name):
        if m["del"] or m["excl"]:
            continue
        if m["name"] in (db.AST_SYSTEM_SCOPE, MODULE_ROOT):
            continue
        print(m["name"])
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="ai-checker completion & help helper")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_knobs = sub.add_parser("knobs", help="print KEY= knobs for a target")
    p_knobs.add_argument("target", nargs="?", default="")
    p_knobs.set_defaults(func=cmd_knobs)

    p_desc = sub.add_parser("describe", help="print KEY= with ## descriptions for targets")
    p_desc.add_argument("targets", nargs="*")
    p_desc.set_defaults(func=cmd_describe)

    p_mods = sub.add_parser("modules", help="print active modules of current project")
    p_mods.set_defaults(func=cmd_modules)

    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
