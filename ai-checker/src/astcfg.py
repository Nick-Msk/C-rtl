"""Capture per-project AST/compile params from a REAL build command.
The build system is the source of truth for -std/-I/-D: run the user's
command in dry-run (make -nB) and read compiler lines, instead of asking
the user to re-type flags. Stored per scan-root in ast_projparams.
"""
from __future__ import annotations

import argparse
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

import db
from db.bootstrap import load_db
from db.seeds.ast_params import AST_DESCR, seed_module_params
from paths import MODULE_ROOT, ProjectPaths

_CC_BASE = re.compile(r"(?:^|/)[\w.+-]*(?:gcc|g\+\+|clang\+\+|clang|cc|c\+\+)$")
_TWO = {"-isystem", "-iquote", "-idirafter", "-include"}
_KEEP = {"-nostdinc", "-nostdinc++", "-undef", "-trigraphs",
         "-fms-extensions", "-fblocks", "-fshort-enums", "-fshort-wchar"}
# GNU make 3.81 (системный на macOS) печатает `dir', 4.x — 'dir'.
# Обе формы обязательны, иначе на macOS парсер ослепнет.
_ENTER_RE = re.compile(r"^make(?:\[\d+\])?: Entering directory [`'](.+)'$")
_LEAVE_RE = re.compile(r"^make(?:\[\d+\])?: Leaving directory [`'](.+)'$")

def capture_build_flags(cmd: str, cwd: Path) -> dict:
    """Run the user's command in dry-run and read what the compiler was
    actually told. Everything here is DERIVED (is_parsed=1) except
    build_cmd, which the user typed (is_parsed=0)."""
    argv = shlex.split(cmd)
    dry_argv = list(argv)
    if dry_argv and Path(dry_argv[0]).name.startswith("make"):
        dry_argv = [dry_argv[0], "-nBw"] + dry_argv[1:]
    dry_cmd = shlex.join(dry_argv)

    exts = {e.strip().lower() for e in
            str(db.get_param("check", "extensions", None) or "").split(",")
            if e.strip()}
    if not exts:
        sys.exit("ERROR: params check.extensions is empty or absent")

    r = subprocess.run(dry_argv, cwd=cwd, capture_output=True,
                       text=True, check=False,
                       env={**os.environ, "LC_ALL": "C"})

    cc = std = None
    inc: list[str] = []
    defn: dict[str, str] = {}
    extra: list[str] = []
    srcs: list[str] = []
    root = cwd.resolve()
    dirs: list[Path] = [root]

    def rel_to_root(arg: str) -> str:
        p = (dirs[-1] / arg).resolve()
        try:
            return str(p.relative_to(root))
        except ValueError:
            return str(p)

    def add(seq: list[str], val: str) -> None:
        if val and val not in seq:
            seq.append(val)

    for ln in r.stdout.splitlines():
        s = ln.strip()
        m = _ENTER_RE.match(s)
        if m:
            dirs.append(Path(m.group(1)).resolve())
            continue
        if _LEAVE_RE.match(s) and len(dirs) > 1:
            dirs.pop()
            continue
        try:
            toks = shlex.split(ln, comments=True)
        except ValueError:
            continue
        if not toks or not _CC_BASE.search(toks[0]):
            continue
        cc = cc or toks[0]
        i = 1
        while i < len(toks):
            t = toks[i]
            nxt = toks[i + 1] if i + 1 < len(toks) else ""
            if t.startswith("-std="):
                std = std or t[5:]
            elif t == "-I":
                add(inc, rel_to_root(nxt)); i += 2; continue
            elif t.startswith("-I"):
                add(inc, rel_to_root(t[2:]))
            elif t == "-D":
                defn.setdefault(nxt.split("=", 1)[0], nxt)
                i += 2; continue
            elif t.startswith("-D"):
                v = t[2:]
                defn.setdefault(v.split("=", 1)[0], v)
            elif t in _TWO:
                if t == "-include":
                    add(extra, t); add(extra, rel_to_root(nxt))
                else:
                    add(inc, rel_to_root(nxt))
                i += 2; continue
            elif t in _KEEP:
                add(extra, t)
            elif t == "-c":
                add(srcs, rel_to_root(nxt)); i += 2; continue
            elif (not t.startswith("-")
                  and Path(t).suffix.lower() in exts
                  and toks[i - 1] != "-o"):
                add(srcs, rel_to_root(t))
            i += 1

    if cc is None:
        sys.exit(f"ERROR: no compiler invocation in `{dry_cmd}` output; "
                 f"pick a target that actually compiles")

    return {
        "cc": cc,
        "build_cmd": cmd,
        "dry_build_cmd": dry_cmd,
        "std": std or "",
        "include_dirs": " ".join(inc),
        "defines": " ".join(defn.values()),
        "extra_flags": " ".join(extra),
        "sources": " ".join(sorted(set(srcs))),
    }


def store_build_flags(projname: str, module: str, flags: dict) -> None:
    """Persist captured build flags via db layer."""
    values = {}
    for name, val in flags.items():
        parsed = 0 if name == "build_cmd" else 1
        values[name] = (val, parsed)
    db.ast_store_params(projname, module, values, descrs=AST_DESCR)
    print(f"[ast] {projname}.{module}: cc={flags.get('cc')}  "
          f"std={flags.get('std')} inc={flags.get('include_dirs')!r}  "
          f"def={flags.get('defines')!r}", file=sys.stderr)


def capture_system_includes(cc: str = "cc") -> list[str]:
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
    if not dirs:
        print(f"[ast] {projname}: no system include dirs detected",
              file=sys.stderr)
        return
    db.ast_store_params(
        projname, db.AST_SYSTEM_SCOPE,
        {"include_dirs": (" ".join(dirs), 1)},
        descrs={"include_dirs": "system include dirs from cc -x c -E -v"})
    print(f"[ast] {projname}.'*': sys inc={len(dirs)} dir(s)", file=sys.stderr)


def init_module(projname: str, module: str, cmd: str, root: Path) -> None:
    """Capture build flags and system includes for a module."""

    if not root.is_dir():
        sys.exit(f"ERROR: root directory does not exist: {root}")

    seed_module_params(projname, module)
    flags = capture_build_flags(cmd, root)
    store_build_flags(projname, module, flags)

    srcs = flags.get("sources", "").split()
    hdrs = db.module_files(module, "include")

    from common import brief_list
    print(f"[ast] {projname}.{module}: {len(hdrs)} header(s) reviewed "
          f"as module API: {brief_list(hdrs)}", file=sys.stderr)
    print(f"[ast] {projname}.{module}: {len(srcs)} built source(s): "
          f"{brief_list(srcs)}", file=sys.stderr)
    
    sysdirs = capture_system_includes(flags.get("cc") or "cc")
    if not sysdirs:
        sys.exit(f"ERROR: cc={flags.get('cc')!r} gave no system include dirs")
    store_system_includes(projname, sysdirs)


def show_params(projname: str, module: str) -> None:
    for k, v in db.ast_module_params(projname, module).items():
        print(f"{projname}.{module}.{k} = {v}")


def _run(args) -> int:
    """--global: work with template (show only).
    Otherwise: current project required."""
    if args.global_db:
        if args.cmd == "init":
            sys.exit("ERROR: --global not supported for init "
                     "(needs a repo to run build commands)")
        load_db(ProjectPaths.global_initdb_path)
        pn = args.projname
        if not pn:
            sys.exit("ERROR: --global requires --projname")
    else:
        pp = ProjectPaths.current_or_none()
        if pp is None:
            sys.exit("ERROR: no current project; "
                     "make ai-global-attach PROJPATH=<dir> PROJNAME=<name> "
                     "or use --global for template")
        load_db(pp.db_path)
        pn = args.projname or pp.name

    module = args.module or MODULE_ROOT
    alive = [m["name"] for m in db.proj_modules() if not m["excl"]]
    if not args.module:
        if len(alive) == 1:
            module = alive[0]
        else:
            sys.exit(f"ERROR: MODULE=<name> is required for multi-module project {pn}; "
                    f"available: {', '.join(sorted(alive))}")
    else:
        module = args.module

    if args.cmd == "show":
        show_params(pn, module)
        return 0

    # init
    if not args.build_cmd.strip():  # было args.cmd.strip()
        sys.exit("ERROR: --build-cmd is required for init "
                 "(e.g. AST_CMD=\"make lib-checker\")")
    
    pp = ProjectPaths.current()
    if pp.targetrepo_path is None:
        sys.exit("ERROR: init requires an attached project with a repo")
    
    root = pp.repo_path
    if not root.is_dir():
        sys.exit(f"ERROR: repo path does not exist: {root}")

    init_module(pn, module, args.build_cmd, root)
    return 0



def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["init", "show"])
    ap.add_argument("--build-cmd", default="",
                    help="build command, e.g. 'make lib-checker'")
    ap.add_argument("--projname", default="")
    ap.add_argument("--module", default=".",
                    help="module name (default: '.')")
    ap.add_argument("--global", dest="global_db", action="store_true",
                    help="operate on template runsdata/check.db "
                         "(show only, not init)")
    
    return _run(ap.parse_args())

if __name__ == "__main__":
    raise SystemExit(main())
