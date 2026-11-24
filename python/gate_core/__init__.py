"""dsh-verdict's deterministic core.

Every module here is pure standard library except :mod:`gate_core.spectrum`'s
optional mzML backend. Nothing in this package touches the network: the network
lives in :mod:`gate_core.jev` alone.

That split is the point. The numbers a judgement is made from — exact masses,
mass errors, ring-and-double-bond equivalents, theoretical isotope intensities —
are computed here, before any model sees them, so that:

* they can be unit-tested without a key or a connection, and
* every number quoted in a report is reproducible by a reader.
"""

from __future__ import annotations

__all__ = ["__version__"]

__version__ = "0.2.0"
