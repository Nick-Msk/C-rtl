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
from common import ROOT
from db.bootstrap import load_db
from paths import ProjectPaths

_CC_BASE = re.compile(r"(?:^|/)[\w.+-]*(?:gcc|g\+\+|clang\+\+|clang|cc|c\+\+)$")
_TWO = {"-isystem", "-iquote", "-idirafter", "-include"}
_KEEP = {"-nostdinc", "-nostdinc++", "-undef", "-trigraphs",
         "-fms-extensions", "-fblocks", "-fshort-enums", "-fshort-wchar"}
# GNU make 3.81 (системный на macOS) печатает `dir', 4.x — 'dir'.
# Обе формы обязательны, иначе на macOS парсер ослепнет.
_ENTER_RE = re.compile(r"^make(?:\[\d+\])?: Entering directory [`'](.+)'$")
_LEAVE_RE = re.compile(r"^make(?:\[\d+\])?: Leaving directory [`'](.+)'$")

# name -> (default, is_parsed, descr)
# is_parsed=0 — выбор человека/ввод команды: посев только если строки НЕТ.
# is_parsed=1 — производное build_cmd: посев не трогает вообще, ими рулит парсер.
PARAMS: dict[str, tuple[str, int, str]] = {
    "cc":            ("",         1, "compiler binary seen in the build command"),
    "build_cmd":     ("",         0, "command the flags were captured from"),
    "dry_build_cmd": ("",         1, "dry-run command actually executed"),
    "std":           ("",         1, "-std= value (C/C++ standard)"),
    "include_dirs":  ("",         1, "-I/-isystem dirs, REPO-relative, build order"),
    "defines":       ("",         1, "-D macros, space-separated"),
    "extra_flags":   ("",         1, "parse-relevant flags (-include/-nostdinc/…)"),
    "sources":       ("",         1, "source files this build compiles (-c args), REPO-relative"),
    "strategy":      ("standard", 0, "declaration-slice strategy (standard)"),
}

DESCR = {k: v[2] for k, v in PARAMS.items()}   # для store_build_flags


def seed_module_params(projname: str, module: str) -> int:
    """Insert MISSING is_parsed=0 rows from PARAMS. An existing row is the
    project's own choice and is never touched — including an empty value.
    is_parsed=1 rows are not seeded at all: they are derived from
    build_cmd by the parser and refreshed by store_build_flags."""
    have = db.ast_params(projname, module)      # presence, not truthiness
    added: list[str] = []
    for name, (default, parsed, descr) in PARAMS.items():
        if parsed or name in have:
            continue
        db.ast_store_params(projname, module, {name: (default, 0)},
                            descrs={name: descr})
        added.append(name)
    if added:
        print(f"[ast] {projname}.{module}: seeded {', '.join(added)}",
              file=sys.stderr)
    return len(added)


def capture_build_flags(cmd: str, cwd: Path) -> dict:
    """Run the user's command in dry-run and read what the compiler was
    actually told. Everything here is DERIVED (is_parsed=1) except
    build_cmd, which the user typed (is_parsed=0). No invented defaults:
    extensions come from params check.extensions, std stays empty when
    the build never passed -std."""
    argv = shlex.split(cmd)
    dry_argv = list(argv)
    if dry_argv and Path(dry_argv[0]).name.startswith("make"):
        # -w: печатать Entering/Leaving. -C включает его сам, но рецепт
        # с `cd dir && make` — нет, а именно он и ломает якорь.
        dry_argv = [dry_argv[0], "-nBw"] + dry_argv[1:]
    dry_cmd = shlex.join(dry_argv)

    exts = {e.strip().lower() for e in
            str(db.get_param("check", "extensions", None) or "").split(",")
            if e.strip()}
    if not exts:
        sys.exit("ERROR: params check.extensions is empty or absent")

    # LC_ALL=C обязателен: маркеры локализованы, на русской локали
    # парсер молча вернёт неверный якорь — хуже, чем явная ошибка.
    r = subprocess.run(dry_argv, cwd=cwd, capture_output=True,
                       text=True, check=False,
                       env={**os.environ, "LC_ALL": "C"})

    cc = std = None
    inc: list[str] = []
    defn: dict[str, str] = {}      # имя макроса -> ПЕРВОЕ значение
    extra: list[str] = []
    srcs: list[str] = []

    root = cwd.resolve()
    dirs: list[Path] = [root]        # стек каталогов make; корень — дно

    def rel_to_root(arg: str) -> str:
        """Аргумент компилятора -> путь от КОРНЯ РЕПО. outside-root
        остаётся абсолютным: сборка, тянущая ../ neighbour, не должна
        молча превращаться в несуществующий относительный путь."""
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
                    add(inc, rel_to_root(nxt))          # -isystem/-iquote/-idirafter
                i += 2; continue
            elif t in _KEEP:
                add(extra, t)
            elif t == "-c":
                add(srcs, rel_to_root(nxt)); i += 2; continue
            elif (not t.startswith("-")
                  and Path(t).suffix.lower() in exts
                  and toks[i - 1] != "-o"):
                add(srcs, rel_to_root(t))               # cc foo.c -o foo (без -c)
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
        projname, db.AST_SYSTEM_SCOPE,
        {"include_dirs": (" ".join(dirs), 1)},
        descrs={"include_dirs": "system include dirs from cc -x c -E -v"})
    print(f"[ast] {projname}.'.': sys inc={len(dirs)} dir(s)", file=sys.stderr)


def init_module(projname: str, 
                module: str, 
                cmd: str) -> None:
    """Capture build flags and system includes for a module.
    Build flags go to the specific module, system includes to module='.'."""

    seed_module_params(projname, module)        # до захвата: стратегия уже на месте
    flags = capture_build_flags(cmd, ROOT)
    store_build_flags(projname, module, flags)  # пишет только is_parsed=1 + build_cmd

    srcs = flags.get("sources", "").split()
    hdrs = db.module_files(module, "include")

    from common import brief_list
    print(f"[ast] {projname}.{module}: {len(hdrs)} header(s) reviewed "
          f"as module API: {brief_list(hdrs)}", file=sys.stderr)
    print(f"[ast] {projname}.{module}: {len(srcs)} built source(s): "
          f"{brief_list(srcs)}", file=sys.stderr)
    sysdirs = capture_system_includes(flags.get("cc") or "cc")
    if not sysdirs:
        sys.exit(f"ERROR: cc={flags.get('cc')!r} gave no system include dirs — "
                 f"AST engine cannot parse without them; "
                 f"check that the captured compiler is real")
    store_system_includes(projname, sysdirs)


def show_params(projname: str, module: str) -> None:
    """Print all AST params for a module."""
    for k, v in db.ast_module_params(projname, module).items():
        print(f"{projname}.{module}.{k} = {v}")


def _run(args) -> int:
    # БД процесса: текущий проект, без него — шаблон
    pp = ProjectPaths.current_or_none()
    load_db(pp.db_path if pp else ProjectPaths.global_initdb_path)
    
    pn = args.projname or db.projpath_name_for(ROOT)
    if args.cmd == "show":
        show_params(pn, args.module)
        return 0
    if not args.cmd.strip():
        sys.exit("ERROR: --cmd is required for init "
                    "(e.g. AST_CMD=\"make lib-checker\")")
    init_module(pn, args.module, args.cmd)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["init", "show"])
    ap.add_argument("--cmd", default="",
                    help="build command, e.g. 'make lib-checker'")
    ap.add_argument("--projname", default="")
    ap.add_argument("--module", default=".",
                    help="module name (default: '.')")
    
    return _run(ap.parse_args())


if __name__ == "__main__":
    raise SystemExit(main())
