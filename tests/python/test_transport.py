"""Tests for how a status is read once, and how a request is opened each time.

Two defects live here, and neither can be seen from the value it produces. The first: the same
HTTP status was classified in two places, one reading the code and one reading the exception's
text, so a 451 came out as ``BAD_RESPONSE`` on the urllib path and as a retryable ``NETWORK`` on
the SDK path — four requests and seven seconds of backoff, then a message telling the reader to
look at the network. The second: ``urllib.request.urlopen`` caches its opener in a module-level
global, so a long-lived worker never sees a proxy set after its first call, and the reachability
probe reported on an environment that no longer existed.

No test here opens a socket. The probe is driven through an injected ``fresh_open``, and the
"what does a status mean" cases are pure functions.
"""

from __future__ import annotations

import io
import json
import tempfile
import pathlib
import unittest
import urllib.error
from unittest import mock

from gate_bridge import ops
from gate_core import httpstatus, jev, transport
from gate_core.errors import GateError

PEAKS = "mz,intensity\n79.0548,100.0\n51.0,20.0\n39.0,5.0\n"

_451_BODY = '{"title":"Typesafe is not available in your region.","status":451}'


def http_error(
    status: int, body: bytes = b"", headers: dict | None = None
) -> urllib.error.HTTPError:
    """An ``HTTPError`` shaped like the one urllib raises, without a response behind it."""

    return urllib.error.HTTPError(
        "https://api.example/v1/systemone", status, "reason", headers or {}, io.BytesIO(body)
    )


class StatusIsReadOnce(unittest.TestCase):
    """Every status has one reading, and the reading says whether another attempt can help."""

    def test_a_451_is_a_region_or_policy_block_and_is_not_retried(self) -> None:
        reading = httpstatus.classify(451, _451_BODY)
        self.assertEqual(reading.code, "BLOCKED")
        self.assertFalse(reading.retryable)
        # The sentence this check used to print for every status. A 451 is neither a credential
        # question nor a network one, and saying so sends the reader to fix the wrong thing.
        self.assertNotIn("authentication", reading.message.lower())
        self.assertIn("region", reading.message.lower())

    def test_a_407_points_at_the_proxy_not_the_api_key(self) -> None:
        reading = httpstatus.classify(407)
        self.assertEqual(reading.code, "PROXY_AUTH")
        self.assertFalse(reading.retryable)
        self.assertIn("proxy", reading.message.lower())
        self.assertNotEqual(reading.code, "NO_API_KEY")

    def test_a_401_and_a_403_are_about_the_key(self) -> None:
        for status in (401, 403):
            reading = httpstatus.classify(status)
            self.assertEqual(reading.code, "NO_API_KEY", status)
            self.assertFalse(reading.retryable, status)

    def test_a_404_points_at_the_url(self) -> None:
        reading = httpstatus.classify(404)
        self.assertEqual(reading.code, "BAD_RESPONSE")
        self.assertFalse(reading.retryable)
        self.assertIn("base_url", reading.message)

    def test_a_429_is_retryable_and_carries_the_servers_wait(self) -> None:
        reading = httpstatus.classify(429, retry_after=3.0)
        self.assertEqual(reading.code, "RATE_LIMITED")
        self.assertTrue(reading.retryable)
        self.assertEqual(reading.retry_after, 3.0)

    def test_a_5xx_is_retryable(self) -> None:
        for status in (500, 503):
            reading = httpstatus.classify(status)
            self.assertEqual(reading.code, "NETWORK", status)
            self.assertTrue(reading.retryable, status)

    def test_any_other_4xx_is_not_retried_and_quotes_the_body(self) -> None:
        reading = httpstatus.classify(400, "question 5 is malformed")
        self.assertEqual(reading.code, "BAD_RESPONSE")
        self.assertFalse(reading.retryable)
        self.assertIn("question 5 is malformed", reading.message)

    def test_a_multi_line_body_becomes_one_line(self) -> None:
        reading = httpstatus.classify(400, "first line\n\nsecond line")
        self.assertNotIn("\n", reading.message)
        self.assertIn("first line second line", reading.message)

    def test_a_long_body_is_bounded(self) -> None:
        reading = httpstatus.classify(400, "x" * 5000)
        self.assertLessEqual(len(httpstatus.one_line("x" * 5000)), httpstatus.MAX_BODY_CHARS)


class TheUrllibPathUsesThatReading(unittest.TestCase):
    def test_a_451_does_not_surface_as_a_retryable_transport_failure(self) -> None:
        classified = jev._http_error(http_error(451, _451_BODY.encode()))
        self.assertIsInstance(classified, GateError)
        self.assertEqual(classified.code, "BLOCKED")

    def test_a_503_is_still_retryable(self) -> None:
        classified = jev._http_error(http_error(503))
        self.assertEqual(type(classified).__name__, "_Retryable")
        self.assertEqual(classified.error.code, "NETWORK")

    def test_a_429_keeps_the_retry_after_header(self) -> None:
        classified = jev._http_error(http_error(429, b"slow down", {"Retry-After": "3"}))
        self.assertEqual(type(classified).__name__, "_Retryable")
        self.assertEqual(classified.retry_after, 3.0)


class TheSdkPathReadsTheStatusRatherThanGuessing(unittest.TestCase):
    """The SDK path used to classify from the message text, and matched a bare ``"5"``."""

    def test_a_client_error_whose_message_mentions_a_five_is_not_a_server_error(self) -> None:
        # This is the regression: "question 5" made a 400 look like a retryable network failure.
        classified = jev._classify_transport_error(
            Exception("HTTP 400: question 5 has an unsupported type")
        )
        self.assertIsInstance(classified, GateError)
        self.assertEqual(classified.code, "BAD_RESPONSE")

    def test_a_real_5xx_in_the_text_is_still_retryable(self) -> None:
        classified = jev._classify_transport_error(Exception("HTTP 503 service unavailable"))
        self.assertEqual(type(classified).__name__, "_Retryable")
        self.assertEqual(classified.error.code, "NETWORK")

    def test_a_connection_error_is_still_the_network(self) -> None:
        classified = jev._classify_transport_error(ConnectionError("[WinError 10061] refused"))
        self.assertEqual(type(classified).__name__, "_Retryable")
        self.assertEqual(classified.error.code, "NETWORK")

    def test_a_timeout_is_still_a_timeout(self) -> None:
        classified = jev._classify_transport_error(TimeoutError("Request timed out"))
        self.assertEqual(type(classified).__name__, "_Retryable")
        self.assertEqual(classified.error.code, "TIMEOUT")

    def test_a_status_attribute_is_used_instead_of_the_text(self) -> None:
        class SdkApiError(Exception):
            status = 451

            def __str__(self) -> str:
                return "451 Typesafe is not available in your region."

        classified = jev._classify_transport_error(SdkApiError())
        self.assertIsInstance(classified, GateError)
        self.assertEqual(classified.code, "BLOCKED")

    def test_the_sdks_retry_after_in_milliseconds_becomes_seconds(self) -> None:
        class SdkRateLimit(Exception):
            status = 429
            retry_after_ms = 2500

            def __str__(self) -> str:
                return "429 too many requests"

        classified = jev._classify_transport_error(SdkRateLimit())
        self.assertEqual(classified.error.code, "RATE_LIMITED")
        self.assertEqual(classified.retry_after, 2.5)

    def test_the_real_sdk_exception_is_read_through_its_status(self) -> None:
        # The class whose __str__ begins with the status; this is the case the loose "5" match
        # turned into a retryable NETWORK in a real archived run.
        try:
            import httpx2
            from typesafe_sdk._core.errors import TypeSafeAPIError
        except ImportError:  # pragma: no cover - the SDK is optional by design
            self.skipTest("the client SDK is not importable, so the SDK path cannot be built")

        error = TypeSafeAPIError(451, {"title": "not available in your region"}, httpx2.Headers())
        classified = jev._classify_transport_error(error)
        self.assertIsInstance(classified, GateError)
        self.assertEqual(classified.code, "BLOCKED")
        self.assertNotEqual(classified.code, "NETWORK")


class AFreshOpenerPerCall(unittest.TestCase):
    """The opener is built per call, so proxy changes are visible to the next call."""

    def test_fresh_open_builds_an_opener_every_time(self) -> None:
        builds: list[int] = []

        class Stub:
            def open(self, request: object, timeout: float | None = None) -> object:
                raise urllib.error.URLError("stub")

        def build() -> Stub:
            builds.append(1)
            return Stub()

        with mock.patch("urllib.request.build_opener", build):
            for _ in range(3):
                with self.assertRaises(urllib.error.URLError):
                    transport.fresh_open("http://example.invalid", timeout=1)

        self.assertEqual(len(builds), 3, "one opener per call, not one per process")

    def test_the_http_path_defaults_to_that_fresh_opener(self) -> None:
        calls: list[int] = []

        def fake_open(request: object, timeout: float | None = None) -> object:
            calls.append(1)
            raise urllib.error.URLError("stub")

        config = jev.JevConfig(api_key="k", attempts=1, timeout_s=1.0)
        with mock.patch.object(transport, "fresh_open", fake_open):
            with self.assertRaises(jev._Retryable):
                jev._call_via_http({"state": {}}, config)
        self.assertEqual(len(calls), 1)


class TheProbeReportsWhatItFound(unittest.TestCase):
    """The probe returns facts, and a status that stops a judgement is not reported as ready."""

    def probe(self, side_effect=None, return_value=None) -> tuple[bool, str, dict]:
        if side_effect is not None:
            patcher = mock.patch.object(transport, "fresh_open", side_effect=side_effect)
        else:
            patcher = mock.patch.object(transport, "fresh_open", return_value=return_value)
        with patcher:
            return ops._probe_endpoint("https://api.example/v1/systemone", timeout_s=1)

    def test_a_451_fails_the_check_and_says_nothing_about_authentication(self) -> None:
        reachable, detail, facts = self.probe(side_effect=http_error(451, _451_BODY.encode()))
        self.assertTrue(reachable, "the host answered, so the network path IS open")
        self.assertEqual(facts["httpStatus"], 451)
        self.assertEqual(facts["checkStatus"], "fail")
        self.assertNotIn("authentication", detail.lower())
        self.assertEqual(facts["stack"], "urllib")

    def test_a_407_fails_the_check(self) -> None:
        reachable, _detail, facts = self.probe(side_effect=http_error(407))
        self.assertTrue(reachable)
        self.assertEqual(facts["checkStatus"], "fail")

    def test_a_401_leaves_the_network_question_answered(self) -> None:
        reachable, _detail, facts = self.probe(side_effect=http_error(401))
        self.assertTrue(reachable)
        self.assertEqual(facts["checkStatus"], "ok", "a 401 means the network is fine")

    def test_a_5xx_is_a_warning_rather_than_a_failure(self) -> None:
        _reachable, _detail, facts = self.probe(side_effect=http_error(503))
        self.assertEqual(facts["checkStatus"], "warn")

    def test_an_unreachable_host_fails(self) -> None:
        reachable, _detail, facts = self.probe(
            side_effect=urllib.error.URLError("no route to host")
        )
        self.assertFalse(reachable)
        self.assertEqual(facts["checkStatus"], "fail")
        self.assertIsNone(facts["httpStatus"])

    def test_every_reading_names_the_proxy_it_used(self) -> None:
        _reachable, _detail, facts = self.probe(side_effect=urllib.error.URLError("stub"))
        for key in ("stack", "endpointProbed", "proxy", "proxySource", "checkStatus"):
            self.assertIn(key, facts)

    def test_the_probe_builds_its_opener_per_call(self) -> None:
        calls: list[str] = []

        def fake_open(request: object, timeout: float | None = None) -> object:
            calls.append(str(getattr(request, "full_url", request)))
            raise urllib.error.URLError("stub")

        with mock.patch.object(transport, "fresh_open", fake_open):
            for _ in range(2):
                ops._probe_endpoint("https://api.example", timeout_s=1)
        self.assertEqual(len(calls), 2)


class _Answer:
    """A stand-in response. The probe reads one thing from it: the status."""

    def __init__(self, status: int) -> None:
        self.status = status

    def __enter__(self) -> "_Answer":
        return self

    def __exit__(self, *exception: object) -> bool:
        return False


class TheCheckCarriesTheProbesVerdict(unittest.TestCase):
    """The check's verdict comes from the probe's reading, not from "did anything answer"."""

    def check(self, side_effect=None, return_value=None) -> dict:
        if side_effect is not None:
            patcher = mock.patch.object(transport, "fresh_open", side_effect=side_effect)
        else:
            patcher = mock.patch.object(transport, "fresh_open", return_value=return_value)
        with patcher:
            report = ops.op_check({"apiKeyEnv": "DSH_GATE_TEST_KEY_THAT_IS_NOT_SET"})
        return next(item for item in report["checks"] if item["name"] == "endpoint reachability")

    def test_a_451_makes_the_environment_not_ready(self) -> None:
        entry = self.check(side_effect=http_error(451, _451_BODY.encode()))
        self.assertEqual(entry["status"], "fail")
        self.assertIn("region", entry["fix"])
        self.assertEqual(entry["facts"]["httpStatus"], 451)
        self.assertEqual(entry["facts"]["code"], "BLOCKED")

    def test_a_reachable_host_still_reports_ready(self) -> None:
        entry = self.check(return_value=_Answer(200))
        self.assertEqual(entry["status"], "ok")
        self.assertEqual(entry["fix"], "")

    def test_a_5xx_is_a_warning_rather_than_a_failure(self) -> None:
        entry = self.check(side_effect=http_error(503))
        self.assertEqual(entry["status"], "warn")
        self.assertNotEqual(entry["fix"], "", "a warning still needs an instruction")

    def test_the_check_names_the_transport_a_judgement_would_use(self) -> None:
        entry = self.check(return_value=_Answer(200))
        self.assertIn(entry["facts"]["transport"], ("typesafe_sdk", "urllib"))


class TheCheckNoticesAWorkerRunningStaleCode(unittest.TestCase):
    """A resident worker keeps the modules it imported, so a code change can look like a no-op.

    That is not hypothetical: a whole verification round was spent on a fix that was on disk and
    not in the running process. Reporting the stamp is what turns "the change had no effect" into
    "this worker is older than the file".
    """

    def test_a_freshly_imported_package_reports_itself_unchanged(self) -> None:
        facts = jev.source_freshness()
        self.assertFalse(facts["changed_since_import"])
        self.assertTrue(str(facts["package_dir"]).endswith("python"))

    def test_an_edited_file_makes_the_worker_stale(self) -> None:
        with mock.patch.object(jev, "_IMPORTED_STAMP", -1):
            facts = jev.source_freshness()
        self.assertTrue(facts["changed_since_import"])

    def test_the_doctor_carries_the_check_and_its_instruction(self) -> None:
        with mock.patch.object(jev, "_IMPORTED_STAMP", -1):
            report = ops.op_check({"apiKeyEnv": "DSH_GATE_TEST_KEY_THAT_IS_NOT_SET"})
        entry = next(item for item in report["checks"] if item["name"] == "worker code")
        self.assertEqual(entry["status"], "warn")
        self.assertIn("restart", entry["fix"])
        self.assertTrue(entry["facts"]["changed_since_import"])


class TheArchiveRecordsTheTransportEvenWhenItFailed(unittest.TestCase):
    """A failed run is the run whose transport a reader most needs, and it had no record at all."""

    def run_gate(self, judge_side_effect, output_dir: str | None = None) -> dict:
        with tempfile.TemporaryDirectory() as raw_directory:
            spectrum_path = pathlib.Path(raw_directory) / "peaks.csv"
            spectrum_path.write_text(PEAKS, encoding="utf-8")
            arguments = {
                "source": str(spectrum_path),
                "precursorMz": 195.0885,
                "precisionPpm": 5.0,
                "runId": "g-test-transport",
            }
            if output_dir is not None:
                arguments["outputDir"] = output_dir
            with mock.patch.object(jev, "judge", side_effect=judge_side_effect):
                return ops.op_run_gate(arguments)

    def test_both_snapshots_of_a_failed_run_carry_the_same_keys(self) -> None:
        """One run is two artifacts; a key that exists in one and not the other is a defect.

        The keys are learnt *after* judging returns (`delivery`, `model_reported`), so a run
        that never judged is exactly the run where a copy taken too early shows up.
        """

        with tempfile.TemporaryDirectory() as output_directory:
            payload = self.run_gate(
                GateError("BLOCKED", "the API refused for region reasons"),
                output_dir=output_directory,
            )
            logs = json.loads(
                pathlib.Path(payload["paths"]["snapshot"]).read_text(encoding="utf-8")
            )
            result = json.loads(
                pathlib.Path(payload["paths"]["result"]).read_text(encoding="utf-8")
            )

        embedded = result["snapshot"]
        self.assertEqual(
            set(logs), set(embedded), "the run's two snapshots must describe the same run"
        )
        for key in logs:
            self.assertEqual(logs[key], embedded[key], key)
        self.assertIn("model_reported", logs)
        self.assertIsNone(logs["model_reported"])
        self.assertEqual(logs["delivery"], "")

    def test_an_unjudged_result_states_that_no_model_reported(self) -> None:
        """Without an archive to compare against, the returned mapping still says it.

        This has to go through `op_run_gate`: the two keys are written by the bridge onto the
        run's snapshot after `unjudged_result` returns, so a direct unit call never sees them.
        """

        payload = self.run_gate(GateError("NO_API_KEY", "no key"))
        snapshot = payload["result"]["snapshot"]
        self.assertIn("model_reported", snapshot)
        self.assertIsNone(snapshot["model_reported"])
        self.assertIn("delivery", snapshot)
        self.assertEqual(snapshot["delivery"], "")

    def test_an_unjudged_run_records_transport_and_proxy(self) -> None:
        payload = self.run_gate(GateError("BLOCKED", "the API refused for region reasons"))
        snapshot = payload["result"]["snapshot"]
        self.assertIn("transport", snapshot)
        self.assertIn("proxy", snapshot)
        self.assertIn("proxy_changed_during_request", snapshot)
        self.assertIn(snapshot["transport"], ("typesafe_sdk", "urllib"))
        self.assertFalse(snapshot["proxy_changed_during_request"], "the proxy did not move mid-run")

    def test_an_unjudged_run_records_the_blocked_code(self) -> None:
        payload = self.run_gate(GateError("BLOCKED", "the API refused for region reasons"))
        verdicts = payload["result"]["verdicts"]
        self.assertTrue(verdicts)
        self.assertTrue(all(verdict["status"] == "unjudged" for verdict in verdicts))
        self.assertEqual(verdicts[0]["error"]["code"], "BLOCKED")
