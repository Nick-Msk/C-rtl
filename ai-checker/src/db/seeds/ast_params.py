"""AST parameter definitions and seeding logic.
AST_PARAMS lives here (not in astcfg.py): data definitions belong
to the seed layer, CLI just calls them."""
from __future__ import annotations

import sys

import db

# name -> (default, is_parsed, descr)
# is_parsed=0 — user choice: seeded only if row is MISSING.
# is_parsed=1 — derived from build_cmd: never seeded, parser owns them.
AST_PARAMS: dict[str, tuple[str, int, str]] = {
    "cc":            ("",         1,  "compiler binary seen in the build command"),
    "build_cmd":     ("",         0,  "command the flags were captured from"),
    "dry_build_cmd": ("",         1,  "dry-run command actually executed"),
    "std":           ("",         1,  "-std= value (C/C++ standard)"),
    "include_dirs":  ("",         1,  "-I/-isystem dirs, REPO-relative, build order"),
    "defines":       ("",         1,  "-D macros, space-separated"),
    "extra_flags":   ("",         1,  "parse-relevant flags (-include/-nostdinc/…)"),
    "sources":       ("",         1,  "source files this build compiles (-c args), REPO-relative"),
    "strategy":      ("standard", 0,  "declaration-slice strategy (standard)"),
}

AST_DESCR = {k: v[2] for k, v in AST_PARAMS.items()}


def seed_module_params(projname: str, module: str) -> int:
    """Insert MISSING is_parsed=0 rows from AST_PARAMS.
    Existing rows (even empty) are the project's choice and never touched.
    is_parsed=1 rows are derived from build_cmd by the parser."""
    have = db.ast_params(projname, module)
    added: list[str] = []
    for name, (default, parsed, descr) in AST_PARAMS.items():
        if parsed or name in have:
            continue
        db.ast_store_params(projname, module, {name: (default, 0)},
                            descrs={name: descr})
        added.append(name)
    if added:
        print(f"[ast] {projname}.{module}: seeded {', '.join(added)}",
              file=sys.stderr)
    return len(added)
