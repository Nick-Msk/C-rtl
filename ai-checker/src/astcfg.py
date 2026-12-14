"""Capture per-project AST/compile params from a REAL build command.
The build system is the source of truth for -std/-I/-D: run the user's
command in dry-run (make -nB) and read compiler lines, instead of asking
the user to re-type flags. Stored per scan-root in ast_projparams.
"""
from __future__ import annotations

import argparse
import re
import shlex
import subprocess
import sys
from pathlib import Path

import db
from common import ROOT

_CC_BASE = re.compile(r"(?:^|/)[\w.+-]*(?:gcc|g\+\+|clang\+\+|clang|cc|c\+\+)$")
_TWO = {"-isystem", "-iquote", "-idirafter", "-include"}
_KEEP = {"-nostdinc", "-nostdinc++", "-undef", "-trigraphs",
         "-fms-extensions", "-fblocks", "-fshort-enums", "-fshort-wchar"}
DESCR = {
    "cc": "compiler binary seen in the build command",
    "build_cmd": "command the flags were captured from",
    "std": "-std= value (C/C++ standard)",
    "include_dirs": "-I/-isystem dirs, space-separated, build order",
    "defines": "-D macros, space-separated",
    "extra_flags": "parse-relevant flags (-include/-nostdinc/…)",
    "fallback": "1 = chunk fallback on unparsable files",
}

def _scan(toks):
    cc = std = None; inc=[]; defs=[]; extra=[]; i=0
    while i < len(toks):
        t = toks[i]
        if cc is None:
            if not t.startswith("-") and _CC_BASE.search(t): cc = t
            i += 1; continue
        if t.startswith("-std="): std = t[5:]
        elif t == "-I": inc.append(toks[i+1]); i += 2; continue
        elif t.startswith("-I"): inc.append(t[2:])
        elif t in _TWO:
            v = toks[i+1] if i+1 < len(toks) else ""
            extra.extend([t, v]) if t == "-include" else inc.append(v)
            i += 2; continue
        elif t.startswith("-D"): defs.append(t[2:])
        elif t in _KEEP: extra.append(t)
        i += 1
    return cc, std, inc, defs, extra

def capture(cmd: str, cwd: Path) -> dict:
    argv = shlex.split(cmd)
    if argv and argv[0].endswith("make"):
        argv = [argv[0], "-nB"] + argv[1:]     # print recipes, don't run
    out = subprocess.run(argv, 
                         cwd=cwd, 
                         check=False, 
                         capture_output=True,
                         text=True).stdout.splitlines()
    cc = std = None; inc=[]; defs=[]; extra=[]
    for ln in out:
        try: toks = shlex.split(ln, comments=True)
        except ValueError: continue
        c, s, ii, dd, ee = _scan(toks)
        if c is None: continue
        cc = cc or c; std = s or std
        for d in ii:
            if d not in inc: inc.append(d)
        for d in dd:
            if d not in defs: defs.append(d)
        for f in ee:
            if f not in extra: extra.append(f)
    if cc is None:
        sys.exit(f"ERROR: no compiler invocation in `{cmd}` output; "
                 f"pick a target that actually compiles (make -nB)")
    return {"cc": cc, "build_cmd": cmd, "std": std or "c11",
            "include_dirs": " ".join(inc), "defines": " ".join(defs),
            "extra_flags": " ".join(extra), "fallback": "1"}

def store(projname: str, module: str, ex: dict) -> None:
    """Persist captured flags via the db layer; no direct SQL here."""
    db.ast_store_params(projname, module, ex, descrs=DESCR, is_parsed=0)
    print(f"[ast] {projname}.{module}: cc={ex.get('cc')} "
          f"std={ex.get('std')} inc={ex.get('include_dirs')!r} "
          f"def={ex.get('defines')!r}", file=sys.stderr)

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["init", "show"])
    ap.add_argument("--cmd", default="make test")
    ap.add_argument("--projname", default="")
    ap.add_argument("--module", default=".",
                    help="module name (default: '.')")
    a = ap.parse_args()
    pn = a.projname or db.projpath_name_for(ROOT)
    if a.cmd == "show":
        for k, v in db.ast_module_params(pn, a.module).items():
            print(f"{pn}.{a.module}.{k} = {v}")
        return 0
    store(pn, a.module, capture(a.cmd, ROOT))
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
