"""probability_lib — the one engine-wide reading of a probability written as a number or percent.

An explicit percent sign fixes the unit, even at or below one percent: ``"0.5%"`` is 0.005. A bare
number above 1 is read as a percent (``"80"`` is 0.8); a bare number at or below 1 is already a
probability. The older ``float(v.rstrip("%"))`` heuristic dropped the sign before deciding and read
``"0.5%"`` as 0.5, a hundred times too confident (okengine#1107, okengine#1119 F9). Stdlib only, so
any extension can import it from the staged engine scripts directory.
"""
from __future__ import annotations


def numeric_probability(value: object) -> float:
    """The probability ``value`` denotes, unclamped. Raises ValueError when it is not numeric."""
    text = str(value).strip()
    number = float(text.removesuffix("%"))
    return number / 100.0 if text.endswith("%") or number > 1.0 else number


def unit_probability(value: object) -> float | None:
    """``numeric_probability`` clamped to [0, 1]; None when ``value`` is absent or not numeric."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return max(0.0, min(1.0, numeric_probability(value)))
    except ValueError:
        return None
