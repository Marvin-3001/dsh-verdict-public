"""Tests for the network layer's failure classification and response validation.

No test here contacts the API. What is tested is exactly what the plugin promises when
the API is unreachable, slow, rate-limiting or answering something unexpected: a typed
failure that becomes ``unjudged`` upstream, and never a verdict.

That promise holds only if each case runs on the transport it is about. ``judge`` prefers
the SDK whenever it is importable, so the classes that drive the HTTP path through an
injected ``opener`` pin ``sdk_available`` to False in ``setUp``; the SDK path itself is
covered by :class:`SdkPath`, which stubs the call instead of reaching the network.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import pathlib
import tempfile
import unittest
import urllib.error
from unittest import mock

from gate_core import jev
from gate_core.errors import GateError

QUESTIONS = {
    "verdict__cand_001": {
        "type": "choice",
        "instructions": "Carry forward?",
        "criteria": {"carry_forward": "yes", "reject": "no", "insufficient_data": "unknown"},
    },
    "is_ok": {"type": "noul", "instructions": "Is it ok?"},
}

GOOD_RESPONSE = {
    "model": "jev-1.13.0",
    "answers": {
        "verdict__cand_001": {
            "type": "choice",
            "choice": "carry_forward",
            "confidence": 0.91,
            "probabilities": {"carry_forward": 0.91, "reject": 0.09},
        },
        "is_ok": {"type": "noul", "noul": 0.77},
    },
    "usage": {"input_tokens": 900},
}


class FakeResponse:
    """A minimal context-manager response, as urllib hands back."""

    def __init__(self, payload: bytes) -> None:
        self.payload = payload

    def read(self) -> bytes:
        return self.payload

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *args: object) -> None:
        return None


class EnvFile(unittest.TestCase):
    def test_reads_key_value_comments_and_quotes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / ".env"
            path.write_text(
                "# a comment\n"
                "TYPESAFE_API_KEY=abc123\n"
                'QUOTED="with spaces"\n'
                "SINGLE='also fine'\n"
                "export EXPORTED=yes\n"
                "\n"
                "not a pair\n",
                encoding="utf-8",
            )
            values = jev.read_env_file(path)
        self.assertEqual(values["TYPESAFE_API_KEY"], "abc123")
        self.assertEqual(values["QUOTED"], "with spaces")
        self.assertEqual(values["SINGLE"], "also fine")
        self.assertEqual(values["EXPORTED"], "yes")
        self.assertNotIn("not a pair", values)

    def test_a_missing_file_reads_as_empty(self) -> None:
        self.assertEqual(jev.read_env_file(pathlib.Path("does-not-exist.env")), {})

    def test_the_environment_wins_over_the_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / ".env"
            path.write_text("TYPESAFE_API_KEY=from-file\n", encoding="utf-8")
            import os

            os.environ["GATE_TEST_KEY"] = "from-env"
            try:
                config = jev.load_config(api_key_env="GATE_TEST_KEY", env_file=path)
            finally:
                del os.environ["GATE_TEST_KEY"]
        self.assertEqual(config.api_key, "from-env")
        self.assertIn("environment variable", config.key_source)

    def test_the_key_is_never_reported(self) -> None:
        config = jev.JevConfig(api_key="supersecret", key_source="test")
        described = jev.describe_environment(config)
        self.assertNotIn("supersecret", json.dumps(described))
        self.assertTrue(described["api_key_present"])
        self.assertEqual(described["api_key_length"], len("supersecret"))

    def test_a_missing_key_is_reported_not_raised_at_configuration_time(self) -> None:
        import os

        os.environ.pop("GATE_TEST_ABSENT", None)
        config = jev.load_config(api_key_env="GATE_TEST_ABSENT", env_file=pathlib.Path("nope.env"))
        self.assertIsNone(config.api_key)
        self.assertEqual(config.key_source, "unset")


class MissingKey(unittest.TestCase):
    def test_judging_without_a_key_is_a_no_api_key_failure(self) -> None:
        config = jev.JevConfig(api_key=None)
        with self.assertRaises(GateError) as caught:
            jev.judge({}, QUESTIONS, config)
        self.assertEqual(caught.exception.code, "NO_API_KEY")
        self.assertIn("verdict_preview", caught.exception.message)


class ResponseValidation(unittest.TestCase):
    def _parse(self, payload: dict) -> jev.JevResponse:
        return jev._parse_response(payload, QUESTIONS)

    def test_a_good_response_parses(self) -> None:
        response = self._parse(GOOD_RESPONSE)
        self.assertEqual(response.model, "jev-1.13.0")
        self.assertEqual(response.answers["verdict__cand_001"].choice, "carry_forward")
        self.assertAlmostEqual(response.answers["verdict__cand_001"].confidence or 0.0, 0.91)
        self.assertAlmostEqual(response.answers["is_ok"].noul or 0.0, 0.77)
        self.assertEqual(response.usage["input_tokens"], 900)

    def test_a_missing_answer_is_a_schema_violation(self) -> None:
        payload = json.loads(json.dumps(GOOD_RESPONSE))
        del payload["answers"]["is_ok"]
        with self.assertRaises(GateError) as caught:
            self._parse(payload)
        self.assertEqual(caught.exception.code, "SCHEMA_VIOLATION")
        self.assertIn("is_ok", caught.exception.message)

    def test_a_choice_outside_the_criteria_is_refused(self) -> None:
        """A verdict the code cannot act on is not a weak answer, it is no answer."""

        payload = json.loads(json.dumps(GOOD_RESPONSE))
        payload["answers"]["verdict__cand_001"]["choice"] = "probably_fine"
        with self.assertRaises(GateError) as caught:
            self._parse(payload)
        self.assertEqual(caught.exception.code, "SCHEMA_VIOLATION")
        self.assertIn("not one of the options", caught.exception.message)

    def test_an_empty_choice_is_refused(self) -> None:
        payload = json.loads(json.dumps(GOOD_RESPONSE))
        payload["answers"]["verdict__cand_001"]["choice"] = ""
        with self.assertRaises(GateError):
            self._parse(payload)

    def test_a_missing_noul_is_refused(self) -> None:
        payload = json.loads(json.dumps(GOOD_RESPONSE))
        del payload["answers"]["is_ok"]["noul"]
        with self.assertRaises(GateError) as caught:
            self._parse(payload)
        self.assertEqual(caught.exception.code, "SCHEMA_VIOLATION")

    def test_a_noul_outside_zero_to_one_is_refused(self) -> None:
        payload = json.loads(json.dumps(GOOD_RESPONSE))
        payload["answers"]["is_ok"]["noul"] = 1.4
        with self.assertRaises(GateError) as caught:
            self._parse(payload)
        self.assertEqual(caught.exception.code, "SCHEMA_VIOLATION")

    def test_a_type_mismatch_is_refused(self) -> None:
        payload = json.loads(json.dumps(GOOD_RESPONSE))
        payload["answers"]["is_ok"]["type"] = "choice"
        with self.assertRaises(GateError):
            self._parse(payload)

    def test_a_response_without_answers_is_a_bad_response(self) -> None:
        with self.assertRaises(GateError) as caught:
            self._parse({"model": "jev-1.13.0"})
        self.assertEqual(caught.exception.code, "BAD_RESPONSE")

    def test_an_answer_that_is_not_an_object_is_a_schema_violation(self) -> None:
        payload = json.loads(json.dumps(GOOD_RESPONSE))
        payload["answers"]["is_ok"] = [0.7]
        with self.assertRaises(GateError) as caught:
            self._parse(payload)
        self.assertEqual(caught.exception.code, "SCHEMA_VIOLATION")

    def test_probabilities_survive_for_audit(self) -> None:
        response = self._parse(GOOD_RESPONSE)
        probabilities = response.answers["verdict__cand_001"].probabilities
        self.assertAlmostEqual(probabilities["carry_forward"], 0.91)


class Endpoints(unittest.TestCase):
    """The SDK and the HTTP path want different URLs, and mixing them fails silently.

    This was a real defect: ``base_url`` was set to the full endpoint, the SDK appended its own
    path, and every SDK call returned ``404 /v1/systemone/v1/systemone``. It stayed hidden for the
    whole HTTP-only phase and only appeared once the SDK was installed.
    """

    def test_the_sdk_base_url_is_the_host_only(self) -> None:
        config = jev.JevConfig(api_key="k")
        self.assertEqual(config.base_url, "https://api.typesafe.ai")
        self.assertNotIn(jev.ENDPOINT_PATH, config.base_url)

    def test_the_http_endpoint_is_the_full_url(self) -> None:
        config = jev.JevConfig(api_key="k")
        self.assertEqual(config.endpoint, "https://api.typesafe.ai/v1/systemone")

    def test_the_endpoint_is_derived_from_the_base_url(self) -> None:
        config = jev.JevConfig(api_key="k", base_url="https://gateway.internal/ts")
        self.assertEqual(config.endpoint, "https://gateway.internal/ts/v1/systemone")

    def test_a_full_endpoint_in_configuration_is_normalised(self) -> None:
        """Either spelling means the same deployment, so both are accepted."""

        self.assertEqual(
            jev.normalize_base_url("https://api.typesafe.ai/v1/systemone"),
            "https://api.typesafe.ai",
        )
        self.assertEqual(
            jev.normalize_base_url("https://api.typesafe.ai/"), "https://api.typesafe.ai"
        )
        self.assertEqual(
            jev.normalize_base_url("  https://api.typesafe.ai/v1/systemone/  "),
            "https://api.typesafe.ai",
        )

    def test_an_empty_base_url_falls_back_to_the_default(self) -> None:
        self.assertEqual(jev.normalize_base_url("   "), jev.DEFAULT_BASE_URL)

    def test_a_prefix_that_is_not_the_endpoint_is_kept(self) -> None:
        self.assertEqual(
            jev.normalize_base_url("https://proxy.internal/ts"), "https://proxy.internal/ts"
        )

    def test_the_sdk_never_doubles_the_path(self) -> None:
        config = jev.JevConfig(api_key="k")
        self.assertNotIn(f"{jev.ENDPOINT_PATH}{jev.ENDPOINT_PATH}", config.endpoint)


def pin_http_only(case: unittest.TestCase) -> None:
    """Make ``judge`` take the HTTP path for the duration of one test case.

    ``judge`` prefers the SDK whenever it is importable, and the injected ``opener`` /
    ``sleep`` are consulted only on the HTTP path. A machine set up from the README has
    the SDK installed (``requirements.txt`` pins it), so without this the cases below
    would call the real API with a dummy key and then assert on a 401 instead of on their
    own stub.
    """

    patcher = mock.patch.object(jev, "sdk_available", return_value=False)
    patcher.start()
    case.addCleanup(patcher.stop)


class Transport(unittest.TestCase):
    def setUp(self) -> None:
        """Drive the HTTP path. ``judge`` would otherwise prefer an importable SDK."""

        pin_http_only(self)

    def _config(self) -> jev.JevConfig:
        return jev.JevConfig(api_key="k", attempts=1, timeout_s=1.0)

    def test_a_429_is_rate_limited_and_retryable(self) -> None:
        error = urllib.error.HTTPError(
            "https://x", 429, "Too Many Requests", {"Retry-After": "3"}, io.BytesIO(b"slow down")
        )
        classified = jev._http_error(error)
        self.assertIsInstance(classified, jev._Retryable)
        self.assertEqual(classified.error.code, "RATE_LIMITED")
        self.assertEqual(classified.retry_after, 3.0)

    def test_a_500_is_a_retryable_network_failure(self) -> None:
        error = urllib.error.HTTPError("https://x", 503, "Unavailable", {}, io.BytesIO(b""))
        classified = jev._http_error(error)
        self.assertIsInstance(classified, jev._Retryable)
        self.assertEqual(classified.error.code, "NETWORK")

    def test_a_401_points_at_the_key(self) -> None:
        error = urllib.error.HTTPError("https://x", 401, "Unauthorized", {}, io.BytesIO(b""))
        classified = jev._http_error(error)
        self.assertIsInstance(classified, GateError)
        self.assertEqual(classified.code, "NO_API_KEY")

    def test_a_400_is_a_bad_response_and_not_retried(self) -> None:
        error = urllib.error.HTTPError("https://x", 400, "Bad Request", {}, io.BytesIO(b"nope"))
        classified = jev._http_error(error)
        self.assertIsInstance(classified, GateError)
        self.assertEqual(classified.code, "BAD_RESPONSE")

    def test_retry_after_accepts_an_http_date(self) -> None:
        from email.utils import formatdate
        import time as time_module

        headers = {"Retry-After": formatdate(time_module.time() + 5, usegmt=True)}
        seconds = jev._retry_after_seconds(headers)
        self.assertIsNotNone(seconds)
        self.assertGreater(seconds or 0.0, 2.0)

    def test_an_unparseable_retry_after_is_ignored(self) -> None:
        self.assertIsNone(jev._retry_after_seconds({"Retry-After": "soon"}))

    def test_the_http_path_sends_the_documented_shape(self) -> None:
        captured: dict[str, object] = {}

        def opener(request: object, timeout: float | None = None) -> FakeResponse:
            captured["url"] = getattr(request, "full_url", None)
            captured["headers"] = dict(getattr(request, "headers", {}))
            captured["body"] = json.loads(getattr(request, "data", b"{}").decode("utf-8"))
            captured["timeout"] = timeout
            return FakeResponse(json.dumps(GOOD_RESPONSE).encode("utf-8"))

        payload = {"state": {"a": 1}, "model": "jev-latest", "questions": QUESTIONS}
        raw = jev._call_via_http(payload, self._config(), opener=opener)
        self.assertEqual(raw["model"], "jev-1.13.0")
        self.assertEqual(captured["url"], jev.DEFAULT_ENDPOINT)
        self.assertEqual(captured["body"]["model"], "jev-latest")
        self.assertIn("verdict__cand_001", captured["body"]["questions"])
        headers = {key.lower(): value for key, value in dict(captured["headers"]).items()}  # type: ignore[arg-type]
        self.assertEqual(headers.get("Authorization".lower()), "Bearer k")
        self.assertIn("application/json", str(headers.get("content-type", "")))

    def test_a_non_json_body_is_a_bad_response(self) -> None:
        def opener(request: object, timeout: float | None = None) -> FakeResponse:
            return FakeResponse(b"<html>gateway error</html>")

        with self.assertRaises(GateError) as caught:
            jev._call_via_http({"state": {}, "questions": {}}, self._config(), opener=opener)
        self.assertEqual(caught.exception.code, "BAD_RESPONSE")

    def test_a_timeout_surfaces_as_a_timeout(self) -> None:
        def opener(request: object, timeout: float | None = None) -> FakeResponse:
            raise TimeoutError("timed out")

        with self.assertRaises(jev._Retryable) as caught:
            jev._call_via_http({"state": {}, "questions": {}}, self._config(), opener=opener)
        self.assertEqual(caught.exception.error.code, "TIMEOUT")
        self.assertTrue(caught.exception.error.message.startswith("the API did not answer"))

    def test_an_unreachable_host_surfaces_as_network(self) -> None:
        def opener(request: object, timeout: float | None = None) -> FakeResponse:
            raise urllib.error.URLError("getaddrinfo failed")

        with self.assertRaises(jev._Retryable) as caught:
            jev._call_via_http({"state": {}, "questions": {}}, self._config(), opener=opener)
        self.assertEqual(caught.exception.error.code, "NETWORK")

    def test_a_retryable_failure_becomes_a_typed_error_once_retries_run_out(self) -> None:
        """The classification is only useful if it reaches the caller as a GateError."""

        def opener(request: object, timeout: float | None = None) -> FakeResponse:
            raise TimeoutError("timed out")

        with self.assertRaises(GateError) as caught:
            jev.judge(
                {"a": 1}, QUESTIONS, self._config(), opener=opener, sleep=lambda _s: None
            )
        self.assertEqual(caught.exception.code, "TIMEOUT")


class Retry(unittest.TestCase):
    def setUp(self) -> None:
        """Drive the HTTP path. ``judge`` would otherwise prefer an importable SDK."""

        pin_http_only(self)

    def test_a_rate_limit_is_retried_and_then_succeeds(self) -> None:
        attempts: list[int] = []
        slept: list[float] = []

        def opener(request: object, timeout: float | None = None) -> FakeResponse:
            attempts.append(1)
            if len(attempts) == 1:
                raise urllib.error.HTTPError(
                    "https://x", 429, "Too Many Requests", {"Retry-After": "2"}, io.BytesIO(b"")
                )
            return FakeResponse(json.dumps(GOOD_RESPONSE).encode("utf-8"))

        config = jev.JevConfig(api_key="k", attempts=3, timeout_s=1.0, backoff_s=0.01)
        response = jev.judge(
            {"a": 1}, QUESTIONS, config, opener=opener, sleep=lambda seconds: slept.append(seconds)
        )
        self.assertEqual(len(attempts), 2)
        self.assertEqual(slept, [2.0])
        self.assertEqual(response.attempts, 2)
        self.assertEqual(response.answers["is_ok"].noul or 0.0, 0.77)

    def test_the_retry_budget_is_finite_and_the_failure_is_typed(self) -> None:
        def opener(request: object, timeout: float | None = None) -> FakeResponse:
            raise urllib.error.URLError("still down")

        config = jev.JevConfig(api_key="k", attempts=3, timeout_s=1.0, backoff_s=0.0)
        with self.assertRaises(GateError) as caught:
            jev.judge({"a": 1}, QUESTIONS, config, opener=opener, sleep=lambda _s: None)
        self.assertEqual(caught.exception.code, "NETWORK")

    def test_a_bad_response_is_not_retried(self) -> None:
        attempts: list[int] = []

        def opener(request: object, timeout: float | None = None) -> FakeResponse:
            attempts.append(1)
            return FakeResponse(b"not json")

        config = jev.JevConfig(api_key="k", attempts=3, timeout_s=1.0, backoff_s=0.0)
        with self.assertRaises(GateError):
            jev.judge({"a": 1}, QUESTIONS, config, opener=opener, sleep=lambda _s: None)
        self.assertEqual(len(attempts), 1)

    def test_a_schema_violation_is_not_retried(self) -> None:
        """Retrying a well-formed wrong answer would only produce another wrong answer."""

        attempts: list[int] = []
        payload = json.loads(json.dumps(GOOD_RESPONSE))
        payload["answers"]["verdict__cand_001"]["choice"] = "nonsense"

        def opener(request: object, timeout: float | None = None) -> FakeResponse:
            attempts.append(1)
            return FakeResponse(json.dumps(payload).encode("utf-8"))

        config = jev.JevConfig(api_key="k", attempts=3, timeout_s=1.0, backoff_s=0.0)
        with self.assertRaises(GateError) as caught:
            jev.judge({"a": 1}, QUESTIONS, config, opener=opener, sleep=lambda _s: None)
        self.assertEqual(caught.exception.code, "SCHEMA_VIOLATION")
        self.assertEqual(len(attempts), 1)


class SdkPath(unittest.TestCase):
    """Which transport ``judge`` picks, in both directions.

    The classes above pin the HTTP path; these two pin the rule they pinned it *against*,
    so "always take HTTP" cannot be introduced without a failure here. ``sdk_available``
    is patched rather than read, so both assertions hold on a machine with the SDK and on
    one without it.
    """

    def test_the_sdk_is_used_when_it_is_importable(self) -> None:
        with mock.patch.object(jev, "sdk_available", return_value=True), mock.patch.object(
            jev, "_call_via_sdk", return_value=GOOD_RESPONSE
        ) as sdk:
            response = jev.judge({"a": 1}, QUESTIONS, jev.JevConfig(api_key="k"))

        self.assertEqual(sdk.call_count, 1)
        self.assertEqual(response.delivery, "typesafe_sdk")
        self.assertEqual(response.answers["is_ok"].noul or 0.0, 0.77)

    def test_the_http_path_is_used_when_the_sdk_is_absent(self) -> None:
        called: list[int] = []

        def opener(request: object, timeout: float | None = None) -> FakeResponse:
            called.append(1)
            return FakeResponse(json.dumps(GOOD_RESPONSE).encode("utf-8"))

        with mock.patch.object(jev, "sdk_available", return_value=False):
            response = jev.judge({"a": 1}, QUESTIONS, jev.JevConfig(api_key="k"), opener=opener)

        self.assertEqual(len(called), 1)
        self.assertEqual(response.delivery, "http")


@contextlib.contextmanager
def without_backend_environment():
    """Remove every variable this module reads, so a case sees only the file it wrote.

    Without this a case would pass or fail depending on the machine's own environment — the
    values are set in a running deployment — which is the kind of environment-dependent test
    that teaches nothing when it fails.
    """

    names = [name for group in jev.ENV_SETTINGS.values() for name in group]
    saved = {name: os.environ.pop(name) for name in names if name in os.environ}
    try:
        yield
    finally:
        os.environ.update(saved)


def settings_file(text: str) -> pathlib.Path:
    """Write a temporary ``.env`` and return its path."""

    directory = tempfile.mkdtemp()
    path = pathlib.Path(directory) / ".env"
    path.write_text(text, encoding="utf-8")
    return path


class SettingsFile(unittest.TestCase):
    """The settings file names the backend, and every value says which layer supplied it.

    This is the mechanism behind "switch backend by editing one file": a value the file names is
    not forwarded from the deployment profile, and the resolution chain is the same for every
    setting. The cases below pin both halves — the values, and the reported sources, because
    "which layer won" is what a reader needs when a switch does not take effect.
    """

    def test_the_file_supplies_endpoint_model_deadline_and_key(self) -> None:
        path = settings_file(
            "SYSTEMONE_BASE_URL=http://127.0.0.1:8181\n"
            "SYSTEMONE_MODEL=english\n"
            "SYSTEMONE_TIMEOUT_MS=300000\n"
            "SYSTEMONE_API_KEY=from-file\n"
        )
        with without_backend_environment():
            config = jev.load_config(env_file=path)
        self.assertEqual(config.base_url, "http://127.0.0.1:8181")
        self.assertEqual(config.model, "english")
        self.assertAlmostEqual(config.timeout_s, 300.0)
        self.assertEqual(config.api_key, "from-file")
        for source, variable in (
            (config.base_url_source, "SYSTEMONE_BASE_URL"),
            (config.model_source, "SYSTEMONE_MODEL"),
            (config.timeout_source, "SYSTEMONE_TIMEOUT_MS"),
            (config.key_source, "SYSTEMONE_API_KEY"),
        ):
            self.assertIn(variable, source)
            self.assertIn(str(path), source)

    def test_the_environment_wins_over_the_file(self) -> None:
        path = settings_file("SYSTEMONE_MODEL=english\n")
        with without_backend_environment(), mock.patch.dict(
            os.environ, {"SYSTEMONE_MODEL": "multilingual"}
        ):
            config = jev.load_config(env_file=path)
        self.assertEqual(config.model, "multilingual")
        self.assertIn("environment variable SYSTEMONE_MODEL", config.model_source)

    def test_a_parameter_wins_over_both(self) -> None:
        path = settings_file("SYSTEMONE_MODEL=english\n")
        with without_backend_environment(), mock.patch.dict(
            os.environ, {"SYSTEMONE_MODEL": "multilingual"}
        ):
            config = jev.load_config(model="jev-1.13.0", env_file=path)
        self.assertEqual(config.model, "jev-1.13.0")
        self.assertEqual(config.model_source, "parameter")

    def test_the_legacy_spelling_is_still_read(self) -> None:
        path = settings_file(
            "TYPESAFE_BASE_URL=https://api.typesafe.ai\nTYPESAFE_MODEL=jev-1.13.0\n"
        )
        with without_backend_environment():
            config = jev.load_config(env_file=path)
        self.assertEqual(config.model, "jev-1.13.0")
        self.assertEqual(config.base_url, "https://api.typesafe.ai")
        self.assertIn("TYPESAFE_MODEL", config.model_source)

    def test_the_canonical_name_wins_over_the_legacy_alias_in_the_same_source(self) -> None:
        path = settings_file("TYPESAFE_MODEL=old\nSYSTEMONE_MODEL=new\n")
        with without_backend_environment():
            config = jev.load_config(env_file=path)
        self.assertEqual(config.model, "new")

    def test_a_configured_key_variable_falls_back_to_its_alias(self) -> None:
        """``apiKeyEnv: TYPESAFE_API_KEY`` must still find a file that uses the canonical name."""

        path = settings_file("SYSTEMONE_API_KEY=canonical\n")
        with without_backend_environment():
            config = jev.load_config(api_key_env="TYPESAFE_API_KEY", env_file=path)
        self.assertEqual(config.api_key, "canonical")
        self.assertIn("SYSTEMONE_API_KEY", config.key_source)

    def test_a_custom_key_variable_means_exactly_that_variable(self) -> None:
        path = settings_file("SYSTEMONE_API_KEY=canonical\n")
        with without_backend_environment():
            config = jev.load_config(api_key_env="GATE_ONLY_THIS", env_file=path)
        self.assertIsNone(config.api_key)
        self.assertEqual(config.key_source, "unset")

    def test_the_defaults_apply_when_the_file_names_nothing(self) -> None:
        path = settings_file("# nothing here\n")
        with without_backend_environment():
            config = jev.load_config(env_file=path)
        self.assertEqual(config.model, jev.DEFAULT_MODEL)
        self.assertEqual(config.base_url, jev.DEFAULT_BASE_URL)
        self.assertAlmostEqual(config.timeout_s, jev.DEFAULT_TIMEOUT_S)
        self.assertEqual(config.model_source, "default")
        self.assertEqual(config.base_url_source, "default")
        self.assertEqual(config.timeout_source, "default")

    def test_a_malformed_deadline_is_refused_not_ignored(self) -> None:
        path = settings_file("SYSTEMONE_TIMEOUT_MS=soon\n")
        with without_backend_environment(), self.assertRaises(GateError) as caught:
            jev.load_config(env_file=path)
        self.assertEqual(caught.exception.code, "BAD_CONFIG")
        self.assertIn("SYSTEMONE_TIMEOUT_MS", caught.exception.message)

    def test_a_deadline_in_the_file_is_read_as_milliseconds(self) -> None:
        path = settings_file("SYSTEMONE_TIMEOUT_MS=250\n")
        with without_backend_environment():
            config = jev.load_config(env_file=path)
        self.assertAlmostEqual(config.timeout_s, 0.25)


class IntegerSettings(unittest.TestCase):
    """`maxPeaks`, the candidate ceilings: same three layers, same refusal to guess."""

    def test_the_file_supplies_the_value(self) -> None:
        path = settings_file("SYSTEMONE_MAX_CANDIDATES_PER_REQUEST=3\n")
        values, _ = jev.load_env_file(path)
        with without_backend_environment():
            number, source = jev.resolve_int(
                "max_candidates_per_request", default=10, values=values, path=path
            )
        self.assertEqual(number, 3)
        self.assertIn("SYSTEMONE_MAX_CANDIDATES_PER_REQUEST", source or "")

    def test_a_parameter_wins(self) -> None:
        path = settings_file("SYSTEMONE_MAX_PEAKS=5\n")
        values, _ = jev.load_env_file(path)
        with without_backend_environment():
            number, source = jev.resolve_int(
                "max_peaks", param=7, default=20, values=values, path=path
            )
        self.assertEqual(number, 7)
        self.assertEqual(source, "parameter")

    def test_the_default_applies_when_nothing_names_it(self) -> None:
        with without_backend_environment():
            number, source = jev.resolve_int("max_peaks", default=20)
        self.assertEqual(number, 20)
        self.assertIsNone(source)

    def test_a_malformed_value_is_refused(self) -> None:
        path = settings_file("SYSTEMONE_MAX_PEAKS=lots\n")
        values, _ = jev.load_env_file(path)
        with without_backend_environment(), self.assertRaises(GateError) as caught:
            jev.resolve_int("max_peaks", default=20, values=values, path=path)
        self.assertEqual(caught.exception.code, "BAD_CONFIG")
        self.assertIn("not a whole number", caught.exception.message)

    def test_a_non_positive_value_is_refused(self) -> None:
        path = settings_file("SYSTEMONE_MAX_PEAKS=0\n")
        values, _ = jev.load_env_file(path)
        with without_backend_environment(), self.assertRaises(GateError):
            jev.resolve_int("max_peaks", default=20, values=values, path=path)


class DeliverySetting(unittest.TestCase):
    """Which transport a run takes, and the refusal when the requested one is unavailable.

    The setting exists because the two paths do not report the same things back: the SDK's own
    response models ignore fields they do not know (its ``Usage`` model is ``extra="ignore"``), so
    a self-hosted backend that says "I truncated your input" loses that sentence on the SDK path.
    """

    def test_the_file_can_force_the_http_path(self) -> None:
        path = settings_file("SYSTEMONE_DELIVERY=http\n")
        with without_backend_environment():
            config = jev.load_config(env_file=path)
        self.assertEqual(config.delivery, "http")
        self.assertIn("SYSTEMONE_DELIVERY", config.delivery_source or "")
        self.assertIn(str(path), config.delivery_source or "")

    def test_http_forces_the_standard_library_even_when_the_sdk_is_importable(self) -> None:
        sdk_calls: list[int] = []
        opened: list[int] = []

        def opener(request: object, timeout: float | None = None) -> FakeResponse:
            opened.append(1)
            return FakeResponse(json.dumps(GOOD_RESPONSE).encode("utf-8"))

        with mock.patch.object(jev, "sdk_available", return_value=True), mock.patch.object(
            jev, "_call_via_sdk", side_effect=lambda *a, **k: sdk_calls.append(1)
        ):
            response = jev.judge(
                {"a": 1}, QUESTIONS, jev.JevConfig(api_key="k", delivery="http"), opener=opener
            )

        self.assertEqual(sdk_calls, [])
        self.assertEqual(len(opened), 1)
        self.assertEqual(response.delivery, "http")

    def test_asking_for_the_sdk_without_it_is_refused_not_fallen_back_from(self) -> None:
        with mock.patch.object(jev, "sdk_available", return_value=False), self.assertRaises(
            GateError
        ) as caught:
            jev.judge({"a": 1}, QUESTIONS, jev.JevConfig(api_key="k", delivery="sdk"))

        self.assertEqual(caught.exception.code, "BAD_CONFIG")
        self.assertIn("delivery is 'sdk'", caught.exception.message)

    def test_a_mistyped_delivery_is_refused(self) -> None:
        with self.assertRaises(GateError) as caught:
            jev.measure_delivery("sdkk", "the delivery setting")

        self.assertEqual(caught.exception.code, "BAD_CONFIG")
        self.assertIn("must be one of", caught.exception.message)

    def test_auto_keeps_preferring_the_sdk(self) -> None:
        with mock.patch.object(jev, "sdk_available", return_value=True):
            self.assertTrue(jev.wants_sdk(jev.JevConfig(delivery="auto")))
            self.assertEqual(jev.transport_label(jev.JevConfig(delivery="auto")), "typesafe_sdk")


class ProviderTruncation(unittest.TestCase):
    """A backend that says it did not read everything is recorded, not quietly believed.

    The field is not part of the documented protocol; it is read because a backend that reports
    its own truncation is the only source for it, and because "the answer was computed without the
    prompt" cannot be inferred from the answers afterwards.
    """

    def test_usage_fields_are_carried_through_verbatim(self) -> None:
        payload = dict(GOOD_RESPONSE)
        payload["usage"] = {
            "input_tokens": 2560,
            "output_tokens": 0,
            "state_tokens": 821,
            "state_tokens_dropped": 422,
            "truncated": True,
            "truncated_questions": ["is_ok"],
        }

        def opener(request: object, timeout: float | None = None) -> FakeResponse:
            return FakeResponse(json.dumps(payload).encode("utf-8"))

        with mock.patch.object(jev, "sdk_available", return_value=False):
            response = jev.judge({"a": 1}, QUESTIONS, jev.JevConfig(api_key="k"), opener=opener)

        self.assertTrue(jev.declares_truncation(response))
        self.assertEqual(response.provider_truncation["state_tokens_dropped"], 422)
        summary = jev.describe_truncation(response)
        self.assertIn("422", summary)
        self.assertIn("1 question", summary)

    def test_a_response_that_declares_nothing_is_not_called_complete(self) -> None:
        def opener(request: object, timeout: float | None = None) -> FakeResponse:
            return FakeResponse(json.dumps(GOOD_RESPONSE).encode("utf-8"))

        with mock.patch.object(jev, "sdk_available", return_value=False):
            response = jev.judge({"a": 1}, QUESTIONS, jev.JevConfig(api_key="k"), opener=opener)

        self.assertEqual(response.provider_truncation, {})
        self.assertFalse(jev.declares_truncation(response))


class SdkClientArguments(unittest.TestCase):
    """The SDK call forwards the configured deadline.

    Left to itself the SDK uses its own 10 s default, which is shorter than a self-hosted backend
    needs for a many-question request: a configured 300 s deadline then surfaces as a burst of
    TIMEOUTs that voids the whole run.
    """

    def test_the_configured_timeout_reaches_the_client(self) -> None:
        seen: list[dict[str, object]] = []
        calls: list[dict[str, object]] = []

        class FakeClient:
            def __init__(self, **kwargs: object) -> None:
                seen.append(kwargs)

            def __enter__(self) -> "FakeClient":
                return self

            def __exit__(self, *exc: object) -> bool:
                return False

            def system_one(self, **kwargs: object) -> dict:
                calls.append(kwargs)
                return GOOD_RESPONSE

        class FakeTypesafe:
            TypeSafeClient = FakeClient
            Choice = staticmethod(lambda **kwargs: kwargs)
            Noul = staticmethod(lambda **kwargs: kwargs)
            NoulCriteria = staticmethod(lambda **kwargs: kwargs)
            Score = staticmethod(lambda **kwargs: kwargs)

        with mock.patch.dict("sys.modules", {"typesafe_sdk": FakeTypesafe}):
            jev._call_via_sdk(
                {"state": {"a": 1}, "model": "alias", "questions": QUESTIONS},
                jev.JevConfig(api_key="k", timeout_s=300.0),
            )

        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0]["timeout"], 300.0)
        # Nothing extra by default: the hosted protocol defines no such field.
        self.assertNotIn("extra_body", calls[0])

    def test_max_len_goes_through_extra_body_on_the_sdk_path(self) -> None:
        """Otherwise the setting would apply to one transport and silently not the other."""

        calls: list[dict[str, object]] = []

        class FakeClient:
            def __init__(self, **kwargs: object) -> None:
                pass

            def __enter__(self) -> "FakeClient":
                return self

            def __exit__(self, *exc: object) -> bool:
                return False

            def system_one(self, **kwargs: object) -> dict:
                calls.append(kwargs)
                return GOOD_RESPONSE

        class FakeTypesafe:
            TypeSafeClient = FakeClient
            Choice = staticmethod(lambda **kwargs: kwargs)
            Noul = staticmethod(lambda **kwargs: kwargs)
            NoulCriteria = staticmethod(lambda **kwargs: kwargs)
            Score = staticmethod(lambda **kwargs: kwargs)

        with mock.patch.dict("sys.modules", {"typesafe_sdk": FakeTypesafe}):
            jev._call_via_sdk(
                {"state": {"a": 1}, "model": "alias", "questions": QUESTIONS},
                jev.JevConfig(api_key="k", timeout_s=60.0, max_len=2048),
            )

        self.assertEqual(calls[0]["extra_body"], {"max_len": 2048})


class MaxLenRequestField(unittest.TestCase):
    """An optional request field that widens the backend's window, sent only when asked for.

    It is not part of the documented protocol, so it must never appear by default: the hosted
    backend would be receiving a field its contract does not define. On a self-hosted backend it
    is the difference between the model seeing the candidate and seeing only the first ~400
    tokens of state.
    """

    def capture(self, config: jev.JevConfig) -> dict:
        seen: dict = {}

        def opener(request: object, timeout: float | None = None) -> FakeResponse:
            seen["body"] = json.loads(getattr(request, "data").decode("utf-8"))
            return FakeResponse(json.dumps(GOOD_RESPONSE).encode("utf-8"))

        with mock.patch.object(jev, "sdk_available", return_value=False):
            jev.judge({"a": 1}, QUESTIONS, config, opener=opener)
        return seen["body"]

    def test_nothing_is_sent_by_default(self) -> None:
        body = self.capture(jev.JevConfig(api_key="k"))
        self.assertNotIn("max_len", body)

    def test_the_configured_value_reaches_the_request(self) -> None:
        body = self.capture(jev.JevConfig(api_key="k", max_len=2048))
        self.assertEqual(body["max_len"], 2048)

    def test_the_settings_file_names_it_and_says_so(self) -> None:
        path = settings_file("SYSTEMONE_MAX_LEN=2048\n")
        with without_backend_environment():
            config = jev.load_config(env_file=path)
        self.assertEqual(config.max_len, 2048)
        self.assertIn("SYSTEMONE_MAX_LEN", config.max_len_source or "")

    def test_a_bad_value_is_refused(self) -> None:
        path = settings_file("SYSTEMONE_MAX_LEN=wide\n")
        with without_backend_environment(), self.assertRaises(GateError) as caught:
            jev.load_config(env_file=path)
        self.assertEqual(caught.exception.code, "BAD_CONFIG")


if __name__ == "__main__":
    unittest.main()
