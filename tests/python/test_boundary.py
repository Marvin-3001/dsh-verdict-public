"""Tests for the boundary discipline: the declaration in the state, and the checker over it.

Two halves, and they are useless apart. The **declaration** is what the state says about what
each reading rests on; the **checker** is what reads it back and decides. Without the checker the
declaration is a convention nothing enforces; without the declaration the checker's most
important rule could only ever answer "unable to verify".

The negative cases here are **mutations of a state the real code produced**, not hand-written
JSON. A fixture written by hand drifts from the format it imitates, and then the rule it was
meant to exercise passes for the wrong reason.
"""

from __future__ import annotations

import copy
import io
import json
import pathlib
import tempfile
import unittest
from unittest import mock

from gate_core import boundary, candidates, chemistry, shaping
from gate_core import spectrum as spectrum_module

#: Enough peaks, all above the anchor's height, that a 20-peak reduction cannot contain the
#: anchor. The anchor is 2% of the base peak, which is well above the 1% floor that makes the
#: isotope reading available - so this is the case where the evidence exists and the quoted
#: peak list does not show it.
DENSE_PEAKS = 25


def make_candidates(
    precursor: float, stats: dict | None = None
) -> list[candidates.Candidate]:
    found = candidates.enumerate_candidates(
        precursor, 3.0, adducts=["[M+H]+"], stats=stats
    )
    observed = {"m_plus_1": 0.02, "m_plus_2": 0.09}
    for candidate in found:
        candidate.isotope_observed = observed
    return found


def dense_scan(precursor: float) -> spectrum_module.Spectrum:
    """A spectrum whose isotope anchor cannot survive a 20-peak reduction."""

    mz = [100.0]
    intensity = [1000.0]
    for index in range(DENSE_PEAKS):
        mz.append(50.0 + index)
        intensity.append(500.0 - index)
    mz.append(precursor)
    intensity.append(20.0)
    return spectrum_module.Spectrum(
        mz=mz, intensity=intensity, precursor_mz=precursor, ms_level=1
    )


def dense_request(precursor: float, max_peaks: int = 20) -> shaping.ShapedRequest:
    scan = dense_scan(precursor)
    evidence = scan.evidence_availability(precision_ppm=3.0, precursor_mz=precursor)
    anchor = spectrum_module.strongest_peak_near(
        scan.peaks, precursor, spectrum_module.Spectrum.PEAK_MATCH_TOLERANCE
    )
    stats: dict = {}
    found = make_candidates(precursor, stats=stats)
    return shaping.build_request(
        peaks=scan.peaks,
        candidates=found,
        spectrum_facts=scan.facts(evidence),
        precision_ppm=3.0,
        max_peaks=max_peaks,
        anchor=shaping.EvidenceAnchor(precursor_mz=precursor, isotope_peak=anchor),
        derivation=candidates.derivation_record(stats, precursor=precursor, candidates=found),
    )


def precursor_of_c5h2cl3n() -> float:
    return chemistry.monoisotopic_mass("C5H2Cl3N") + chemistry.PROTON_MASS


def dependency_block(request: shaping.ShapedRequest) -> dict:
    return request.state["spectrum"][shaping.EVIDENCE_DEPENDENCIES_KEY]


#: What R5 says when the declaration cannot be checked because nothing was measurable. The
#: checker prints this to the reader, so the test asserts on the wording a reader would see.
NO_EVIDENCE_DETAIL = "no evidence axis is available"


def no_precursor_request(precursor: float) -> shaping.ShapedRequest:
    """A real state that measured nothing: a peak list with no precursor recorded.

    Built through the same producer as every other state here, so the declaration it carries
    is the one the code writes - not a hand-made block that could pass for the wrong reason.
    This is the ordinary EI / peak-CSV-without-precursor run: the mass axis has no reference
    mass, the isotope axis cannot identify M+0, and fragmentation is not computed at all.
    """

    scan = spectrum_module.Spectrum(
        mz=[100.0, 50.0, 51.0, 52.0],
        intensity=[1000.0, 500.0, 400.0, 300.0],
        precursor_mz=None,
        ms_level=1,
    )
    evidence = scan.evidence_availability(precision_ppm=None, precursor_mz=None)
    stats: dict = {}
    found = make_candidates(precursor, stats=stats)
    return shaping.build_request(
        peaks=scan.peaks,
        candidates=found,
        spectrum_facts=scan.facts(evidence),
        precision_ppm=None,
        max_peaks=20,
        derivation=candidates.derivation_record(stats, precursor=precursor, candidates=found),
    )


class Declaration(unittest.TestCase):
    """What the state says about what its readings rest on."""

    def test_every_available_axis_declares_what_it_measured_from(self) -> None:
        request = dense_request(precursor_of_c5h2cl3n())
        block = dependency_block(request)
        available = {
            kind
            for kind, entry in request.state["spectrum"]["evidence_available"].items()
            if entry["status"] == "available"
        }
        self.assertTrue(available)
        for kind in available:
            self.assertIn(kind, block)
            self.assertIsInstance(block[kind]["raw_ref"], str)
            self.assertTrue(block[kind]["raw_ref"].strip())

    def test_an_axis_that_is_not_available_mirrors_its_status(self) -> None:
        request = dense_request(precursor_of_c5h2cl3n())
        block = dependency_block(request)
        for kind, entry in request.state["spectrum"]["evidence_available"].items():
            if entry["status"] != "available":
                self.assertEqual(block[kind], {"status": entry["status"]})

    def test_the_mass_axis_names_the_precursor_it_was_computed_against(self) -> None:
        precursor = precursor_of_c5h2cl3n()
        request = dense_request(precursor)
        mass = dependency_block(request)["mass"]
        self.assertIn(f"{precursor:.4f}", mass["raw_ref"])
        self.assertTrue(mass["in_reduced_view"])

    def test_a_peak_csv_with_no_recorded_precursor_needs_no_caveat(self) -> None:
        """The ordinary path: the caller supplies precursorMz and the file records none.

        A caveat here would land on most runs, and a warning that fires on the ordinary case is
        one nobody reads - the same reasoning that made R1 skip a field whose axis is unavailable.
        """

        mass = self.build_with_precursor(None)["mass"]
        self.assertTrue(mass["in_reduced_view"])
        self.assertNotIn("caveat", mass)

    def test_a_precursor_that_contradicts_the_recorded_one_is_declared(self) -> None:
        precursor = precursor_of_c5h2cl3n()
        mass = self.build_with_precursor(precursor + 0.5)["mass"]
        self.assertFalse(mass["in_reduced_view"])
        self.assertIn("caveat", mass)
        self.assertIn(f"{precursor:.4f}", mass["caveat"])

    def build_with_precursor(self, recorded: float | None) -> dict:
        """A state whose spectrum records ``recorded`` while the evidence used another m/z."""

        precursor = precursor_of_c5h2cl3n()
        scan = dense_scan(precursor)
        scan.precursor_mz = recorded
        evidence = scan.evidence_availability(precision_ppm=3.0, precursor_mz=precursor)
        anchor = spectrum_module.strongest_peak_near(
            scan.peaks, precursor, spectrum_module.Spectrum.PEAK_MATCH_TOLERANCE
        )
        state = shaping.build_state(
            peaks=scan.peaks,
            max_peaks=20,
            spectrum_facts=scan.facts(evidence),
            precision_ppm=3.0,
            adduct_hypotheses=["[M+H]+"],
            candidate_list=make_candidates(precursor),
            anchor=shaping.EvidenceAnchor(precursor_mz=precursor, isotope_peak=anchor),
        )
        return state["spectrum"][shaping.EVIDENCE_DEPENDENCIES_KEY]

    def test_the_isotope_axis_admits_the_anchor_was_not_shown(self) -> None:
        """The defect this whole change exists for: the reading is cited, the peak is not."""

        precursor = precursor_of_c5h2cl3n()
        request = dense_request(precursor)
        isotope = dependency_block(request)["isotope"]
        self.assertFalse(isotope["in_reduced_view"])
        self.assertIn("caveat", isotope)
        self.assertIn(f"{precursor:.4f}", isotope["caveat"])
        self.assertAlmostEqual(isotope["anchor_intensity_percent"], 2.0, places=3)

    def test_an_anchor_that_survives_the_reduction_needs_no_caveat(self) -> None:
        precursor = precursor_of_c5h2cl3n()
        request = dense_request(precursor, max_peaks=60)
        isotope = dependency_block(request)["isotope"]
        self.assertTrue(isotope["in_reduced_view"])
        self.assertNotIn("caveat", isotope)

    def test_the_linearity_axis_is_declared_unavailable(self) -> None:
        """Not measured, and said so: an omitted axis reads exactly like a checked-and-fine one."""

        request = dense_request(precursor_of_c5h2cl3n())
        linearity = request.state["spectrum"]["evidence_available"]["linearity"]
        self.assertEqual(linearity["status"], "not_available")
        self.assertIn("linear range", linearity["reason"])
        self.assertEqual(dependency_block(request)["linearity"], {"status": "not_available"})

    def test_the_isotope_declaration_carries_the_anchor_counts(self) -> None:
        """A share of the base peak cannot say whether the anchor sat near the detector's ceiling."""

        precursor = precursor_of_c5h2cl3n()
        scan = dense_scan(precursor)
        anchor = spectrum_module.strongest_peak_near(
            scan.peaks, precursor, spectrum_module.Spectrum.PEAK_MATCH_TOLERANCE
        )
        isotope = dependency_block(dense_request(precursor))["isotope"]
        self.assertIsNotNone(anchor)
        self.assertAlmostEqual(isotope["anchor_intensity_counts"], anchor[1], places=3)

    def test_an_available_axis_with_no_anchor_is_not_silently_omitted(self) -> None:
        """A missing declaration and an unmeasurable axis must not look the same."""

        precursor = precursor_of_c5h2cl3n()
        scan = dense_scan(precursor)
        evidence = scan.evidence_availability(precision_ppm=3.0, precursor_mz=precursor)
        state = shaping.build_state(
            peaks=scan.peaks,
            max_peaks=20,
            spectrum_facts=scan.facts(evidence),
            precision_ppm=3.0,
            adduct_hypotheses=["[M+H]+"],
            candidate_list=make_candidates(precursor),
        )
        isotope = state["spectrum"][shaping.EVIDENCE_DEPENDENCIES_KEY]["isotope"]
        self.assertIsNone(isotope["raw_ref"])
        self.assertIn("caveat", isotope)


class Checker(unittest.TestCase):
    """The rules, on a state the real code produced and on mutations of it."""

    def setUp(self) -> None:
        self.request = dense_request(precursor_of_c5h2cl3n())
        self.state = self.request.state
        self.questions = self.request.questions

    def check(self, state: dict | None = None, **kwargs) -> boundary.Report:
        return boundary.check(
            copy.deepcopy(state if state is not None else self.state),
            questions=kwargs.pop("questions", copy.deepcopy(self.questions)),
            **kwargs,
        )

    def rules(self, report: boundary.Report, rule: str) -> list[boundary.Finding]:
        return [finding for finding in report.findings if finding.rule == rule]

    def test_the_real_state_passes_every_rule(self) -> None:
        """With every input the rules need, nothing is left unverifiable."""

        report = self.check(snapshot={"candidate_count": len(self.state["candidate_set"])})
        self.assertEqual(report.verdict, boundary.VERDICT_PASS, boundary.render(report))
        self.assertEqual(report.counted()[boundary.VERDICT_FAIL], 0)
        self.assertEqual(report.counted()[boundary.VERDICT_WARN], 0)

    def test_a_fourth_axis_that_was_not_measured_is_not_a_violation(self) -> None:
        """A declared gap is a status, not a finding: R6 reports it without failing the run."""

        report = self.check(snapshot={"candidate_count": len(self.state["candidate_set"])})
        linearity = [
            finding
            for finding in self.rules(report, "R6_evidence_status")
            if finding.subject == "linearity"
        ]
        self.assertTrue(linearity, "R6 must say something about every axis")
        self.assertEqual(linearity[0].verdict, boundary.VERDICT_PASS)
        self.assertIn("not_available", linearity[0].detail)

    def test_a_state_without_the_declaration_is_unverifiable_not_passing(self) -> None:
        """A pre-declaration archive. Calling this a failure would invent an intent it lacks."""

        del self.state["spectrum"][shaping.EVIDENCE_DEPENDENCIES_KEY]
        report = self.check()
        self.assertEqual(report.verdict, boundary.VERDICT_WARN)
        self.assertEqual(self.rules(report, "R5_dependency_closure")[0].verdict, boundary.VERDICT_WARN)

    def test_a_run_that_measured_nothing_says_so_instead_of_staying_silent(self) -> None:
        """No available axis: one warning, not no output.

        The declaration is intact and mirrors every axis, so there is nothing to fail. Reporting
        nothing at all was what this rule used to do here, and it made this run's table shorter
        than a run that did compute evidence and declared it - that is, the run with no evidence
        looked like the cleaner one. R5 is the rule that says how many readings a judgement rests
        on, so "none" is a thing it has to say.
        """

        request = no_precursor_request(precursor_of_c5h2cl3n())
        statuses = {
            entry["status"] for entry in request.state["spectrum"]["evidence_available"].values()
        }
        self.assertNotIn("available", statuses, "this fixture must measure nothing")
        self.assertEqual(
            set(request.state["spectrum"][shaping.EVIDENCE_DEPENDENCIES_KEY]),
            set(request.state["spectrum"]["evidence_available"]),
            "the declaration still mirrors every axis; only its subject is missing",
        )

        findings = boundary.check_dependency_closure(copy.deepcopy(request.state))
        self.assertEqual(len(findings), 1, [finding.detail for finding in findings])
        self.assertEqual(findings[0].rule, "R5_dependency_closure")
        self.assertEqual(findings[0].verdict, boundary.VERDICT_WARN)
        self.assertEqual(findings[0].subject, "evidence_dependencies")
        self.assertIn(NO_EVIDENCE_DETAIL, findings[0].detail)

        # And through the whole checker: R5 is present, and it is not silent.
        report = self.check(copy.deepcopy(request.state), questions=None)
        r5 = self.rules(report, "R5_dependency_closure")
        self.assertEqual([finding.verdict for finding in r5], [boundary.VERDICT_WARN])
        self.assertIn(NO_EVIDENCE_DETAIL, r5[0].detail)

    def test_the_new_branch_does_not_fire_while_an_axis_is_available(self) -> None:
        """The regression guard: a state with a usable axis keeps the per-axis findings.

        The real state's two available axes are declared, and both items are accounted for: one
        is quoted, the other is not and the state says so. That is four passes today; what this
        test is about is that they are still there and that the "nothing was measurable" warning
        is not among them.
        """

        report = self.check(snapshot={"candidate_count": len(self.state["candidate_set"])})
        self.assertEqual(report.verdict, boundary.VERDICT_PASS, boundary.render(report))
        r5 = self.rules(report, "R5_dependency_closure")
        self.assertEqual(len(r5), 4, boundary.render(report))
        self.assertTrue(all(finding.verdict == boundary.VERDICT_PASS for finding in r5))
        self.assertFalse(any(NO_EVIDENCE_DETAIL in finding.detail for finding in r5))
        subjects = {finding.subject for finding in r5}
        self.assertEqual(subjects, {"mass", "isotope"})

    def test_a_missing_axis_declaration_is_a_violation(self) -> None:
        del self.state["spectrum"][shaping.EVIDENCE_DEPENDENCIES_KEY]["isotope"]
        report = self.check()
        self.assertEqual(report.verdict, boundary.VERDICT_FAIL)
        failed = [
            finding
            for finding in self.rules(report, "R5_dependency_closure")
            if finding.verdict == boundary.VERDICT_FAIL
        ]
        self.assertEqual(len(failed), 1)
        self.assertIn("isotope", failed[0].detail)

    def test_a_hidden_gap_is_a_violation(self) -> None:
        """The exact defect: the anchor is not shown and the state does not say so."""

        isotope = self.state["spectrum"][shaping.EVIDENCE_DEPENDENCIES_KEY]["isotope"]
        isotope.pop("caveat")
        report = self.check()
        self.assertEqual(report.verdict, boundary.VERDICT_FAIL)
        self.assertTrue(
            any(
                "does not say so" in finding.detail
                for finding in self.rules(report, "R5_dependency_closure")
            )
        )

    def test_an_unnamed_dependency_is_a_violation(self) -> None:
        self.state["spectrum"][shaping.EVIDENCE_DEPENDENCIES_KEY]["isotope"]["raw_ref"] = None
        report = self.check()
        self.assertEqual(report.verdict, boundary.VERDICT_FAIL)

    def test_a_count_that_disagrees_with_the_peak_list_is_a_violation(self) -> None:
        self.state["spectrum"]["peaks_shown"] = 3
        report = self.check()
        self.assertEqual(report.verdict, boundary.VERDICT_FAIL)
        self.assertTrue(
            any(
                "does not match" in finding.detail
                for finding in self.rules(report, "R3_reduction_consistent")
            )
        )

    def test_a_question_naming_a_field_the_state_lacks_is_a_violation(self) -> None:
        for entry in self.state["candidate_set"]:
            entry.pop("isotope_theory", None)
        report = self.check()
        self.assertEqual(report.verdict, boundary.VERDICT_FAIL)
        failed = [
            finding
            for finding in self.rules(report, "R1_question_fields_present")
            if finding.verdict == boundary.VERDICT_FAIL
        ]
        self.assertTrue(failed)
        self.assertIn("isotope_theory", failed[0].detail)

    def test_an_unknown_evidence_status_is_a_violation(self) -> None:
        self.state["spectrum"]["evidence_available"]["mass"]["status"] = "probably"
        report = self.check()
        self.assertEqual(report.verdict, boundary.VERDICT_FAIL)

    def test_a_field_gated_on_an_unavailable_axis_is_not_a_finding(self) -> None:
        """Every rejection question names the mass error, including when none exists.

        Found by running this checker over the archive on this machine: an EI run whose
        acquisition records no precursor has no mass error at all, and the rejection question
        still reads "weigh only what the state contains: the computed mass error ...". Failing
        that archive would be a false positive, and a checker that fails the ordinary case is a
        checker that gets switched off.
        """

        self.state["spectrum"]["evidence_available"]["mass"] = {
            "status": "not_available",
            "reason": "no precursor m/z was supplied or recorded",
        }
        for entry in self.state["candidate_set"]:
            entry.pop("mass_error_ppm", None)
        report = self.check(snapshot={"candidate_count": len(self.state["candidate_set"])})
        self.assertEqual(
            [finding for finding in report.findings if finding.subject == "mass error"], []
        )
        self.assertEqual(report.verdict, boundary.VERDICT_PASS, boundary.render(report))

    def test_the_same_field_missing_while_the_axis_is_available_is_a_violation(self) -> None:
        for entry in self.state["candidate_set"]:
            entry.pop("mass_error_ppm", None)
        report = self.check()
        self.assertEqual(report.verdict, boundary.VERDICT_FAIL)
        self.assertTrue(
            any(
                finding.subject == "mass error" and finding.verdict == boundary.VERDICT_FAIL
                for finding in report.findings
            )
        )

    def test_missing_questions_are_unverifiable_rather_than_passing(self) -> None:
        report = self.check(questions=None)
        self.assertEqual(report.verdict, boundary.VERDICT_WARN)
        self.assertEqual(
            self.rules(report, "R1_question_fields_present")[0].verdict, boundary.VERDICT_WARN
        )

    def test_a_hidden_truncation_is_a_violation_and_a_declared_one_is_not(self) -> None:
        """A run that fits in one request: any shortfall against the snapshot is a truncation."""

        snapshot = {
            "candidate_count": len(self.state["candidate_set"]) + 4,
            "max_candidates_per_request": 40,
        }
        report = self.check(snapshot=snapshot)
        self.assertEqual(report.verdict, boundary.VERDICT_FAIL)
        self.state["candidate_set_truncation"] = {"dropped": 4}
        report = self.check(snapshot=snapshot)
        self.assertEqual(report.verdict, boundary.VERDICT_PASS, boundary.render(report))

    def test_a_sliced_run_is_not_a_hidden_truncation(self) -> None:
        """A run split over several requests is not a truncated candidate set.

        The snapshot counts the whole run's candidates while a slice's state carries only that
        slice's share. Comparing the two directly reports **every multi-slice run** as a
        violation; the per-request ceiling is what tells the two apart.
        """

        self.state["candidate_set"] = self.state["candidate_set"][:10]
        report = self.check(
            snapshot={"candidate_count": 40, "max_candidates_per_request": 10}
        )
        self.assertEqual(report.verdict, boundary.VERDICT_PASS, boundary.render(report))
        self.assertEqual(
            self.rules(report, "R4_candidate_truncation_declared")[0].verdict,
            boundary.VERDICT_PASS,
        )

    def test_a_slice_that_lost_candidates_is_a_violation(self) -> None:
        self.state["candidate_set"] = self.state["candidate_set"][:8]
        report = self.check(
            snapshot={"candidate_count": 40, "max_candidates_per_request": 10}
        )
        self.assertEqual(report.verdict, boundary.VERDICT_FAIL)

    def _r4(self, total: int, per: int, kept: int) -> boundary.Finding:
        self.state["candidate_set"] = self.state["candidate_set"][:kept]
        report = self.check(
            snapshot={"candidate_count": total, "max_candidates_per_request": per}
        )
        return self.rules(report, "R4_candidate_truncation_declared")[0]

    def test_a_short_last_slice_is_not_a_truncation(self) -> None:
        """19 = 10 + 9: the second slice is short by construction, not by truncation."""

        finding = self._r4(19, 10, 9)
        self.assertEqual(finding.verdict, boundary.VERDICT_PASS, finding.detail)

    def test_a_single_candidate_last_slice_is_not_a_truncation(self) -> None:
        """31 = 10 + 10 + 10 + 1."""

        finding = self._r4(31, 10, 1)
        self.assertEqual(finding.verdict, boundary.VERDICT_PASS, finding.detail)

    def test_a_five_candidate_last_slice_is_not_a_truncation(self) -> None:
        """25 = 10 + 10 + 5."""

        finding = self._r4(25, 10, 5)
        self.assertEqual(finding.verdict, boundary.VERDICT_PASS, finding.detail)

    def test_a_short_last_slice_that_lost_one_more_is_a_violation(self) -> None:
        """19 = 10 + 9, but this state carries 8: one candidate is missing and undeclared."""

        finding = self._r4(19, 10, 8)
        self.assertEqual(finding.verdict, boundary.VERDICT_FAIL, finding.detail)

    def test_a_full_slice_is_unchanged(self) -> None:
        """40 = 10 + 10 + 10 + 10: the regression this fix must not disturb."""

        finding = self._r4(40, 10, 10)
        self.assertEqual(finding.verdict, boundary.VERDICT_PASS, finding.detail)

    def test_without_a_request_ceiling_a_shortfall_is_unverifiable(self) -> None:
        self.state["candidate_set"] = self.state["candidate_set"][:10]
        report = self.check(snapshot={"candidate_count": 40})
        self.assertEqual(
            self.rules(report, "R4_candidate_truncation_declared")[0].verdict,
            boundary.VERDICT_WARN,
        )

    def test_an_absent_evidence_map_is_unverifiable_not_a_violation(self) -> None:
        """Absent is not violated: a state older than the field can only be doubted."""

        del self.state["spectrum"]["evidence_available"]
        report = self.check()
        self.assertEqual(report.verdict, boundary.VERDICT_WARN)
        status = self.rules(report, "R6_evidence_status")
        self.assertEqual([finding.verdict for finding in status], [boundary.VERDICT_WARN])

    def test_an_absent_peak_count_is_unverifiable_not_a_violation(self) -> None:
        del self.state["spectrum"]["peaks_shown"]
        report = self.check()
        self.assertEqual(report.verdict, boundary.VERDICT_WARN)
        self.assertTrue(
            any(
                finding.verdict == boundary.VERDICT_WARN
                for finding in self.rules(report, "R3_reduction_consistent")
            )
        )

    def test_no_snapshot_leaves_truncation_unverifiable(self) -> None:
        """An unverifiable rule keeps the report out of ``pass`` - that is the whole point."""

        report = self.check()
        finding = self.rules(report, "R4_candidate_truncation_declared")[0]
        self.assertEqual(finding.verdict, boundary.VERDICT_WARN)
        self.assertEqual(report.verdict, boundary.VERDICT_WARN)
        self.assertNotEqual(report.verdict, boundary.VERDICT_PASS)

    def test_an_unverifiable_rule_does_not_mask_a_violation(self) -> None:
        self.state["spectrum"]["peaks_shown"] = 3
        report = self.check()
        self.assertEqual(report.verdict, boundary.VERDICT_FAIL)


class CommandLine(unittest.TestCase):
    """The exit code is the contract: 1 when something is violated, 0 otherwise."""

    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = pathlib.Path(self.directory.name)
        (self.root / "states").mkdir()
        (self.root / "questions").mkdir()
        request = dense_request(precursor_of_c5h2cl3n())
        self.state_path = self.root / "states" / "g20260101-000000-p1.state.json"
        self.state_path.write_text(json.dumps(request.state), encoding="utf-8")
        (
            self.root / "questions" / "g20260101-000000-p1.questions.json"
        ).write_text(json.dumps(request.questions), encoding="utf-8")

    def test_an_archive_root_is_checked_and_a_clean_state_exits_zero(self) -> None:
        self.assertEqual(boundary.main([str(self.root)]), 0)

    def test_a_violated_state_exits_one(self) -> None:
        payload = json.loads(self.state_path.read_text(encoding="utf-8"))
        payload["spectrum"]["peaks_shown"] = 1
        self.state_path.write_text(json.dumps(payload), encoding="utf-8")
        self.assertEqual(boundary.main([str(self.root)]), 1)

    def test_a_single_state_file_is_accepted(self) -> None:
        self.assertEqual(boundary.main([str(self.state_path), "--quiet"]), 0)

    def test_a_missing_path_is_reported_rather_than_crashing(self) -> None:
        """A typo must read as a typo: a traceback is indistinguishable from a broken state."""

        missing = self.root / "nope.json"
        self.assertEqual(boundary.main([str(missing)]), 2)

    def test_an_archive_root_with_no_states_is_reported(self) -> None:
        empty = self.root / "empty"
        (empty / "states").mkdir(parents=True)
        self.assertEqual(boundary.main([str(empty)]), 2)

    def test_a_state_file_that_is_not_json_object_is_reported(self) -> None:
        broken = self.root / "states" / "broken.state.json"
        broken.write_text("[1, 2, 3]", encoding="utf-8")
        self.assertEqual(boundary.main([str(broken)]), 2)

    def test_a_tool_payload_on_stdin_is_checked(self) -> None:
        """A `verdict_preview` preview writes no files, so stdin is how it gets checked."""

        request = dense_request(precursor_of_c5h2cl3n())
        payload = {
            "ok": True,
            "state": request.state,
            "questions": request.questions,
            "budget": request.budget(),
        }
        with mock.patch("sys.stdin", io.StringIO(json.dumps(payload))):
            self.assertEqual(boundary.main(["--stdin", "--quiet"]), 0)

    def test_a_violated_payload_on_stdin_exits_one(self) -> None:
        request = dense_request(precursor_of_c5h2cl3n())
        del request.state["spectrum"][shaping.EVIDENCE_DEPENDENCIES_KEY]["isotope"]
        payload = {"state": request.state, "questions": request.questions}
        with mock.patch("sys.stdin", io.StringIO(json.dumps(payload))):
            self.assertEqual(boundary.main(["--stdin", "--quiet"]), 1)

    def test_neither_a_path_nor_stdin_is_refused(self) -> None:
        with self.assertRaises(SystemExit) as caught:
            boundary.main([])
        self.assertEqual(caught.exception.code, 2)

    def test_the_worker_envelope_is_unwrapped(self) -> None:
        """Piping the worker straight in is legitimate; its envelope is one level deeper."""

        request = dense_request(precursor_of_c5h2cl3n())
        envelope = {
            "id": 1,
            "ok": True,
            "value": {"ok": True, "state": request.state, "questions": request.questions},
        }
        with mock.patch("sys.stdin", io.StringIO(json.dumps(envelope))):
            self.assertEqual(boundary.main(["--stdin", "--quiet"]), 0)

    def test_a_failed_envelope_is_refused_rather_than_judged(self) -> None:
        """Judging an error object as a state would blame the wrong file."""

        envelope = {"id": 1, "ok": False, "error": {"code": "BAD_CONFIG", "message": "no source"}}
        with mock.patch("sys.stdin", io.StringIO(json.dumps(envelope))):
            self.assertEqual(boundary.main(["--stdin"]), 2)


class CandidateProvenance(unittest.TestCase):
    """R7: an enumerated candidate set must say what the enumeration searched and removed.

    The rule exists because the set is a filtered view of a mass window, and a list of
    survivors reads like the whole window. A missing block is unverifiable (the state predates
    the block); a block that contradicts the set is a violation.
    """

    def setUp(self) -> None:
        self.request = dense_request(precursor_of_c5h2cl3n())

    def provenance(self, state: dict | None = None) -> list[boundary.Finding]:
        return boundary.check_candidate_provenance(
            copy.deepcopy(state if state is not None else self.request.state)
        )

    def test_the_producer_satisfies_its_own_rule(self) -> None:
        findings = self.provenance()
        self.assertTrue(findings, "R7 must say something about an enumerated set")
        self.assertEqual({finding.verdict for finding in findings}, {boundary.VERDICT_PASS})

    def test_a_state_written_before_the_block_is_unverifiable_not_a_violation(self) -> None:
        state = copy.deepcopy(self.request.state)
        del state["candidate_set_derivation"]
        findings = self.provenance(state)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].verdict, boundary.VERDICT_WARN)

    def test_a_set_larger_than_the_declared_source_is_a_violation(self) -> None:
        state = copy.deepcopy(self.request.state)
        state["candidate_set_derivation"]["candidates_from_source"] = 0
        verdicts = {finding.subject: finding.verdict for finding in self.provenance(state)}
        self.assertEqual(verdicts["candidates_from_source"], boundary.VERDICT_FAIL)

    def test_a_window_smaller_than_the_set_is_a_violation(self) -> None:
        state = copy.deepcopy(self.request.state)
        derivation = state["candidate_set_derivation"]
        derivation["compositions_within_window"] = max(derivation["candidates_from_source"] - 1, 0)
        verdicts = {finding.subject: finding.verdict for finding in self.provenance(state)}
        self.assertEqual(verdicts["compositions_within_window"], boundary.VERDICT_FAIL)

    def test_a_derivation_without_the_searched_ranges_is_a_violation(self) -> None:
        state = copy.deepcopy(self.request.state)
        del state["candidate_set_derivation"]["element_bounds"]
        del state["candidate_set_derivation"]["rdbe_window"]
        verdicts = {finding.subject: finding.verdict for finding in self.provenance(state)}
        self.assertEqual(verdicts["element_bounds"], boundary.VERDICT_FAIL)
        self.assertEqual(verdicts["rdbe_window"], boundary.VERDICT_FAIL)

    def test_a_hit_table_state_has_nothing_to_check(self) -> None:
        """No enumeration ran, so there is no claim — silence is not a pass here."""

        state = copy.deepcopy(self.request.state)
        for entry in state["candidate_set"]:
            entry["source"] = "nist_hit"
        del state["candidate_set_derivation"]
        self.assertEqual(self.provenance(state), [])


if __name__ == "__main__":
    unittest.main()
