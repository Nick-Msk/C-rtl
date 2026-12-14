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


def capture_build_flags(cmd: str, cwd: Path) -> dict:
    """Run `make -nB <target>` and extract compiler flags.
    Returns {name: value} for ast_projparams.
    `build_cmd` is the user's original command (is_parsed=0).
    `dry_build_cmd` is the dry-run version we actually executed (is_parsed=1)."""
    argv = shlex.split(cmd)
    
    # Add -nB to make commands for dry-run
    dry_argv = list(argv)
    if dry_argv and dry_argv[0].endswith("make"):
        dry_argv = [dry_argv[0], "-nB"] + dry_argv[1:]
    dry_cmd = " ".join(dry_argv)
    
    result = subprocess.run(dry_argv, cwd=cwd, capture_output=True,
                            text=True, check=False)
    out = result.stdout.splitlines()
    
    # Parse compiler invocations from dry-run output
    cc = std = None
    inc, defs, extra = [], [], []
    for ln in out:
        try:
            toks = shlex.split(ln, comments=True)
        except ValueError:
            continue
        if not toks or not _CC_BASE.search(toks[0]):
            continue
        cc = toks[0]
        for t in toks:
            if t.startswith("-std="):
                std = t[5:]
            elif t.startswith("-I"):
                inc.append(t[2:] if len(t) > 2 else "")
            elif t.startswith("-D"):
                defs.append(t[2:] if len(t) > 2 else "")
    
    if cc is None:
        sys.exit(f"ERROR: no compiler invocation in `{cmd}` output; "
                 f"pick a target that actually compiles (make -nB)")
    
    return {
        "cc": cc,
        "build_cmd": cmd,
        "dry_build_cmd": dry_cmd,
        "std": std or "c11",
        "include_dirs": " ".join(inc),
        "defines": " ".join(defs),
        "extra_flags": " ".join(extra),
        "fallback": "1",
    }


def store_build_flags(projname: str, module: str, flags: dict) -> None:
    """Persist captured build flags via db layer.
    build_cmd is user-typed (is_parsed=0), everything else is auto-parsed (is_parsed=1)."""
    values = {}
    for name, val in flags.items():
        parsed = 0 if name == "build_cmd" else 1
        values[name] = (val, parsed)
    db.ast_store_params(projname, module, values, descrs=DESCR)
    print(f"[ast] {projname}.{module}: cc={flags.get('cc')} "
          f"std={flags.get('std')} inc={flags.get('include_dirs')!r} "
          f"def={flags.get('defines')!r}", file=sys.stderr)


def capture_system_includes(cc: str = "cc") -> list[str]:
    """System include dirs from `cc -x c -E -v /dev/null`.
    Parses the '#include <...> search starts here:' block from STDERR.
    Framework dirs are skipped (they need -iframework, not -isystem)."""
    try:
        r = subprocess.run([cc, "-x", "c", "-E", "-v", "/dev/null"],
                           capture_output=True, text=True, timeout=15,
                           check=False)
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return []
    
    dirs: list[str] = []
    in_block = False
    for line in r.stderr.splitlines():
        stripped = line.strip()
        if stripped.startswith("#include <...> search starts here"):
            in_block = True
            continue
        if not in_block:
            continue
        if stripped.startswith("End of search list"):
            break
        if not stripped or stripped.endswith("(framework directory)"):
            continue
        dirs.append(stripped)
    return dirs


def store_system_includes(projname: str, dirs: list[str]) -> None:
    """System include dirs are shared across modules -> module='.'.
    Reuse the compiler binary captured from the build command."""
    if not dirs:
        print(f"[ast] {projname}: no system include dirs detected "
              f"(cc -x c -E -v returned nothing)", file=sys.stderr)
        return
    db.ast_store_params(
        projname, ".",
        {"include_dirs": (" ".join(dirs), 1)},
        descrs={"include_dirs": "system include dirs from cc -x c -E -v"})
    print(f"[ast] {projname}.'.': sys inc={len(dirs)} dir(s)", file=sys.stderr)


def init_module(projname: str, module: str, cmd: str) -> None:
    """Capture build flags and system includes for a module.
    Build flags go to the specific module, system includes to module='.'."""
    flags = capture_build_flags(cmd, ROOT)
    store_build_flags(projname, module, flags)
    
    # System includes are shared across modules
    cc_bin = flags.get("cc") or "cc"
    sys_dirs = capture_system_includes(cc_bin)
    store_system_includes(projname, sys_dirs)


def show_params(projname: str, module: str) -> None:
    """Print all AST params for a module."""
    for k, v in db.ast_module_params(projname, module).items():
        print(f"{projname}.{module}.{k} = {v}")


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
        show_params(pn, a.module)
    else:
        init_module(pn, a.module, a.cmd)
    
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
