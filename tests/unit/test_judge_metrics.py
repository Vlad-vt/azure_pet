from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "judge_script", Path(__file__).resolve().parents[2] / "scripts" / "judge.py"
)
assert _spec and _spec.loader
judge_script = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(judge_script)


def test_binary_metrics() -> None:
    pairs = [(True, True), (True, False), (False, False), (False, True), (False, False)]
    m = judge_script.binary_metrics(pairs)
    assert m["accuracy"] == pytest.approx(3 / 5)
    assert m["precision"] == pytest.approx(1 / 2)
    assert m["recall"] == pytest.approx(1 / 2)
    assert m["false_positive_rate"] == pytest.approx(1 / 3)
    assert judge_script.binary_metrics([])["accuracy"] == 0.0
