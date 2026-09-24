"""Line-delimited JSON worker for the gate tools.

Protocol, identical to the sibling ``dsh-nist`` and ``dsh-ms`` bridges so one mental
model covers all three:

    request   {"id": <number>, "op": "<name>", "args": {...}}
    response  {"id": <number>, "ok": true,  "value": {...}}
    or        {"id": <number>, "ok": false, "error": {"code": ..., "message": ...}}

A malformed or failing line affects only that line: the worker never exits because of one
bad request, and a traceback never crosses the process boundary. Unlike the NIST bridge
this worker holds **no** global lock — the judgement API is stateless HTTP with no shared
working directory, so there is nothing to serialize beyond the request/response pairing
the Node bridge already enforces.
"""

from __future__ import annotations

import json
import sys
from typing import Any

from .ops import OPERATIONS


def _json_default(value: Any) -> Any:
    """Fallback encoder for values json does not handle natively."""

    item = getattr(value, "item", None)
    if callable(item):
        return item()
    if hasattr(value, "tolist"):
        return value.tolist()
    return str(value)


def _emit(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, default=_json_default) + "\n")
    sys.stdout.flush()


def _dispatch(request: Any) -> dict[str, Any]:
    if not isinstance(request, dict):
        return {
            "id": None,
            "ok": False,
            "error": {"code": "BAD_FRAME", "message": "a request must be a JSON object"},
        }

    request_id = request.get("id")
    operation = request.get("op")
    args = request.get("args")
    if not isinstance(args, dict):
        args = {}

    handler = OPERATIONS.get(operation) if isinstance(operation, str) else None
    if handler is None:
        return {
            "id": request_id,
            "ok": False,
            "error": {
                "code": "UNKNOWN_OP",
                "message": f"unknown operation {operation!r}; available: {sorted(OPERATIONS)}",
            },
        }

    try:
        return {"id": request_id, "ok": True, "value": handler(args)}
    except Exception as error:  # noqa: BLE001 - one bad request must not kill the worker
        code = getattr(error, "code", None) or "INTERNAL"
        message = getattr(error, "message", None) or f"{type(error).__name__}: {error}"
        return {"id": request_id, "ok": False, "error": {"code": code, "message": message}}


def main() -> int:
    """Serve until stdin closes."""

    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    for line in sys.stdin:
        stripped = line.strip()
        if not stripped:
            continue
        try:
            request = json.loads(stripped)
        except json.JSONDecodeError as error:
            _emit({"id": None, "ok": False, "error": {"code": "BAD_JSON", "message": str(error)}})
            continue
        _emit(_dispatch(request))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
