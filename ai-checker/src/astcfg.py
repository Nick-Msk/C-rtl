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
    "build_cmd": "user-typed build command (is_parsed=0)",
    "dry_build_cmd": "dry-run version executed to capture flags (is_parsed=1)",
    "cc": "compiler binary (is_parsed=1)",
    "std": "-std= value (is_parsed=1)",
    "include_dirs": "-I dirs, space-separated (is_parsed=1)",
    "defines": "-D macros, space-separated (is_parsed=1)",
}
_USER_TYPED = {"build_cmd"}

def store(projname: str, module: str, ex: dict) -> None:
    """Persist captured flags via db layer.
    build_cmd is user-typed (is_parsed=0), everything else is auto-parsed (is_parsed=1)."""

    values = {}
    for name, val in ex.items():
        parsed = 0 if name in _USER_TYPED else 1
        values[name] = (val, parsed)
    db.ast_store_params(projname, module, values, descrs=DESCR)
    print(f"[ast] {projname}.{module}: cc={ex.get('cc')} "
          f"std={ex.get('std')} inc={ex.get('include_dirs')!r} "
          f"def={ex.get('defines')!r}", file=sys.stderr)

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
    dry_argv = list(argv)
    if dry_argv and dry_argv[0].endswith("make"):
        dry_argv = [dry_argv[0], "-nB"] + dry_argv[1:]
    dry_cmd = " ".join(dry_argv)     # print recipes, don't run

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
        
    return {
        "cc": cc,
        "build_cmd": cmd,
        "dry_build_cmd": dry_cmd,
        "std": std,
        "include_dirs": " ".join(inc),
        "defines": " ".join(defs),
        "extra_flags": " ".join(extra),
        "fallback": "1",
    }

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
