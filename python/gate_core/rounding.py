"""Rounding as JSON can carry it.

JSON has a single zero. ``-0.0`` serialises as ``0`` and reads back as a number that is not
identical to the one that was sent (``Object.is(-0, 0)`` is false), so a payload containing
one is not lossless and the tool layer rejects the whole call rather than send a value it
cannot reproduce. A mass error of -0.001 ppm rounds to ``-0.0``, so a near-exact match is
enough to produce one — which is the *good* case, not an exotic one.
"""

from __future__ import annotations


def rounded(value: float, places: int) -> float:
    """Round to ``places`` decimals, collapsing a negative zero to ``0.0``."""

    result = round(value, places)
    return 0.0 if result == 0 else result
