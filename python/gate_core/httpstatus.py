"""One reading of an HTTP status, shared by every path that talks to the API.

The plugin used to translate the same status twice: the urllib path read it in
:func:`gate_core.jev._http_error`, and the SDK path read it out of the exception's *text*. A 451
therefore came out as ``BAD_RESPONSE`` on one path and as a retryable ``NETWORK`` on the other,
and the reachability probe turned every non-200 into "this is an authentication question". A
status is one fact about one response, so it gets one reading here.

Retryability belongs to the reading rather than to each caller. 429 and 5xx are worth another
attempt; 451 and 407 never are. A permanent refusal that is retried spends the retry budget and
several seconds of backoff, and then reports a transport failure, which sends the reader to look
at the network for a problem the network does not have.
"""

from __future__ import annotations

from typing import NamedTuple

from .errors import (
    BAD_RESPONSE,
    BLOCKED,
    NETWORK,
    NO_API_KEY,
    PROXY_AUTH,
    RATE_LIMITED,
)

#: How much of a response body is quoted into a message. A body can be a whole HTML error page,
#: and a failure message is read in a terminal and stored in an archive.
MAX_BODY_CHARS = 500

#: Statuses that mean "the key is the problem". Grouped here so the two call sites that used to
#: list them separately cannot drift.
_KEY_STATUSES = (401, 403)


class StatusReading(NamedTuple):
    """What one HTTP status means for this plugin.

    ``retryable`` says whether another attempt could produce a different answer, and
    ``retry_after`` carries the server's requested wait in seconds when it gave one.
    """

    code: str
    message: str
    retryable: bool
    retry_after: float | None = None


def one_line(body: object) -> str:
    """The body as a single trimmed line, so a message that quotes it stays one message."""

    return " ".join(str(body or "").split())[:MAX_BODY_CHARS]


def classify(status: int, body: object = "", retry_after: float | None = None) -> StatusReading:
    """Read ``status`` once, for every caller.

    Args:
        status: the HTTP status code.
        body: the response body, quoted into the message when the server said something. An
            unauthenticated ``HEAD`` probe has none, so no message depends on it.
        retry_after: the server's requested wait in seconds, already parsed by the caller that
            had the headers in hand.
    """

    detail = one_line(body)
    suffix = f": {detail}" if detail else ""

    if status == 451:
        return StatusReading(
            BLOCKED,
            f"the API refused to serve this request for region or policy reasons (HTTP 451)"
            f"{suffix}. No setting in this plugin changes that: not the key, not the timeout, "
            "not the proxy. The backend refuses this location, so point base_url at a backend "
            "that serves it.",
            False,
        )
    if status == 407:
        return StatusReading(
            PROXY_AUTH,
            f"a proxy demanded its own credentials (HTTP 407){suffix}. The API key is not "
            "involved here; the proxy configuration is.",
            False,
        )
    if status in _KEY_STATUSES:
        return StatusReading(
            NO_API_KEY,
            f"the API rejected the credentials (HTTP {status}){suffix}. This one is about the "
            "key: check the API key variable that verdict_doctor reports.",
            False,
        )
    if status == 429:
        return StatusReading(
            RATE_LIMITED,
            f"the API rate-limited the request (HTTP 429){suffix}",
            True,
            retry_after,
        )
    if 500 <= status < 600:
        return StatusReading(
            NETWORK,
            f"the API failed with HTTP {status}{suffix}. The server side is the problem, so "
            "another attempt is reasonable.",
            True,
        )
    if status == 404:
        return StatusReading(
            BAD_RESPONSE,
            f"the API answered 404, which normally means the URL is wrong{suffix}. The client "
            "SDK appends /v1/systemone to its base_url, so base_url must be the host only.",
            False,
        )
    return StatusReading(BAD_RESPONSE, f"the API answered HTTP {status}{suffix}", False)
