"""pytest front-end: every scenario becomes one test case.
Direct run is also supported: uv run python tests/runner.py [s01 ...]"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import runner  # noqa: E402


def pytest_generate_tests(metafunc):
    if "scenario" in metafunc.fixturenames:
        metafunc.parametrize("scenario", runner.scenario_names(),
                             ids=lambda n: n)


def test_scenario(scenario):
    runner.run_one(scenario)
    