"""probability_lib: the one engine-wide reading of a probability written as a number or percent
(okengine#1107, okengine#1119 F9)."""
import importlib.util
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
MOD = REPO / "scripts" / "cron" / "probability_lib.py"


def _load():
    spec = importlib.util.spec_from_file_location("probability_lib", MOD)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


@pytest.mark.parametrize("raw,expected", [
    ("0.5%", .005), ("1%", .01), ("100%", 1.0), ("150%", 1.5), ("-1%", -.01),
    ("0.5", .5), ("1", 1.0), ("1.5", .015), ("50", .5), (" 7% ", .07), (0.25, .25), (80, .8),
])
def test_explicit_percent_fixes_the_unit(raw, expected):
    assert _load().numeric_probability(raw) == pytest.approx(expected)


@pytest.mark.parametrize("raw", ["", "%", "high", None, "5 %%"])
def test_non_numeric_raises_value_error(raw):
    with pytest.raises(ValueError):
        _load().numeric_probability(raw)


@pytest.mark.parametrize("raw,expected", [
    ("0.5%", .005), ("150%", 1.0), ("-3", 0.0), ("bad", None), (None, None), (True, None),
])
def test_unit_probability_clamps_or_returns_none(raw, expected):
    assert _load().unit_probability(raw) == expected


def test_pred_lib_reexports_the_shared_helper(monkeypatch):
    ext = REPO / "extensions" / "okengine.predictions"
    monkeypatch.syspath_prepend(str(ext))
    spec = importlib.util.spec_from_file_location("pred_lib_shared", ext / "pred_lib.py")
    pred_lib = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pred_lib)
    assert pred_lib.numeric_probability("0.5%") == .005
    assert pred_lib.numeric_probability is sys.modules["probability_lib"].numeric_probability
