"""Make ``gate_core`` and ``gate_bridge`` importable exactly as the worker sees them.

The worker runs with ``python/`` as its working directory and imports top-level
packages (``gate_core``, ``gate_bridge``), not a parent package. The tests mirror
that by putting the same directory on ``sys.path``, so an import that works in a
test works in production and vice versa.
"""

from __future__ import annotations

import pathlib
import sys

_PYTHON_DIR = pathlib.Path(__file__).resolve().parent.parent.parent / "python"
if str(_PYTHON_DIR) not in sys.path:
    sys.path.insert(0, str(_PYTHON_DIR))
