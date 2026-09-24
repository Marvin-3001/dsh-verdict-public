"""The only module in this plugin that touches the network.

Its most important property is what it does **not** do: on any failure it raises, and
the caller turns that into an ``unjudged`` result. It never substitutes a guess, never
retries with a different question and never falls back to another model. A gate that
produces a confident answer when its judgement source was unavailable is worse than one
that produces nothing, because the reader cannot tell the two apart.

Three delivery paths, tried in order:

1. ``typesafe_sdk``, the official client, when it is importable;
2. the documented HTTP endpoint over ``urllib`` from the standard library;
3. nothing — the failure is reported.

Path 2 exists so the plugin still works on an interpreter where the SDK was never
installed, and so the request shape is visible in this repository rather than hidden
behind a dependency.
"""

from __future__ import annotations

import json
import os
import pathlib
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field

from .errors import (
    GateError,
    BAD_RESPONSE,
    NETWORK,
    NO_API_KEY,
    RATE_LIMITED,
    SCHEMA_VIOLATION,
    SDK_MISSING,
    TIMEOUT,
)

#: The documented evaluation endpoint.
DEFAULT_ENDPOINT = "https://api.typesafe.ai/v1/systemone"

#: The base URL the client SDK expects. The SDK appends the path itself, so passing the full
#: endpoint here produces ``/v1/systemone/v1/systemone`` and a 404 — a mistake that is invisible
#: until the SDK is actually installed, because the HTTP path posts to the full endpoint.
DEFAULT_BASE_URL = "https://api.typesafe.ai"

#: The path the SDK appends to its base URL.
ENDPOINT_PATH = "/v1/systemone"

#: Environment variable holding the API key. Overridable per deployment, so the key
#: never has to live in a plugin configuration file.
DEFAULT_API_KEY_ENV = "TYPESAFE_API_KEY"

#: Default model alias. A version id is better once a threshold has been tuned against
#: it, because an alias moves with new releases.
DEFAULT_MODEL = "jev-latest"

#: Attempts for a retryable transport failure (429 or a 5xx).
DEFAULT_ATTEMPTS = 4

#: Base of the exponential backoff between attempts, in seconds.
DEFAULT_BACKOFF_S = 1.0

#: Ceiling on an honoured Retry-After header, in seconds. A server asking for longer
#: than this is better reported than waited on.
MAX_RETRY_AFTER_S = 60.0

#: The three question types, and the answer field each one must carry.
ANSWER_FIELDS = {"noul": "noul", "choice": "choice", "score": "score"}


@dataclass
class JevConfig:
    """Where to send a request and how long to wait.

    ``base_url`` is the SDK's notion — a host the SDK appends the endpoint path to.
    :attr:`endpoint` is the full URL the HTTP path posts to. Keeping both derived from one
    setting is deliberate: two independent settings would eventually disagree, and the symptom
    of the disagreement is a 404 that only appears on whichever transport the deployment happens
    to use.
    """

    api_key: str | None = None
    api_key_env: str = DEFAULT_API_KEY_ENV
    model: str = DEFAULT_MODEL
    base_url: str = DEFAULT_BASE_URL
    timeout_s: float = 60.0
    attempts: int = DEFAULT_ATTEMPTS
    backoff_s: float = DEFAULT_BACKOFF_S
    #: Where the key was found, for diagnostics. Never the key itself.
    key_source: str = "unset"

    @property
    def endpoint(self) -> str:
        """The full evaluation URL, for the transport that needs it spelled out."""

        return f"{self.base_url.rstrip('/')}{ENDPOINT_PATH}"


def normalize_base_url(value: str) -> str:
    """Turn whatever a deployment configured into the base URL the SDK expects.

    Accepts either form, because both are reasonable things to write in a configuration file and
    the difference is not obvious: ``https://api.typesafe.ai`` and
    ``https://api.typesafe.ai/v1/systemone`` mean the same deployment, and only one of them works
    with the SDK unchanged.
    """

    trimmed = value.strip().rstrip("/")
    if trimmed.endswith(ENDPOINT_PATH):
        trimmed = trimmed[: -len(ENDPOINT_PATH)]
    return trimmed.rstrip("/") or DEFAULT_BASE_URL


def read_env_file(path: pathlib.Path) -> dict[str, str]:
    """Read a minimal ``.env`` file: ``KEY=value`` lines, ``#`` comments, optional quotes.

    Deliberately tiny and dependency-free. It understands only what the documented
    example file uses, so an unexpected line is ignored rather than misinterpreted.
    """

    values: dict[str, str] = {}
    if not path.exists():
        return values
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        name, _, raw = stripped.partition("=")
        name = name.strip()
        if name.startswith("export "):
            name = name[len("export ") :].strip()
        value = raw.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if name:
            values[name] = value
    return values


def load_config(
    *,
    api_key_env: str = DEFAULT_API_KEY_ENV,
    model: str | None = None,
    base_url: str | None = None,
    timeout_s: float = 60.0,
    env_file: pathlib.Path | None = None,
) -> JevConfig:
    """Resolve the API key and endpoint.

    The key is looked for in the process environment first, then in a ``.env`` file
    beside this plugin's ``package.json``. Environment first is deliberate: it is the
    path a deployment can set without touching the checkout, and the one that keeps a
    key out of any file that could be committed.

    A missing key is **not** an error here. ``gate_prepare`` and the whole shaping path
    work without a key, and ``gate_check`` exists to report the absence; only an actual
    judgement needs one, and that is where the failure is raised.
    """

    resolved_env = api_key_env or DEFAULT_API_KEY_ENV
    key = os.environ.get(resolved_env, "").strip()
    source = f"environment variable {resolved_env}" if key else "unset"

    file_path = env_file if env_file is not None else default_env_file()
    if not key and file_path is not None:
        from_file = read_env_file(file_path).get(resolved_env, "").strip()
        if from_file:
            key = from_file
            source = f"{file_path}"

    resolved_model = (model or os.environ.get("TYPESAFE_MODEL", "")).strip() or DEFAULT_MODEL
    resolved_base = normalize_base_url(
        (base_url or os.environ.get("TYPESAFE_BASE_URL", "")).strip() or DEFAULT_BASE_URL
    )

    return JevConfig(
        api_key=key or None,
        api_key_env=resolved_env,
        model=resolved_model,
        base_url=resolved_base,
        timeout_s=timeout_s,
        key_source=source,
    )


def default_env_file() -> pathlib.Path:
    """The `.env` at the plugin root — the file the README tells a user to create."""

    return pathlib.Path(__file__).resolve().parent.parent.parent / ".env"


def sdk_available() -> bool:
    """Whether the official client SDK can be imported by this interpreter."""

    try:
        import typesafe_sdk  # noqa: F401, PLC0415
    except ImportError:
        return False
    return True


def _sdk_version() -> str | None:
    try:
        import typesafe_sdk  # noqa: PLC0415

        return getattr(typesafe_sdk, "__version__", None)
    except ImportError:  # pragma: no cover - guarded by sdk_available
        return None


def describe_environment(config: JevConfig) -> dict[str, object]:
    """Report what this deployment can do. Never repairs anything, never echoes the key."""

    return {
        "api_key_present": config.api_key is not None,
        "api_key_source": config.key_source,
        "api_key_env": config.api_key_env,
        "api_key_length": len(config.api_key) if config.api_key else 0,
        "sdk_available": sdk_available(),
        "sdk_version": _sdk_version(),
        "model": config.model,
        "base_url": config.base_url,
        "timeout_s": config.timeout_s,
        "delivery": (
            "typesafe_sdk"
            if sdk_available()
            else "http (urllib): the official SDK is not importable by this interpreter"
        ),
    }


@dataclass
class JevAnswer:
    """One answer, exactly as the API returned it, plus what it was asked."""

    question_id: str
    type: str
    choice: str | None = None
    noul: float | None = None
    score: float | None = None
    confidence: float | None = None
    probabilities: dict[str, float] = field(default_factory=dict)
    raw: dict[str, object] = field(default_factory=dict)

    def as_dict(self) -> dict[str, object]:
        value: dict[str, object] = {"type": self.type}
        if self.choice is not None:
            value["choice"] = self.choice
        if self.noul is not None:
            value["noul"] = self.noul
        if self.score is not None:
            value["score"] = self.score
        if self.confidence is not None:
            value["confidence"] = self.confidence
        if self.probabilities:
            value["probabilities"] = self.probabilities
        return value


@dataclass
class JevResponse:
    """A whole response: the answers, the model that produced them, and the usage."""

    model: str | None
    answers: dict[str, JevAnswer]
    usage: dict[str, object] = field(default_factory=dict)
    delivery: str = ""
    attempts: int = 1
    raw: dict[str, object] = field(default_factory=dict)


def judge(
    state: object,
    questions: dict[str, dict[str, object]],
    config: JevConfig,
    *,
    sleep: object = time.sleep,
    opener: object = None,
) -> JevResponse:
    """Send one evaluation request and return its validated answers.

    ``sleep`` and ``opener`` are injectable so the retry and transport behaviour can be
    tested without a network or a real delay.

    Raises:
        GateError: with ``NO_API_KEY`` when no key is configured, or one of
            ``NETWORK`` / ``RATE_LIMITED`` / ``TIMEOUT`` / ``BAD_RESPONSE`` /
            ``SCHEMA_VIOLATION``. Every one of these becomes ``unjudged`` upstream; none
            of them becomes a verdict.
    """

    if config.api_key is None:
        raise GateError(
            NO_API_KEY,
            f"no TypeSafe API key is configured, so nothing can be judged. Set the "
            f"{config.api_key_env} environment variable, or put it in a .env file next to "
            "the plugin's package.json (see README). `gate_check` reports this state "
            "without changing anything, and `gate_prepare` needs no key at all.",
        )

    payload = {"state": state, "model": config.model, "questions": questions}
    last_error: Exception | None = None

    for attempt in range(1, config.attempts + 1):
        try:
            if sdk_available():
                raw = _call_via_sdk(payload, config)
                delivery = "typesafe_sdk"
            else:
                raw = _call_via_http(payload, config, opener=opener)
                delivery = "http"
        except _Retryable as retryable:
            last_error = retryable.error
            if attempt == config.attempts:
                break
            delay = retryable.retry_after if retryable.retry_after is not None else (
                config.backoff_s * (2 ** (attempt - 1))
            )
            sleep(min(delay, MAX_RETRY_AFTER_S))  # type: ignore[operator]
            continue

        parsed = _parse_response(raw, questions)
        parsed.delivery = delivery
        parsed.attempts = attempt
        return parsed

    assert last_error is not None  # the loop only exits with an error recorded
    raise last_error


class _Retryable(Exception):
    """A transport failure worth another attempt, with an optional server-provided delay."""

    def __init__(self, error: GateError, retry_after: float | None = None) -> None:
        super().__init__(error.message)
        self.error = error
        self.retry_after = retry_after


def _call_via_sdk(payload: dict[str, object], config: JevConfig) -> dict[str, object]:
    """Send the request with the official client, if it is importable.

    The SDK wants its own typed question objects, not the plain dictionaries this plugin builds
    internally, so they are converted here. The conversion is the only place the two shapes meet,
    which keeps the questions the archive records identical to the questions that were sent.
    """

    try:
        from typesafe_sdk import TypeSafeClient  # noqa: PLC0415
    except ImportError as error:  # pragma: no cover - guarded by sdk_available
        raise GateError(SDK_MISSING, str(error)) from error

    typed = _to_sdk_questions(payload.get("questions"))
    try:
        with TypeSafeClient(api_key=config.api_key, base_url=config.base_url) as client:  # type: ignore[call-arg]
            response = client.system_one(
                state=payload["state"],
                model=config.model,
                questions=typed,
            )
    except Exception as error:  # noqa: BLE001 - the SDK's exception types are its own
        raise _classify_transport_error(error) from error

    return _to_mapping(response)


def _to_sdk_questions(questions: object) -> dict[str, object]:
    """Convert the plugin's question dictionaries into the SDK's typed question objects.

    Raises:
        GateError: with ``BAD_CONFIG`` for a question type the SDK does not define, which would
            otherwise surface as a TypeError from inside the SDK.
    """

    if not isinstance(questions, dict):
        raise GateError(BAD_CONFIG, "questions must be a mapping")

    try:
        from typesafe_sdk import Choice, Noul, NoulCriteria, Score  # noqa: PLC0415
    except ImportError as error:  # pragma: no cover - guarded by sdk_available
        raise GateError(SDK_MISSING, str(error)) from error

    converted: dict[str, object] = {}
    for question_id, question in questions.items():
        if not isinstance(question, dict):
            raise GateError(BAD_CONFIG, f"question '{question_id}' is not a mapping")
        question_type = str(question.get("type", ""))
        instructions = question.get("instructions")
        criteria = question.get("criteria")
        if question_type == "noul":
            if isinstance(criteria, dict):
                converted[question_id] = Noul(
                    instructions=instructions,
                    criteria=NoulCriteria(
                        true=criteria.get("true"), false=criteria.get("false")
                    ),
                )
            else:
                converted[question_id] = Noul(instructions=instructions)
        elif question_type == "choice":
            converted[question_id] = Choice(instructions=instructions, criteria=criteria)
        elif question_type == "score":
            converted[question_id] = Score(instructions=instructions, criteria=criteria)
        else:
            raise GateError(
                BAD_CONFIG,
                f"question '{question_id}' has type '{question_type}', which the client SDK "
                "does not define (expected noul, choice or score)",
            )
    return converted


def _to_mapping(response: object) -> dict[str, object]:
    """Normalise an SDK response object into the documented mapping shape."""

    if isinstance(response, dict):
        return response
    for attribute in ("model_dump", "to_dict", "dict"):
        method = getattr(response, attribute, None)
        if callable(method):
            value = method()
            if isinstance(value, dict):
                return value
    model = getattr(response, "model", None)
    answers = getattr(response, "answers", None)
    usage = getattr(response, "usage", None)
    if answers is None:
        raise GateError(
            BAD_RESPONSE,
            f"the client SDK returned a {type(response).__name__} that carries no answers "
            "and cannot be converted to the documented response shape",
        )
    converted: dict[str, object] = {"answers": answers}
    if model is not None:
        converted["model"] = model
    if usage is not None:
        converted["usage"] = _to_mapping(usage) if not isinstance(usage, dict) else usage
    return converted


def _call_via_http(
    payload: dict[str, object], config: JevConfig, *, opener: object = None
) -> dict[str, object]:
    """Send the request to the documented HTTP endpoint using only the standard library."""

    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        config.endpoint,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {config.api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )

    open_url = opener if callable(opener) else urllib.request.urlopen
    try:
        with open_url(request, timeout=config.timeout_s) as handle:  # type: ignore[call-arg]
            raw = handle.read()
    except urllib.error.HTTPError as error:
        raise _http_error(error) from error
    except urllib.error.URLError as error:
        reason = getattr(error, "reason", error)
        if isinstance(reason, TimeoutError) or "timed out" in str(reason).lower():
            raise _Retryable(
                GateError(TIMEOUT, f"the API did not answer within {config.timeout_s} s")
            ) from error
        raise _Retryable(
            GateError(NETWORK, f"the API could not be reached: {reason}")
        ) from error
    except TimeoutError as error:
        raise _Retryable(
            GateError(TIMEOUT, f"the API did not answer within {config.timeout_s} s")
        ) from error

    try:
        decoded = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise GateError(
            BAD_RESPONSE, f"the API answered with something that is not JSON: {error}"
        ) from error
    if not isinstance(decoded, dict):
        raise GateError(
            BAD_RESPONSE,
            f"the API answered with a JSON {type(decoded).__name__}, not an object",
        )
    return decoded


def _http_error(error: urllib.error.HTTPError) -> _Retryable | GateError:
    """Classify an HTTP status into a retryable transport failure or a hard error."""

    status = error.code
    detail = ""
    try:
        detail = error.read().decode("utf-8", errors="replace")[:500]
    except Exception:  # noqa: BLE001 - the body is optional context
        detail = ""
    suffix = f": {detail}" if detail else ""

    if status == 429:
        retry_after = _retry_after_seconds(error.headers)
        return _Retryable(
            GateError(
                RATE_LIMITED,
                f"the API rate-limited the request (HTTP 429){suffix}",
            ),
            retry_after=retry_after,
        )
    if 500 <= status < 600:
        return _Retryable(GateError(NETWORK, f"the API failed with HTTP {status}{suffix}"))
    if status in (401, 403):
        return GateError(
            NO_API_KEY,
            f"the API rejected the credentials (HTTP {status}){suffix}. Check that "
            "TYPESAFE_API_KEY holds a current key.",
        )
    return GateError(BAD_RESPONSE, f"the API answered HTTP {status}{suffix}")


def _retry_after_seconds(headers: object) -> float | None:
    """Read a Retry-After header, in seconds or as an HTTP date."""

    value = None
    if headers is not None:
        getter = getattr(headers, "get", None)
        if callable(getter):
            value = getter("Retry-After") or getter("retry-after")
    if not value:
        return None
    text = str(value).strip()
    try:
        return float(text)
    except ValueError:
        pass
    try:
        from email.utils import parsedate_to_datetime  # noqa: PLC0415

        when = parsedate_to_datetime(text)
        delta = when.timestamp() - time.time()
        return max(delta, 0.0)
    except Exception:  # noqa: BLE001 - an unparseable header is simply ignored
        return None


def _classify_transport_error(error: Exception) -> _Retryable | GateError:
    """Best-effort classification of an exception raised by the client SDK."""

    text = f"{type(error).__name__}: {error}".lower()
    if "timeout" in text or "timed out" in text:
        return _Retryable(GateError(TIMEOUT, f"the API did not answer in time: {error}"))
    if "429" in text or "rate" in text:
        return _Retryable(GateError(RATE_LIMITED, f"the API rate-limited the request: {error}"))
    if any(marker in text for marker in ("401", "403", "unauthor", "forbidden", "api key")):
        return GateError(NO_API_KEY, f"the API rejected the credentials: {error}")
    if "404" in text or "not found" in text:
        return GateError(
            BAD_RESPONSE,
            f"the API answered 404, which normally means the URL is wrong: {error}. The client "
            "SDK appends /v1/systemone to its base_url, so base_url must be the host only.",
        )
    if any(marker in text for marker in ("connection", "network", "resolve", "ssl", "5")):
        return _Retryable(GateError(NETWORK, f"the request failed: {error}"))
    return GateError(BAD_RESPONSE, f"the request failed: {error}")


def _parse_response(
    raw: dict[str, object], questions: dict[str, dict[str, object]]
) -> JevResponse:
    """Validate a response against the questions that were asked.

    Validation is the second half of the failure contract: a response that parses but
    contradicts its question is not a weak answer, it is no answer. An answer whose
    ``choice`` is not one of the criteria the code defined is rejected outright, because
    a verdict outside the closed set cannot be acted on by the code that follows.
    """

    answers_raw = raw.get("answers")
    if not isinstance(answers_raw, dict):
        raise GateError(
            BAD_RESPONSE,
            "the API response carries no 'answers' object; nothing can be judged from it",
        )

    answers: dict[str, JevAnswer] = {}
    for question_id, question in questions.items():
        if question_id not in answers_raw:
            raise GateError(
                SCHEMA_VIOLATION,
                f"the API response has no answer for question '{question_id}', so the "
                "response is incomplete and none of its answers can be trusted",
            )
        entry = answers_raw[question_id]
        if not isinstance(entry, dict):
            raise GateError(
                SCHEMA_VIOLATION,
                f"the answer to '{question_id}' is a {type(entry).__name__}, not an object",
            )
        answers[question_id] = _parse_answer(question_id, question, entry)

    extra = sorted(set(answers_raw) - set(questions))
    response = JevResponse(
        model=raw.get("model") if isinstance(raw.get("model"), str) else None,
        answers=answers,
        usage=raw.get("usage") if isinstance(raw.get("usage"), dict) else {},
        raw=raw,
    )
    if extra:
        # Not a failure: the API echoing more than was asked is harmless, but it is
        # recorded so a reader can see the response was not exactly the request.
        response.raw = dict(raw)
        response.raw["unexpected_answer_ids"] = extra
    return response


def _parse_answer(
    question_id: str, question: dict[str, object], entry: dict[str, object]
) -> JevAnswer:
    """Validate and convert one answer against its question."""

    question_type = str(question.get("type", ""))
    answer_type = entry.get("type")
    if answer_type is not None and answer_type != question_type:
        raise GateError(
            SCHEMA_VIOLATION,
            f"the answer to '{question_id}' declares type '{answer_type}' but the question "
            f"asked for '{question_type}'",
        )

    answer = JevAnswer(question_id=question_id, type=question_type, raw=dict(entry))

    confidence = entry.get("confidence")
    if isinstance(confidence, (int, float)) and not isinstance(confidence, bool):
        answer.confidence = float(confidence)

    probabilities = entry.get("probabilities")
    if isinstance(probabilities, dict):
        converted: dict[str, float] = {}
        for key, value in probabilities.items():
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                converted[str(key)] = float(value)
        answer.probabilities = converted

    if question_type == "noul":
        value = entry.get("noul")
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            raise GateError(
                SCHEMA_VIOLATION,
                f"the Noul answer to '{question_id}' has no numeric 'noul' field "
                f"(found {value!r})",
            )
        if not 0.0 <= float(value) <= 1.0:
            raise GateError(
                SCHEMA_VIOLATION,
                f"the Noul answer to '{question_id}' is {value}, outside the documented 0 to 1",
            )
        answer.noul = float(value)
        return answer

    if question_type == "choice":
        value = entry.get("choice")
        if not isinstance(value, str) or value == "":
            raise GateError(
                SCHEMA_VIOLATION,
                f"the Choice answer to '{question_id}' has no 'choice' string (found {value!r})",
            )
        criteria = question.get("criteria")
        if isinstance(criteria, dict) and criteria and value not in criteria:
            raise GateError(
                SCHEMA_VIOLATION,
                f"the answer to '{question_id}' is '{value}', which is not one of the "
                f"options the question defined ({', '.join(sorted(criteria))}). An answer "
                "outside the closed set cannot be acted on, so it is treated as no answer.",
            )
        answer.choice = value
        return answer

    if question_type == "score":
        value = entry.get("score")
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            raise GateError(
                SCHEMA_VIOLATION,
                f"the Score answer to '{question_id}' has no numeric 'score' field (found {value!r})",
            )
        answer.score = float(value)
        return answer

    raise GateError(
        SCHEMA_VIOLATION,
        f"question '{question_id}' has type '{question_type}', which is not one of "
        f"{', '.join(sorted(ANSWER_FIELDS))}",
    )
