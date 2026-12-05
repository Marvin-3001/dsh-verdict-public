"""Tests for the judging layer: the failure contract and the ordering rule.

Two properties are pinned here because they are the plugin's reason for existing:

* an unavailable judgement produces ``unjudged`` for every candidate and **no verdict**
  anywhere, whatever the failure was;
* ordering is by computed mass error, never by confidence.
"""

from __future__ import annotations

import json
import pathlib
import tempfile
import unittest

from gate_core import candidates, chemistry, judging, report, shaping
from gate_core.errors import GateError
from gate_core.jev import JevAnswer, JevResponse


def make_candidates() -> list[candidates.Candidate]:
    neutral = chemistry.monoisotopic_mass("C5H2Cl3N")
    found = candidates.enumerate_candidates(
        neutral + chemistry.PROTON_MASS, 3.0, adducts=["[M+H]+"]
    )
    return found[:3]


def make_response(candidate_list: list[candidates.Candidate], **overrides: object) -> JevResponse:
    request = shaping.build_request(
        peaks=[(180.93, 40.0), (107.99, 100.0)],
        candidates=candidate_list,
        spectrum_facts={"peak_count": 2},
        precision_ppm=3.0,
    )
    answers: dict[str, JevAnswer] = {}
    for question_id in request.questions:
        if question_id.startswith(shaping.REJECT_PREFIX):
            # The rejection question is a Noul: a low value means "do not reject". A decided
            # answer is used so the derived verdict is carry_forward, not the flagged one.
            answers[question_id] = JevAnswer(question_id=question_id, type="noul", noul=0.05)
        elif question_id == shaping.DATA_QUALITY_ID:
            answers[question_id] = JevAnswer(
                question_id=question_id,
                type="choice",
                choice="informative",
                confidence=0.8,
                probabilities={"informative": 0.8},
            )
        else:
            answers[question_id] = JevAnswer(question_id=question_id, type="noul", noul=0.95)

    for key, value in overrides.items():
        if key in answers and isinstance(value, dict):
            for field, field_value in value.items():  # type: ignore[union-attr]
                setattr(answers[key], field, field_value)
    return JevResponse(
        model="jev-1.13.0",
        answers=answers,
        usage={"input_tokens": 1200},
        delivery="http",
        raw={"model": "jev-1.13.0"},
    )


class UnjudgedContract(unittest.TestCase):
    """Every failure mode must produce unjudged results and no verdict."""

    def _assert_all_unjudged(self, error: Exception) -> None:
        found = make_candidates()
        result = judging.unjudged_result(found, error)
        self.assertEqual(len(result.verdicts), len(found))
        for verdict in result.verdicts:
            self.assertEqual(verdict.status, judging.STATUS_UNJUDGED)
            self.assertIsNone(verdict.verdict)
            self.assertEqual(verdict.reject_reason, judging.REASON_UNJUDGED)
            self.assertIsNotNone(verdict.error)
        self.assertEqual(result.carried_forward, [])
        self.assertTrue(result.unjudged)

    def test_no_key(self) -> None:
        self._assert_all_unjudged(GateError("NO_API_KEY", "no key"))

    def test_timeout(self) -> None:
        self._assert_all_unjudged(GateError("TIMEOUT", "deadline"))

    def test_rate_limited(self) -> None:
        self._assert_all_unjudged(GateError("RATE_LIMITED", "429"))

    def test_network_failure(self) -> None:
        self._assert_all_unjudged(GateError("NETWORK", "unreachable"))

    def test_bad_response(self) -> None:
        self._assert_all_unjudged(GateError("BAD_RESPONSE", "not json"))

    def test_schema_violation(self) -> None:
        self._assert_all_unjudged(GateError("SCHEMA_VIOLATION", "unknown option"))

    def test_an_unjudged_result_is_not_a_pass(self) -> None:
        """The distinction that must never blur."""

        found = make_candidates()
        result = judging.unjudged_result(found, GateError("TIMEOUT", "deadline"))
        self.assertEqual(result.judged, [])
        self.assertNotIn("carry_forward", json.dumps(result.as_dict()))

    def test_the_failure_code_survives_into_the_archive(self) -> None:
        found = make_candidates()
        result = judging.unjudged_result(found, GateError("RATE_LIMITED", "slow down"))
        archive = result.as_dict()
        self.assertEqual(archive["unjudged"][0]["code"], "RATE_LIMITED")
        self.assertIn("RATE_LIMITED", json.dumps(archive))

    def test_an_unjudged_snapshot_cannot_drift_from_the_run(self) -> None:
        """The result holds the run's snapshot by reference, not a copy taken before it was done.

        The bridge writes the keys it learns after judging onto that same mapping; a copy here
        is what made a failed run's two archives disagree on their key set.
        """

        snapshot: dict[str, object] = {"precision_ppm": 3.0}
        result = judging.unjudged_result(
            make_candidates(), GateError("TIMEOUT", "deadline"), snapshot=snapshot
        )
        self.assertIs(result.snapshot, snapshot)
        snapshot["model_reported"] = "jev-1.13.0"
        self.assertEqual(result.snapshot.get("model_reported"), "jev-1.13.0")
        self.assertEqual(result.as_dict()["snapshot"].get("model_reported"), "jev-1.13.0")


class Ordering(unittest.TestCase):
    def test_order_is_by_mass_error_not_confidence(self) -> None:
        """The worse candidate is given the *higher* confidence, and still sorts last.

        Confidence is now derived from the rejection answer: a rejection of 0.95 gives that
        candidate confidence 0.95, while keeping one at 0.02 gives confidence 0.98. So the
        better candidate is also the more confident one here, and the ordering below still
        follows the mass error rather than the confidence.
        """

        found = make_candidates()
        response = make_response(found)
        request = shaping.build_request(
            peaks=[(180.93, 40.0)],
            candidates=found,
            spectrum_facts={"peak_count": 1},
            precision_ppm=3.0,
        )
        worse = max(found, key=lambda c: abs(c.mass_error_ppm or 0.0))
        better = min(found, key=lambda c: abs(c.mass_error_ppm or 0.0))
        response.answers[f"{shaping.REJECT_PREFIX}{worse.candidate_id}"].noul = 0.95
        response.answers[f"{shaping.REJECT_PREFIX}{better.candidate_id}"].noul = 0.02

        result = judging.collect(response, found, request.question_candidates)
        self.assertEqual(result.verdicts[0].candidate_id, better.candidate_id)
        self.assertEqual(result.verdicts[0].verdict, shaping.VERDICT_CARRY_FORWARD)
        self.assertEqual(result.verdicts[-1].candidate_id, worse.candidate_id)
        self.assertEqual(result.verdicts[-1].verdict, shaping.VERDICT_REJECT)
        self.assertGreater(
            result.verdicts[0].confidence or 0.0,
            result.verdicts[-1].confidence or 0.0,
            "the mass order is independent of which answer was more confident",
        )

    def test_confidence_is_still_recorded_for_audit(self) -> None:
        found = make_candidates()
        response = make_response(found)
        request = shaping.build_request(
            peaks=[(180.93, 40.0)],
            candidates=found,
            spectrum_facts={"peak_count": 1},
            precision_ppm=3.0,
        )
        result = judging.collect(response, found, request.question_candidates)
        for verdict in result.verdicts:
            self.assertIsNotNone(verdict.confidence)
            self.assertTrue(verdict.probabilities)

    def test_a_candidate_without_a_mass_error_sorts_last(self) -> None:
        found = make_candidates()
        found[0].mass_error_ppm = None
        verdicts = [
            judging.CandidateVerdict(
                candidate_id=c.candidate_id,
                source=c.source,
                label=c.label,
                formula=c.formula,
                neutral_mass=c.neutral_mass,
                mass_error_ppm=c.mass_error_ppm,
                rdbe=c.rdbe,
                status=judging.STATUS_JUDGED,
                verdict="carry_forward",
            )
            for c in found
        ]
        ordered = judging.order_verdicts(verdicts)
        self.assertEqual(ordered[-1].candidate_id, found[0].candidate_id)


class RejectReasons(unittest.TestCase):
    def test_a_mass_failure_gets_the_mass_reason(self) -> None:
        found = make_candidates()[:1]
        response = make_response(found)
        response.answers[f"{shaping.REJECT_PREFIX}{found[0].candidate_id}"].noul = 0.95
        response.answers[f"{shaping.MASS_ERROR_PREFIX}{found[0].candidate_id}"].noul = 0.02
        request = shaping.build_request(
            peaks=[(180.93, 40.0)],
            candidates=found,
            spectrum_facts={"peak_count": 1},
            precision_ppm=3.0,
        )
        result = judging.collect(response, found, request.question_candidates)
        self.assertEqual(result.verdicts[0].reject_reason, judging.REASON_MASS_OUT_OF_TOLERANCE)

    def test_an_isotope_failure_gets_the_isotope_reason(self) -> None:
        found = make_candidates()[:1]
        for candidate in found:
            candidate.isotope_observed = {"m_plus_1": 0.01, "m_plus_2": 0.02}
        response = make_response(found)
        request = shaping.build_request(
            peaks=[(180.93, 40.0)],
            candidates=found,
            spectrum_facts={"peak_count": 1},
            precision_ppm=3.0,
        )
        response.answers[f"{shaping.REJECT_PREFIX}{found[0].candidate_id}"].noul = 0.95
        response.answers[f"{shaping.MASS_ERROR_PREFIX}{found[0].candidate_id}"].noul = 0.9
        for question_id in request.questions:
            if question_id.startswith(shaping.ISOTOPE_PREFIX):
                response.answers[question_id].noul = 0.01
        result = judging.collect(response, found, request.question_candidates)
        self.assertEqual(result.verdicts[0].reject_reason, judging.REASON_ISOTOPE_PATTERN_MISMATCH)

    def test_a_rejection_with_no_numeric_support_is_countable(self) -> None:
        """This is the number that tells a reader whether the gate uses the maths."""

        found = make_candidates()[:1]
        response = make_response(found)
        response.answers[f"{shaping.REJECT_PREFIX}{found[0].candidate_id}"].noul = 0.95
        request = shaping.build_request(
            peaks=[(180.93, 40.0)],
            candidates=found,
            spectrum_facts={"peak_count": 1},
            precision_ppm=3.0,
        )
        result = judging.collect(response, found, request.question_candidates)
        self.assertEqual(result.verdicts[0].reject_reason, judging.REASON_UNSTATED_EVIDENCE)
        distribution = judging.reject_reason_distribution(result.verdicts)
        self.assertEqual(distribution[judging.REASON_UNSTATED_EVIDENCE], 1)

    def test_a_rejection_on_a_margin_is_flagged_not_hidden(self) -> None:
        """A split answer is derived as not-rejected, and flagged so it is not read as a pass."""

        found = make_candidates()[:1]
        response = make_response(found)
        request = shaping.build_request(
            peaks=[(180.93, 40.0)],
            candidates=found,
            spectrum_facts={"peak_count": 1},
            precision_ppm=3.0,
        )
        # An exact tie: no option reaches a majority, so the derived verdict is the threshold's
        # own answer and the flag is the only thing marking it as undetermined.
        response.answers[f"{shaping.REJECT_PREFIX}{found[0].candidate_id}"].noul = 0.5
        result = judging.collect(response, found, request.question_candidates)
        verdict = result.verdicts[0]
        self.assertEqual(verdict.verdict, shaping.VERDICT_REJECT)
        self.assertTrue(verdict.undetermined_verdict)
        self.assertAlmostEqual(verdict.confidence or 0.0, 0.5, places=6)
        self.assertTrue(any("underdetermined" in warning for warning in result.warnings))

    def test_a_clear_answer_is_not_flagged(self) -> None:
        found = make_candidates()[:1]
        response = make_response(found)
        request = shaping.build_request(
            peaks=[(180.93, 40.0)],
            candidates=found,
            spectrum_facts={"peak_count": 1},
            precision_ppm=3.0,
        )
        response.answers[f"{shaping.REJECT_PREFIX}{found[0].candidate_id}"].noul = 0.05
        result = judging.collect(response, found, request.question_candidates)
        verdict = result.verdicts[0]
        self.assertEqual(verdict.verdict, shaping.VERDICT_CARRY_FORWARD)
        self.assertFalse(verdict.undetermined_verdict)
        self.assertAlmostEqual(verdict.confidence or 0.0, 0.95, places=6)
        self.assertFalse(any("underdetermined" in warning for warning in result.warnings))

    def test_no_reason_is_recorded_for_a_carried_candidate(self) -> None:
        found = make_candidates()[:1]
        response = make_response(found)
        request = shaping.build_request(
            peaks=[(180.93, 40.0)],
            candidates=found,
            spectrum_facts={"peak_count": 1},
            precision_ppm=3.0,
        )
        result = judging.collect(response, found, request.question_candidates)
        self.assertIsNone(result.verdicts[0].reject_reason)


class CompletenessAndQuality(unittest.TestCase):
    def test_an_incomplete_candidate_set_is_called_out(self) -> None:
        found = make_candidates()
        response = make_response(found)
        response.answers[shaping.CANDIDATE_SET_COVERS_ID].noul = 0.97
        request = shaping.build_request(
            peaks=[(180.93, 40.0)],
            candidates=found,
            spectrum_facts={"peak_count": 1},
            precision_ppm=3.0,
        )
        result = judging.collect(response, found, request.question_candidates)
        self.assertTrue(any("plausibly be absent" in warning for warning in result.warnings))

    def test_an_uninformative_spectrum_outranks_the_verdicts(self) -> None:
        found = make_candidates()[:1]
        response = make_response(found)
        response.answers[shaping.DATA_QUALITY_ID].choice = "uninformative"
        request = shaping.build_request(
            peaks=[(180.93, 40.0)],
            candidates=found,
            spectrum_facts={"peak_count": 1},
            precision_ppm=3.0,
        )
        result = judging.collect(response, found, request.question_candidates)
        self.assertFalse(result.usable_for_identification)
        self.assertTrue(result.carried_forward)
        self.assertTrue(
            any("carrying no identification weight" in warning for warning in result.warnings)
        )

    def test_a_missing_answer_is_a_schema_violation_not_a_partial_result(self) -> None:
        found = make_candidates()[:1]
        response = make_response(found)
        request = shaping.build_request(
            peaks=[(180.93, 40.0)],
            candidates=found,
            spectrum_facts={"peak_count": 1},
            precision_ppm=3.0,
        )
        del response.answers[f"{shaping.REJECT_PREFIX}{found[0].candidate_id}"]
        with self.assertRaises(GateError) as caught:
            judging.collect(response, found, request.question_candidates)
        self.assertEqual(caught.exception.code, "SCHEMA_VIOLATION")


class ArchiveAndReport(unittest.TestCase):
    def test_the_archive_carries_the_reject_reason_distribution(self) -> None:
        """The report's §4 histogram is read from this field, so every writer must produce it.

        It went missing on a run's own result file once: the report then printed "no
        rejections" for a run in which every candidate had been rejected. A missing
        histogram raises nothing — the run is `ok` and the report renders — so the field is
        pinned here on both the archive and the mapping the tool layer hands back.
        """

        found = make_candidates()
        response = make_response(found)
        request = shaping.build_request(
            peaks=[(180.93, 40.0), (107.99, 100.0)],
            candidates=found,
            spectrum_facts={"peak_count": 2},
            precision_ppm=3.0,
        )
        for candidate in found:
            response.answers[f"{shaping.REJECT_PREFIX}{candidate.candidate_id}"].noul = 0.95
        result = judging.collect(response, found, request.question_candidates)

        expected = judging.reject_reason_distribution(result.verdicts)
        self.assertTrue(expected, "this fixture is meant to reject every candidate")
        self.assertEqual(result.as_dict()["reject_reason_distribution"], expected)

        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "result.json"
            judging.write_archive(result, path)
            archive = judging.read_archive(path)
        self.assertEqual(archive["reject_reason_distribution"], expected)

        markdown = report.render_report(archive, run_id="gtest", paths={})
        self.assertNotIn("（本run没有拒绝项）", markdown)
        for reason in expected:
            self.assertIn(reason, markdown)

    def test_the_report_keeps_its_section_numbers_without_warnings(self) -> None:
        """Section numbers are the reader's anchor; a number that depends on the data is not one."""

        result = judging.unjudged_result(make_candidates(), GateError("TIMEOUT", "deadline"))
        archive = result.as_dict()
        archive.pop("warnings", None)
        markdown = report.render_report(archive, run_id="gtest", paths={})
        headings = [line.split(".")[0] for line in markdown.splitlines() if line.startswith("## ")]
        self.assertEqual(
            headings, ["## 0", "## 1", "## 2", "## 3", "## 4", "## 5", "## 6", "## 7"]
        )
        self.assertIn("（无）", markdown[markdown.index("## 6."):markdown.index("## 7.")])

    def test_the_snapshot_does_not_repeat_a_field_printed_above_it(self) -> None:
        """`delivery` is stated once, not twice under two different headings."""

        result = judging.unjudged_result(
            make_candidates(),
            GateError("TIMEOUT", "deadline"),
            snapshot={"delivery": "http", "precision_ppm": 3.0},
        )
        result.delivery = "http"
        markdown = report.render_report(result.as_dict(), run_id="gtest", paths={})
        self.assertIn("| delivery（SDK 或 HTTP） | http |", markdown)
        self.assertNotIn("| delivery | http |", markdown)
        # The rest of the snapshot is still listed.
        self.assertIn("precision_ppm", markdown)

    def test_an_archive_written_before_the_field_still_reports_its_rejections(self) -> None:
        """`verdict_report` must not turn an old archive's rejections into "no rejections"."""

        found = make_candidates()
        response = make_response(found)
        request = shaping.build_request(
            peaks=[(180.93, 40.0), (107.99, 100.0)],
            candidates=found,
            spectrum_facts={"peak_count": 2},
            precision_ppm=3.0,
        )
        for candidate in found:
            response.answers[f"{shaping.REJECT_PREFIX}{candidate.candidate_id}"].noul = 0.95
        result = judging.collect(response, found, request.question_candidates)

        archive = result.as_dict()
        del archive["reject_reason_distribution"]
        markdown = report.render_report(archive, run_id="gtest", paths={})
        self.assertNotIn("（本run没有拒绝项）", markdown)
        for reason in judging.reject_reason_distribution(result.verdicts):
            self.assertIn(reason, markdown)

    def test_archive_round_trip(self) -> None:
        found = make_candidates()
        response = make_response(found)
        request = shaping.build_request(
            peaks=[(180.93, 40.0), (107.99, 100.0)],
            candidates=found,
            spectrum_facts={"peak_count": 2},
            precision_ppm=3.0,
        )
        result = judging.collect(
            response, found, request.question_candidates, snapshot={"precision_ppm": 3.0}
        )
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "result.json"
            judging.write_archive(result, path)
            archive = judging.read_archive(path)
        self.assertEqual(archive["model"], "jev-1.13.0")
        self.assertEqual(archive["snapshot"]["precision_ppm"], 3.0)
        self.assertEqual(len(archive["verdicts"]), len(found))

    def test_the_reader_contract_is_always_present(self) -> None:
        found = make_candidates()
        result = judging.unjudged_result(found, GateError("TIMEOUT", "deadline"))
        markdown = report.render_report(
            json.loads(json.dumps(result.as_dict())), run_id="gtest", paths={"result": "x.json"}
        )
        self.assertIn("keep `verdict`, `confidence` and `reject_reason` verbatim", markdown)
        self.assertIn("do not introduce one", markdown)

    def test_an_unjudged_run_is_rendered_as_unjudged(self) -> None:
        found = make_candidates()
        result = judging.unjudged_result(found, GateError("NO_API_KEY", "no key"))
        markdown = report.render_report(
            json.loads(json.dumps(result.as_dict())), run_id="gtest", paths={}
        )
        self.assertIn("unjudged", markdown)
        self.assertIn("没有被判定", markdown)

    def test_the_report_states_the_ordering_rule(self) -> None:
        found = make_candidates()
        response = make_response(found)
        request = shaping.build_request(
            peaks=[(180.93, 40.0)],
            candidates=found,
            spectrum_facts={"peak_count": 1},
            precision_ppm=3.0,
        )
        result = judging.collect(response, found, request.question_candidates)
        markdown = report.render_report(
            json.loads(json.dumps(result.as_dict())), run_id="gtest", paths={}
        )
        self.assertIn("不是**按 confidence", markdown)

    def test_the_summary_is_bounded(self) -> None:
        found = make_candidates()
        response = make_response(found)
        request = shaping.build_request(
            peaks=[(180.93, 40.0)],
            candidates=found,
            spectrum_facts={"peak_count": 1},
            precision_ppm=3.0,
        )
        result = judging.collect(response, found, request.question_candidates)
        summary = report.render_summary(result, limit=1)
        self.assertIn("more row(s) in the report", summary)
        self.assertEqual(summary.count("cand_00"), 1)

    def test_conclusions_keep_the_fields_that_must_survive(self) -> None:
        found = make_candidates()[:1]
        response = make_response(found)
        request = shaping.build_request(
            peaks=[(180.93, 40.0)],
            candidates=found,
            spectrum_facts={"peak_count": 1},
            precision_ppm=3.0,
        )
        result = judging.collect(response, found, request.question_candidates)
        statements = list(report.summarize_conclusions(result))
        self.assertIn("verdict=carry_forward", statements[0])
        self.assertIn("reject_reason=None", statements[0])


class UndeterminedAnswers(unittest.TestCase):
    """When an answer is not really an answer, the result has to say so.

    Two separate cases, and both are about measured behaviour rather than taste: a binary answer
    near 0.5 from a backend whose outputs carry no signal, and a backend that declares it truncated
    the prompt the answer was computed from.
    """

    def test_a_near_tie_is_not_reported_as_a_determined_verdict(self) -> None:
        found = make_candidates()[:1]
        response = make_response(found)
        request = shaping.build_request(
            peaks=[(180.93, 40.0)],
            candidates=found,
            spectrum_facts={"peak_count": 1},
            precision_ppm=3.0,
        )
        # 0.55/0.45: above the mapping threshold (0.5), below the determination threshold (0.6).
        # A backend answering ~0.5 for every question lands here, and calling that "reject,
        # confidence 0.55" is a coin-flip presented as a decision.
        response.answers[f"{shaping.REJECT_PREFIX}{found[0].candidate_id}"].noul = 0.55
        verdict = judging.collect(response, found, request.question_candidates).verdicts[0]

        self.assertEqual(verdict.verdict, shaping.VERDICT_REJECT)
        self.assertTrue(verdict.undetermined_verdict)

    def test_a_clear_majority_is_reported_as_determined(self) -> None:
        found = make_candidates()[:1]
        response = make_response(found)
        request = shaping.build_request(
            peaks=[(180.93, 40.0)],
            candidates=found,
            spectrum_facts={"peak_count": 1},
            precision_ppm=3.0,
        )
        response.answers[f"{shaping.REJECT_PREFIX}{found[0].candidate_id}"].noul = 0.8
        verdict = judging.collect(response, found, request.question_candidates).verdicts[0]

        self.assertEqual(verdict.verdict, shaping.VERDICT_REJECT)
        self.assertFalse(verdict.undetermined_verdict)

    def test_a_flat_data_quality_answer_is_flagged_in_the_archive_and_the_report(self) -> None:
        found = make_candidates()[:1]
        response = make_response(found)
        request = shaping.build_request(
            peaks=[(180.93, 40.0)],
            candidates=found,
            spectrum_facts={"peak_count": 1},
            precision_ppm=3.0,
        )
        quality = response.answers[shaping.DATA_QUALITY_ID]
        quality.choice = "informative"
        quality.probabilities = {
            "informative": 0.3123,
            "marginal": 0.2563,
            "uninformative": 0.2193,
            "insufficient_data": 0.2121,
        }
        result = judging.collect(response, found, request.question_candidates)

        self.assertTrue(result.data_quality_undetermined)
        self.assertTrue(any("data-quality question was underdetermined" in w for w in result.warnings))
        archived = result.as_dict()
        self.assertTrue(archived["data_quality_undetermined"])
        markdown = report.render_report(archived, run_id="g1", paths={})
        self.assertIn("undetermined", markdown)

    def test_a_declared_truncation_marks_every_verdict_undetermined(self) -> None:
        found = make_candidates()[:2]
        response = make_response(found)
        response.provider_truncation = {
            "truncated": True,
            "state_tokens": 821,
            "state_tokens_dropped": 422,
            "truncated_questions": ["a", "b"],
        }
        request = shaping.build_request(
            peaks=[(180.93, 40.0)],
            candidates=found,
            spectrum_facts={"peak_count": 1},
            precision_ppm=3.0,
        )
        result = judging.collect(response, found, request.question_candidates)

        for verdict in result.verdicts:
            self.assertTrue(verdict.provider_truncated)
            self.assertTrue(verdict.undetermined_verdict)
        # The verdict itself is untouched: the answer arrived, the archive keeps it verbatim.
        self.assertEqual(result.verdicts[0].verdict, shaping.VERDICT_CARRY_FORWARD)
        archived = result.as_dict()
        self.assertTrue(archived["verdicts"][0]["provider_truncated"])
        self.assertTrue(any("truncated its own input" in w for w in result.warnings))


if __name__ == "__main__":
    unittest.main()
