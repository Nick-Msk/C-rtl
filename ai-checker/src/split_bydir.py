"""One module per top-level directory: the monorepo-of-siblings case
(ngutils: bool/checker/common/error/fs2/log). Root-level files stay in
'.'. Useless for a single-tree project — it simply proposes nothing.
"""
from __future__ import annotations

import db
from paths import ProjectPaths


def propose(files: list[dict]) -> tuple[dict[str, str], dict[str, str]]:
    modules: dict[str, str] = {}
    assign: dict[str, str] = {}
    for f in files:
        parts = f["name"].split("/")
        mod = parts[0] if len(parts) > 1 else ProjectPaths.MODULE_ROOT
        if mod != ProjectPaths.MODULE_ROOT:
            modules[mod] = mod          # name == relativepath here
        assign[f["name"]] = mod
    return modules, assign
