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
import math
import os
import pathlib
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field

from . import httpstatus, transport
from .errors import (
    GateError,
    BAD_CONFIG,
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

#: Canonical environment-variable prefix. It names the **wire protocol** every supported
#: backend speaks (``POST /v1/systemone``), not the vendor, because a deployment may point this
#: plugin at the hosted API or at a self-hosted service implementing the same contract.
ENV_PREFIX = "SYSTEMONE_"

#: The prefix this plugin used while it supported a single hosted backend. Still read, so an
#: existing ``.env`` keeps working; no longer written into the documentation or the template.
LEGACY_ENV_PREFIX = "TYPESAFE_"

#: Environment variable holding the API key. Overridable per deployment, so the key
#: never has to live in a plugin configuration file.
DEFAULT_API_KEY_ENV = f"{ENV_PREFIX}API_KEY"

#: Optional request field some self-hosted backends accept, giving the model a wider input window
#: than its checkpoint's own default. It is **not** part of the documented System One protocol, so
#: it is sent only when the deployment names it — a hosted backend must never receive a field the
#: protocol does not define.
#:
#: Why it exists: laya's shipped ``rl-agent`` checkpoint declares ``max_len: 512``, which leaves
#: room for roughly 400 state tokens. This plugin's state is 900–1400 tokens for a normal
#: candidate set, so two thirds of the explanation — the candidate's formula, error, isotope
#: pattern — never reaches the model. Measured on one 11-candidate run: 941 of 1340 state tokens
#: dropped at the default, 429 at ``max_len=1024``, none at ``max_len=2048``.
MAX_LEN_SETTING = f"{ENV_PREFIX}MAX_LEN"

#: Every setting that may come from the environment or the ``.env`` file, as the variable names
#: to try **in order**: canonical name first, legacy alias second. A setting with one name has a
#: one-element tuple. Adding a backend adds a value here, never a new code path — every setting
#: below resolves through the same function.
ENV_SETTINGS: dict[str, tuple[str, ...]] = {
    "api_key": (f"{ENV_PREFIX}API_KEY", f"{LEGACY_ENV_PREFIX}API_KEY"),
    "base_url": (f"{ENV_PREFIX}BASE_URL", f"{LEGACY_ENV_PREFIX}BASE_URL"),
    "model": (f"{ENV_PREFIX}MODEL", f"{LEGACY_ENV_PREFIX}MODEL"),
    "timeout_ms": (f"{ENV_PREFIX}TIMEOUT_MS",),
    "delivery": (f"{ENV_PREFIX}DELIVERY",),
    "max_len": (MAX_LEN_SETTING,),
    "max_peaks": (f"{ENV_PREFIX}MAX_PEAKS",),
    "max_candidates_total": (f"{ENV_PREFIX}MAX_CANDIDATES_TOTAL",),
    "max_candidates_per_request": (f"{ENV_PREFIX}MAX_CANDIDATES_PER_REQUEST",),
}

#: Default model alias. A version id is better once a threshold has been tuned against
#: it, because an alias moves with new releases.
DEFAULT_MODEL = "jev-latest"

#: Default per-request deadline, in seconds, when nothing else names one.
DEFAULT_TIMEOUT_S = 60.0

#: Attempts for a retryable transport failure (429 or a 5xx).
DEFAULT_ATTEMPTS = 4

#: Base of the exponential backoff between attempts, in seconds.
DEFAULT_BACKOFF_S = 1.0

#: Ceiling on an honoured Retry-After header, in seconds. A server asking for longer
#: than this is better reported than waited on.
MAX_RETRY_AFTER_S = 60.0

#: How a request may be delivered. ``auto`` prefers the official SDK and falls back to the
#: standard-library HTTP path; ``sdk`` and ``http`` refuse a deployment where that path is not
#: available instead of silently using the other one. The switch exists because a self-hosted
#: backend may answer through one path but not the other: the SDK's response models drop any
#: field they do not know (the ``extra="ignore"`` config of its ``Usage`` model), so a backend
#: that reports its own truncation additionally loses that report on the SDK path.
DELIVERIES = ("auto", "sdk", "http")
DEFAULT_DELIVERY = "auto"

#: ``usage`` keys a backend may add to declare that *its own* input was truncated. They are
#: carried through verbatim: the plugin cannot see inside the backend, so what it says about
#: what it did not receive is the only evidence there is.
PROVIDER_TRUNCATION_KEYS = ("truncated", "state_tokens", "state_tokens_dropped", "truncated_questions")

#: A client or server error status as it appears in an exception's text. The classifier used to
#: look for the single character ``"5"``, which matched the status of a 451 and a 400 whose
#: message happened to mention "question 5"; this requires a whole three-digit status.
STATUS_IN_TEXT = re.compile(r"\b[45]\d\d\b")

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
    timeout_s: float = DEFAULT_TIMEOUT_S
    attempts: int = DEFAULT_ATTEMPTS
    backoff_s: float = DEFAULT_BACKOFF_S
    #: ``auto`` / ``sdk`` / ``http``. Recorded so a run says which path it took *before* it
    #: answers; the per-response ``delivery`` says which one actually answered.
    delivery: str = DEFAULT_DELIVERY
    #: Optional ``max_len`` for the request body (a backend extension, see
    #: :data:`MAX_LEN_SETTING`). ``None`` means "send no such field", which is the only safe
    #: default for the documented protocol.
    max_len: int | None = None
    #: Where each value was found, for diagnostics. Never a key. "default" means nothing named
    #: it. These exist so a reader can tell *which layer won* after a backend switch, instead of
    #: inferring it from a 401.
    key_source: str = "unset"
    model_source: str = "default"
    base_url_source: str = "default"
    timeout_source: str = "default"
    delivery_source: str = "default"
    max_len_source: str = "default"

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


def load_env_file(env_file: pathlib.Path | None = None) -> tuple[dict[str, str], pathlib.Path]:
    """Read the deployment's ``.env``, and report which file that was.

    Returning the path as well is deliberate: every diagnostic that says "this value came from
    the ``.env`` file" has to be able to name *which* file, or a reader cannot tell a stale copy
    from the one they just edited.
    """

    path = env_file if env_file is not None else default_env_file()
    return read_env_file(path), path


def env_names(setting: str, *, primary: str | None = None) -> tuple[str, ...]:
    """The variable names to search for one setting, in order.

    ``primary`` is a name the deployment chose itself (``apiKeyEnv``). When it is one of the
    setting's own names it is searched first and its counterpart second, so the deployment's
    choice still decides which of the two wins. A name that is not one of them is used **alone**:
    a custom variable name means that variable, not "that variable or the standard one".
    """

    names = ENV_SETTINGS[setting]
    if primary is None or not primary.strip():
        return names
    chosen = primary.strip()
    if chosen not in names:
        return (chosen,)
    return (chosen, *(name for name in names if name != chosen))


def resolve_setting(
    setting: str,
    *,
    values: dict[str, str] | None = None,
    path: pathlib.Path | None = None,
    primary: str | None = None,
) -> tuple[str | None, str | None]:
    """Resolve one textual setting: process environment first, then the ``.env`` file.

    Returns ``(value, source)``, where the source names the variable **and** the layer it came
    from — never the value, because a value may be a key. ``(None, None)`` means nothing named it.
    """

    names = env_names(setting, primary=primary)
    for name in names:
        value = os.environ.get(name, "").strip()
        if value:
            return value, f"environment variable {name}"
    for name in names:
        value = str((values or {}).get(name, "")).strip()
        if value:
            label = str(path) if path is not None else "the .env file"
            return value, f"{label} ({name})"
    return None, None


def resolve_int(
    setting: str,
    *,
    param: object = None,
    default: int,
    values: dict[str, str] | None = None,
    path: pathlib.Path | None = None,
) -> tuple[int, str | None]:
    """Resolve a positive integer: explicit parameter, then env, then ``.env``, then default.

    A value that is present but not a positive integer is **refused**, not ignored. Silently
    falling back to the default would shape a request with a number the deployment did not
    choose, which is the class of quiet substitution this module exists to prevent.
    """

    if param is not None:
        integral = isinstance(param, (int, float)) and not isinstance(param, bool) and param == int(param)
        if not integral or param <= 0:
            raise GateError(BAD_CONFIG, f"{setting} must be a positive integer, got {param!r}")
        return int(param), "parameter"
    text, source = resolve_setting(setting, values=values, path=path)
    if text is None:
        return default, None
    try:
        number = int(text)
    except ValueError as error:
        raise GateError(BAD_CONFIG, f"{source} holds '{text}', which is not a whole number") from error
    if number <= 0:
        raise GateError(BAD_CONFIG, f"{source} is {number}, which is not a positive integer")
    return number, source


def _positive_seconds(value: object, source: str, *, milliseconds: bool = False) -> float:
    """Convert a deadline to seconds, refusing anything that is not a positive finite number."""

    try:
        number = float(str(value).strip())
    except (TypeError, ValueError) as error:
        raise GateError(BAD_CONFIG, f"{source} holds {value!r}, which is not a number") from error
    if not math.isfinite(number) or number <= 0:
        unit = "milliseconds" if milliseconds else "seconds"
        raise GateError(BAD_CONFIG, f"{source} is {value!r}, which is not a positive number of {unit}")
    return number / 1000.0 if milliseconds else number


def measure_delivery(value: object, source: str) -> str:
    """Validate a delivery setting, refusing anything outside the closed set.

    A typo here would otherwise be honoured as "not sdk", which means the HTTP path: the
    deployment would think it forced one transport and get the other, with no diagnostic.
    """

    text = str(value).strip().lower()
    if text not in DELIVERIES:
        raise GateError(
            BAD_CONFIG,
            f"{source} holds {value!r}; delivery must be one of "
            f"{', '.join(DELIVERIES)}",
        )
    return text


def _positive_int(value: object, source: str) -> int:
    """A positive whole number, refusing anything else rather than substituting a default."""

    try:
        number = int(str(value).strip())
    except (TypeError, ValueError) as error:
        raise GateError(BAD_CONFIG, f"{source} holds {value!r}, which is not a whole number") from error
    if number <= 0:
        raise GateError(BAD_CONFIG, f"{source} is {value!r}, which is not a positive integer")
    return number


def load_config(
    *,
    api_key_env: str = DEFAULT_API_KEY_ENV,
    model: str | None = None,
    base_url: str | None = None,
    timeout_s: float | None = None,
    delivery: str | None = None,
    max_len: int | None = None,
    env_file: pathlib.Path | None = None,
) -> JevConfig:
    """Resolve where to send a request, with which credentials, and how long to wait.

    One chain for every setting: **explicit parameter > process environment > ``.env`` > compiled
    default**. The Node layer applies the same chain when it decides whether to forward a value at
    all, so a key named in the ``.env`` file is not forwarded — that is what lets the file outrank
    the deployment profile without the profile having to be edited.

    A missing key is **not** an error here. ``verdict_preview`` and the whole shaping path work
    without a key, and ``verdict_doctor`` exists to report the absence; only an actual judgement needs
    one, and that is where the failure is raised.
    """

    values, path = load_env_file(env_file)
    resolved_env = (api_key_env or "").strip() or DEFAULT_API_KEY_ENV

    key, key_source = resolve_setting("api_key", values=values, path=path, primary=resolved_env)
    file_model, model_source = resolve_setting("model", values=values, path=path)
    file_base, base_source = resolve_setting("base_url", values=values, path=path)
    file_timeout, timeout_source = resolve_setting("timeout_ms", values=values, path=path)
    file_delivery, delivery_source = resolve_setting("delivery", values=values, path=path)
    file_max_len, max_len_source = resolve_setting("max_len", values=values, path=path)

    given_model = (model or "").strip()
    given_base = (base_url or "").strip()
    given_delivery = (delivery or "").strip()
    resolved_model = given_model or file_model or DEFAULT_MODEL
    resolved_base = normalize_base_url(given_base or file_base or DEFAULT_BASE_URL)

    if given_delivery:
        resolved_delivery = measure_delivery(given_delivery, "the delivery parameter")
        delivery_source = "parameter"
    elif file_delivery is not None:
        resolved_delivery = measure_delivery(file_delivery, delivery_source or "the .env file")
    else:
        resolved_delivery, delivery_source = DEFAULT_DELIVERY, "default"

    if max_len is not None:
        resolved_max_len = _positive_int(max_len, "the max_len parameter")
        max_len_source = "parameter"
    elif file_max_len is not None:
        resolved_max_len = _positive_int(file_max_len, max_len_source or "the .env file")
    else:
        resolved_max_len = None

    if timeout_s is not None:
        resolved_timeout: float = _positive_seconds(timeout_s, "the timeout_s parameter")
        timeout_source = "parameter"
    elif file_timeout is not None:
        resolved_timeout = _positive_seconds(file_timeout, timeout_source or "the .env file", milliseconds=True)
    else:
        resolved_timeout, timeout_source = DEFAULT_TIMEOUT_S, "default"

    return JevConfig(
        api_key=key or None,
        api_key_env=resolved_env,
        model=resolved_model,
        base_url=resolved_base,
        timeout_s=resolved_timeout,
        attempts=DEFAULT_ATTEMPTS,
        delivery=resolved_delivery,
        max_len=resolved_max_len,
        key_source=key_source or "unset",
        model_source="parameter" if given_model else (model_source or "default"),
        base_url_source="parameter" if given_base else (base_source or "default"),
        timeout_source=timeout_source or "default",
        delivery_source=delivery_source or "default",
        max_len_source=(max_len_source or "default") if resolved_max_len is not None else "unset",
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


def wants_sdk(config: JevConfig) -> bool:
    """Whether this request goes through the client SDK.

    ``sdk`` refuses rather than falling back: a deployment that asked for one path and silently
    got the other would be diagnosing the wrong layer — the SDK's response models drop fields the
    plugin relies on (see :data:`DELIVERIES`), so which one answered changes what the archive can
    record about the backend's own report.
    """

    if config.delivery == "sdk":
        if not sdk_available():
            raise GateError(
                BAD_CONFIG,
                "delivery is 'sdk' but the client SDK is not importable by this interpreter. "
                "Install it there, or set delivery to 'http' (or 'auto') to use the "
                "standard-library transport instead.",
            )
        return True
    if config.delivery == "http":
        return False
    return sdk_available()


def transport_label(config: JevConfig) -> str:
    """The snapshot's name for the transport this configuration will try."""

    return "typesafe_sdk" if wants_sdk(config) else "urllib"


def describe_environment(config: JevConfig) -> dict[str, object]:
    """Report what this deployment can do. Never repairs anything, never echoes the key."""

    available = sdk_available()
    if config.delivery == "http":
        chosen = "http (forced by the delivery setting)"
    elif config.delivery == "sdk":
        chosen = (
            "typesafe_sdk"
            if available
            else "typesafe_sdk (requested, but the SDK is not importable — a call will refuse)"
        )
    else:
        chosen = (
            "typesafe_sdk"
            if available
            else "http (urllib): the official SDK is not importable by this interpreter"
        )

    return {
        "api_key_present": config.api_key is not None,
        "api_key_source": config.key_source,
        "api_key_env": config.api_key_env,
        "api_key_length": len(config.api_key) if config.api_key else 0,
        "sdk_available": available,
        "sdk_version": _sdk_version(),
        "model": config.model,
        "model_source": config.model_source,
        "base_url": config.base_url,
        "base_url_source": config.base_url_source,
        "timeout_s": config.timeout_s,
        "timeout_source": config.timeout_source,
        "delivery": chosen,
        "delivery_setting": config.delivery,
        "delivery_source": config.delivery_source,
        "max_len": config.max_len,
        "max_len_source": config.max_len_source,
        "code": source_freshness(),
    }


#: Newest modification time among the package's own modules, taken when this module was imported.
#: A resident worker keeps the modules it imported: editing a file does **not** reload it, and the
#: symptom is indistinguishable from "the change had no effect" — a whole test round was spent on
#: exactly that. Comparing the stamp against the files on disk is what makes it detectable.
_PACKAGE_ROOT = pathlib.Path(__file__).resolve().parent.parent


def _package_stamp() -> int | None:
    try:
        return max(
            path.stat().st_mtime_ns
            for path in _PACKAGE_ROOT.rglob("*.py")
            if "__pycache__" not in path.parts
        )
    except (OSError, ValueError):
        return None


_IMPORTED_STAMP = _package_stamp()


def source_freshness() -> dict[str, object]:
    """Whether the modules this process imported still match the files on disk."""

    current = _package_stamp()
    changed = (
        _IMPORTED_STAMP is not None and current is not None and current != _IMPORTED_STAMP
    )
    return {
        "package_dir": str(_PACKAGE_ROOT),
        "changed_since_import": changed,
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
    #: What the backend declared about *its own* input, verbatim (`truncated`,
    #: `state_tokens_dropped`, `truncated_questions`, ...). Empty when it declared nothing —
    #: which is not the same statement as "it read everything", so a reader must not read the
    #: two as one. The SDK's response models drop these keys, which is why the SDK path reads
    #: them off the raw HTTP body instead.
    provider_truncation: dict[str, object] = field(default_factory=dict)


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
            ``SCHEMA_VIOLATION``, plus ``BLOCKED`` for a region or policy refusal and
            ``PROXY_AUTH`` when a proxy on the way asked for its own credentials. Every
            one of these becomes ``unjudged`` upstream; none of them becomes a verdict.
    """

    if config.api_key is None:
        raise GateError(
            NO_API_KEY,
            f"no judgement-backend API key is configured, so nothing can be judged. Set the "
            f"{config.api_key_env} environment variable, or put it in a .env file next to "
            "the plugin's package.json (see README). `verdict_doctor` reports this state "
            "without changing anything, and `verdict_preview` needs no key at all.",
        )

    payload = {"state": state, "model": config.model, "questions": questions}
    if config.max_len is not None:
        # Opt-in: a field the documented protocol does not define. It is what lets a self-hosted
        # backend's model see the whole state instead of the first ~400 tokens of it.
        payload["max_len"] = config.max_len
    last_error: Exception | None = None
    via_sdk = wants_sdk(config)

    for attempt in range(1, config.attempts + 1):
        try:
            if via_sdk:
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
    # The SDK names its own arguments, so a protocol extension cannot be passed positionally: it
    # goes through `extra_body`, which the client merges into the request body after
    # state/model/questions. Without this the setting would silently apply to the HTTP path only —
    # and the first run with it looked exactly like the setting having no effect.
    extra_body: dict[str, object] = {}
    if config.max_len is not None:
        extra_body["max_len"] = config.max_len
    try:
        # The timeout is forwarded explicitly. Left to itself the SDK uses its own default (10
        # s), which is shorter than a self-hosted backend needs for a many-question request —
        # and that turned a configured 300 s deadline into a burst of TIMEOUTs that made a
        # whole run void.
        with TypeSafeClient(
            api_key=config.api_key, base_url=config.base_url, timeout=config.timeout_s
        ) as client:  # type: ignore[call-arg]
            response = client.system_one(
                state=payload["state"],
                model=config.model,
                questions=typed,
                **({"extra_body": extra_body} if extra_body else {}),
            )
    except Exception as error:  # noqa: BLE001 - the SDK's exception types are its own
        raise _classify_transport_error(error) from error

    mapping = _to_mapping(response)
    provider_usage = _provider_usage(response)
    if provider_usage:
        # The SDK's models keep `input_tokens`/`output_tokens` and drop everything else, so a
        # backend that reports its own truncation inside `usage` would lose that report here.
        mapping["usage"] = provider_usage
    return mapping


def _provider_usage(response: object) -> dict[str, object]:
    """The backend's own ``usage`` object from the raw HTTP body, when the SDK kept one.

    Read from the body rather than from the typed object on purpose: this is the one place the
    plugin deliberately steps around the SDK, and only to find fields it does not model.
    """

    body: object
    raw = getattr(response, "raw_http_response", None)
    if raw is None:
        return {}
    try:
        content = getattr(raw, "content", None)
        body = json.loads(content) if content is not None else None
    except Exception:  # noqa: BLE001 - an unreadable body is simply no extra report
        return {}
    if isinstance(body, dict) and isinstance(body.get("usage"), dict):
        return dict(body["usage"])
    return {}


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

    open_url = opener if callable(opener) else transport.fresh_open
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

    try:
        body = error.read().decode("utf-8", errors="replace")
    except Exception:  # noqa: BLE001 - the body is optional context
        body = ""

    return _as_error(
        httpstatus.classify(error.code, body, retry_after=_retry_after_seconds(error.headers))
    )


def _as_error(reading: httpstatus.StatusReading) -> _Retryable | GateError:
    """Turn one status reading into the exception the retry loop understands.

    The retry loop already knows how to treat a ``_Retryable``; nothing else decides whether a
    status is worth another attempt.
    """

    if reading.retryable:
        return _Retryable(GateError(reading.code, reading.message), retry_after=reading.retry_after)
    return GateError(reading.code, reading.message)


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
    """Best-effort classification of an exception raised by the client SDK.

    The SDK's API errors carry the status, so it is read from the exception rather than guessed
    from its text. The text is only a fallback, and that fallback looks for a whole three-digit
    status: matching a single digit classified a 451 — and a 400 whose message mentioned
    "question 5" — as a retryable server failure, which is how a region block came to be reported
    as a network problem after four attempts and seven seconds of backoff.
    """

    status = _status_of(error)
    if status is not None:
        return _as_error(
            httpstatus.classify(
                status, _message_of(error), retry_after=_retry_after_from_sdk(error)
            )
        )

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
    if any(marker in text for marker in ("connection", "network", "resolve", "ssl")):
        return _Retryable(GateError(NETWORK, f"the request failed: {error}"))

    found = STATUS_IN_TEXT.search(text)
    if found is not None:
        return _as_error(httpstatus.classify(int(found.group(0)), str(error)))
    return GateError(BAD_RESPONSE, f"the request failed: {error}")


def _status_of(error: Exception) -> int | None:
    """The HTTP status the SDK attached to this exception, if it attached one."""

    for attribute in ("status", "status_code"):
        value = getattr(error, attribute, None)
        if isinstance(value, bool):
            continue
        if isinstance(value, int) and 100 <= value <= 599:
            return value
    return None


def _message_of(error: Exception) -> str:
    """The server's own words, without the status the SDK repeats in front of them."""

    text = str(error)
    status = _status_of(error)
    if status is not None and text.startswith(f"{status} "):
        return text[len(str(status)) + 1 :]
    return text


def _retry_after_from_sdk(error: Exception) -> float | None:
    """The wait a rate-limited SDK error reported, in seconds, when it reported one."""

    milliseconds = getattr(error, "retry_after_ms", None)
    if isinstance(milliseconds, bool) or not isinstance(milliseconds, (int, float)):
        return None
    return max(float(milliseconds), 0.0) / 1000.0


def _provider_truncation(usage: object) -> dict[str, object]:
    """The subset of a backend's ``usage`` that reports truncation of its own input."""

    if not isinstance(usage, dict):
        return {}
    return {key: usage[key] for key in PROVIDER_TRUNCATION_KEYS if key in usage}


def declares_truncation(response: JevResponse) -> bool:
    """Whether the backend said, in its own words, that it did not read everything it was sent."""

    flag = response.provider_truncation.get("truncated")
    return flag is True


def describe_truncation(response: JevResponse) -> str:
    """One sentence naming what the backend said it dropped, for the warning that carries it."""

    report = response.provider_truncation
    parts: list[str] = []
    dropped = report.get("state_tokens_dropped")
    held = report.get("state_tokens")
    if isinstance(dropped, (int, float)) and not isinstance(dropped, bool):
        if isinstance(held, (int, float)) and not isinstance(held, bool):
            parts.append(f"state_tokens {int(held)} with {int(dropped)} dropped")
        else:
            parts.append(f"{int(dropped)} state tokens dropped")
    questions = report.get("truncated_questions")
    if isinstance(questions, (list, tuple)):
        parts.append(f"{len(questions)} question(s) listed as truncated")
    return "; ".join(parts)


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
    usage = raw.get("usage") if isinstance(raw.get("usage"), dict) else {}
    response = JevResponse(
        model=raw.get("model") if isinstance(raw.get("model"), str) else None,
        answers=answers,
        usage=usage,
        raw=raw,
        provider_truncation=_provider_truncation(usage),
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
