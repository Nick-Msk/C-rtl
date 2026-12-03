"""Test workspace descriptor: testprj1/2/3 inside AI_CHECKER_PROJECTS_ROOT.

The runner copies pristine project trees into the per-scenario sandbox
and points AI_CHECKER_PROJECTS_ROOT there, so this file is stateless:
paths come from the environment, never from __file__.
"""
from __future__ import annotations

import os
from pathlib import Path


def root() -> Path:
    env = os.environ.get("AI_CHECKER_PROJECTS_ROOT", "").strip()
    if not env:
        raise RuntimeError("AI_CHECKER_PROJECTS_ROOT is not set "
                           "(tests/runner.py sets it per scenario)")
    return Path(env).resolve()


def project_paths() -> list[Path]:
    r = root()
    return sorted(p for p in r.iterdir()
                  if p.is_dir() and (p / "src").is_dir()
                  and not p.name.startswith("."))


ROOT = root() if os.environ.get("AI_CHECKER_PROJECTS_ROOT") else None

