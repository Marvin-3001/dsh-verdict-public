"""Machine-readable failures shared by every ``gate_core`` module.

The codes are the contract between the Python worker, the Node tool layer, and a
reader of an archive: a failure is always one of these, never a bare exception
string. They mirror the shape of ``nist_bridge``'s error codes on purpose, so one
mental model covers both plugins.

A failure is **not** a judgement. ``UNJUDGED`` is produced by :mod:`gate_core.judging`
as a *result*, whereas the codes here are raised before any result exists.
"""

from __future__ import annotations

#: No API key in the configured environment variable. Reported, never repaired.
NO_API_KEY = "NO_API_KEY"
#: ``typesafe_sdk`` is not importable by the interpreter running the worker.
SDK_MISSING = "SDK_MISSING"
#: Transport-level failure: DNS, connection, TLS, proxy.
NETWORK = "NETWORK"
#: The API refused to serve this region or this request for policy reasons (HTTP 451). Not a
#: credential problem and not a network one: retrying, re-keying and re-routing the proxy all
#: change nothing, and only a different backend does.
BLOCKED = "BLOCKED"
#: A proxy on the way to the API demanded its own credentials (HTTP 407). The API key is not
#: involved, which is why this is not ``NO_API_KEY``.
PROXY_AUTH = "PROXY_AUTH"
#: The API answered 429 and the retry budget is exhausted.
RATE_LIMITED = "RATE_LIMITED"
#: The API did not answer within the configured deadline.
TIMEOUT = "TIMEOUT"
#: The API answered with something that is not the documented response shape.
BAD_RESPONSE = "BAD_RESPONSE"
#: The response parsed, but an answer contradicts the question that was asked.
SCHEMA_VIOLATION = "SCHEMA_VIOLATION"
#: The enumeration source was asked to run without a stated mass accuracy.
PRECISION_REQUIRED = "PRECISION_REQUIRED"
#: No candidate survived parsing or enumeration.
NO_CANDIDATES = "NO_CANDIDATES"
#: The enumeration stopped at its visit budget, so nothing was established either way. This is
#: deliberately **not** ``NO_CANDIDATES``: "the search could not finish" and "the window contains
#: no composition" are different facts, and a reader who confuses them has a wrong answer rather
#: than a missing one.
BUDGET_EXCEEDED = "BUDGET_EXCEEDED"
#: The input file yielded no spectrum.
NO_SPECTRUM = "NO_SPECTRUM"
#: The chemistry toolkit (RDKit) is not importable, so no mass, RDBE or isotope pattern can
#: be computed. A deployment problem, not a bad request: it is reported by ``verdict_doctor``
#: before any chemistry call, and every chemistry entry point raises this rather than
#: guessing a number.
TOOLKIT_UNAVAILABLE = "TOOLKIT_UNAVAILABLE"
#: The input is a shape this plugin deliberately does not attempt to read.
UNSUPPORTED_INPUT = "UNSUPPORTED_INPUT"
#: A configuration value is missing or unusable.
BAD_CONFIG = "BAD_CONFIG"
#: The request was cancelled by the caller.
ABORTED = "ABORTED"
#: Anything not covered above. Always accompanied by the exception type name.
INTERNAL = "INTERNAL"


class GateError(Exception):
    """A failure carrying a machine-readable ``code``.

    The worker turns ``code`` and ``message`` into the JSON error frame; a
    traceback never crosses the process boundary.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
