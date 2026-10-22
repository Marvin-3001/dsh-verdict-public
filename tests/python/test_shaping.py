"""Tests for the request shape: state, questions, ids and the budget guard.

What is asserted here is the part of the design a reader cannot see from a verdict: that
every number in the state was computed by code, that every choice offers a way to say
"cannot tell", and that a request which would not fit is refused rather than silently
reshaped.
"""

from __future__ import annotations

import json
import unittest

from gate_core import candidates, chemistry, shaping
from gate_core.errors import GateError


def make_candidates() -> list[candidates.Candidate]:
    neutral = chemistry.monoisotopic_mass("C5H2Cl3N")
    precursor = neutral + chemistry.PROTON_MASS
    found = candidates.enumerate_candidates(precursor, 3.0, adducts=["[M+H]+"])
    observed = {"m_plus_1": 0.02, "m_plus_2": 0.09}
    for candidate in found:
        candidate.isotope_observed = observed
    return found


PEAKS = [(180.93, 40.0), (182.93, 39.0), (184.93, 13.0), (107.99, 100.0), (74.02, 60.0)]


class StateConstruction(unittest.TestCase):
    def test_the_candidate_derivation_reaches_the_state(self) -> None:
        """The completeness question needs the filters, not just the survivors."""

        derivation = {
            "source": candidates.SOURCE_ENUMERATED,
            "compositions_within_window": 108,
            "candidates_from_source": 19,
        }
        request = shaping.build_request(
            peaks=PEAKS,
            candidates=make_candidates(),
            spectrum_facts={"peak_count": len(PEAKS)},
            precision_ppm=3.0,
            max_peaks=3,
            derivation=derivation,
        )
        self.assertEqual(request.state["candidate_set_derivation"], derivation)

    def test_a_hit_table_state_carries_no_derivation_block(self) -> None:
        """No enumeration ran: a block saying so would imply a filter that never applied."""

        request = shaping.build_request(
            peaks=PEAKS,
            candidates=make_candidates(),
            spectrum_facts={"peak_count": len(PEAKS)},
            precision_ppm=3.0,
            max_peaks=3,
        )
        self.assertNotIn("candidate_set_derivation", request.state)

    def test_peaks_are_strongest_first_and_normalised_to_the_base_peak(self) -> None:
        request = shaping.build_request(
            peaks=PEAKS,
            candidates=make_candidates(),
            spectrum_facts={"peak_count": len(PEAKS)},
            precision_ppm=3.0,
            max_peaks=3,
        )
        spectrum = request.state["spectrum"]
        shown = spectrum["peaks"]
        self.assertEqual(len(shown), 3)
        self.assertAlmostEqual(shown[0]["mz"], 107.99, places=2)
        self.assertAlmostEqual(shown[0]["intensity_percent"], 100.0, places=1)
        self.assertTrue(spectrum["peaks_normalized_to_base_peak"])

    def test_the_total_peak_count_is_stated_even_when_peaks_are_dropped(self) -> None:
        request = shaping.build_request(
            peaks=PEAKS,
            candidates=make_candidates(),
            spectrum_facts={"peak_count": len(PEAKS)},
            precision_ppm=3.0,
            max_peaks=2,
        )
        spectrum = request.state["spectrum"]
        self.assertEqual(spectrum["peaks_total"], len(PEAKS))
        self.assertEqual(spectrum["peaks_shown"], 2)

    def test_a_full_spectrum_never_reaches_the_state(self) -> None:
        """The hard constraint: a 6000-peak spectrum cannot fit in a request."""

        wide = [(float(index), float(index)) for index in range(1, 6001)]
        request = shaping.build_request(
            peaks=wide,
            candidates=make_candidates(),
            spectrum_facts={"peak_count": len(wide)},
            precision_ppm=3.0,
            max_peaks=20,
        )
        self.assertEqual(len(request.state["spectrum"]["peaks"]), 20)
        self.assertLess(request.budget()["state_tokens"], 5_000)

    def test_no_threshold_or_quality_conclusion_appears_in_the_state(self) -> None:
        """A conclusion in the state would hand the model its own answer."""

        request = shaping.build_request(
            peaks=PEAKS,
            candidates=make_candidates(),
            spectrum_facts={"peak_count": len(PEAKS)},
            precision_ppm=3.0,
        )
        text = shaping._serialized(request.state).lower()
        for forbidden in ("looks like", "probably", "verdict", "confidence", "trust"):
            self.assertNotIn(forbidden, text)

    def test_every_candidate_carries_its_source_into_the_state(self) -> None:
        request = shaping.build_request(
            peaks=PEAKS,
            candidates=make_candidates(),
            spectrum_facts={"peak_count": len(PEAKS)},
            precision_ppm=3.0,
        )
        for entry in request.state["candidate_set"]:
            self.assertIn(entry["source"], ("nist_hit", "enumerated"))

    def test_truncation_is_visible_in_the_state_when_it_happened(self) -> None:
        request = shaping.build_request(
            peaks=PEAKS,
            candidates=make_candidates(),
            spectrum_facts={"peak_count": len(PEAKS)},
            precision_ppm=3.0,
            truncation={"kept": 2, "dropped": 5, "limit": 2},
        )
        self.assertEqual(request.state["candidate_set_truncation"]["dropped"], 5)


class QuestionConstruction(unittest.TestCase):
    def test_one_verdict_question_per_candidate_keyed_by_id(self) -> None:
        found = make_candidates()
        request = shaping.build_request(
            peaks=PEAKS,
            candidates=found,
            spectrum_facts={"peak_count": len(PEAKS)},
            precision_ppm=3.0,
        )
        for candidate in found:
            question_id = f"{shaping.REJECT_PREFIX}{candidate.candidate_id}"
            self.assertIn(question_id, request.questions)
            self.assertEqual(request.question_candidates[question_id], candidate.candidate_id)

    def test_question_ids_are_generated_not_chosen(self) -> None:
        request = shaping.build_request(
            peaks=PEAKS,
            candidates=make_candidates(),
            spectrum_facts={"peak_count": len(PEAKS)},
            precision_ppm=3.0,
        )
        candidate_ids = {c.candidate_id for c in make_candidates()}
        for question_id in request.question_candidates:
            self.assertTrue(any(question_id.endswith(cid) for cid in candidate_ids))

    def test_every_choice_offers_a_way_to_say_cannot_tell(self) -> None:
        """Only the spectrum-quality question is still a Choice; it keeps the escape hatch."""

        request = shaping.build_request(
            peaks=PEAKS,
            candidates=make_candidates(),
            spectrum_facts={"peak_count": len(PEAKS)},
            precision_ppm=3.0,
        )
        choices = [q for q in request.questions.values() if q["type"] == "choice"]
        self.assertGreaterEqual(len(choices), 1)
        for question in choices:
            self.assertIn(shaping.VERDICT_INSUFFICIENT, question["criteria"])

    def test_the_candidate_question_is_a_single_meaning_binary(self) -> None:
        """A four-way choice on this axis returned a flat, unstable argmax; see the constant."""

        request = shaping.build_request(
            peaks=PEAKS,
            candidates=make_candidates(),
            spectrum_facts={"peak_count": len(PEAKS)},
            precision_ppm=3.0,
        )
        per_candidate = [
            q for qid, q in request.questions.items() if qid.startswith(shaping.REJECT_PREFIX)
        ]
        self.assertEqual(len(per_candidate), len(make_candidates()))
        for question in per_candidate:
            self.assertEqual(question["type"], "noul")
            self.assertEqual(set(question["criteria"]), {"true", "false"})

    def test_the_two_global_questions_are_asked_once(self) -> None:
        request = shaping.build_request(
            peaks=PEAKS,
            candidates=make_candidates(),
            spectrum_facts={"peak_count": len(PEAKS)},
            precision_ppm=3.0,
        )
        self.assertIn(shaping.DATA_QUALITY_ID, request.questions)
        self.assertIn(shaping.CANDIDATE_SET_COVERS_ID, request.questions)
        self.assertNotIn(shaping.DATA_QUALITY_ID, request.question_candidates)

    def test_the_mass_question_states_the_number_it_refers_to(self) -> None:
        """The model is asked about a computed value, never asked to compute one."""

        request = shaping.build_request(
            peaks=PEAKS,
            candidates=make_candidates(),
            spectrum_facts={"peak_count": len(PEAKS)},
            precision_ppm=3.0,
        )
        mass_questions = [
            q for qid, q in request.questions.items() if qid.startswith(shaping.MASS_ERROR_PREFIX)
        ]
        self.assertTrue(mass_questions)
        for question in mass_questions:
            self.assertIn("ppm", question["instructions"])
            self.assertIn("do not", question["instructions"].lower())

    def test_no_mass_question_without_a_stated_accuracy(self) -> None:
        request = shaping.build_request(
            peaks=PEAKS,
            candidates=make_candidates(),
            spectrum_facts={"peak_count": len(PEAKS)},
            precision_ppm=None,
        )
        self.assertFalse(
            any(qid.startswith(shaping.MASS_ERROR_PREFIX) for qid in request.questions)
        )
        self.assertTrue(any("mass accuracy" in warning for warning in request.warnings))

    def test_no_isotope_question_without_an_observed_pattern(self) -> None:
        found = make_candidates()
        for candidate in found:
            candidate.isotope_observed = None
        request = shaping.build_request(
            peaks=PEAKS,
            candidates=found,
            spectrum_facts={"peak_count": len(PEAKS)},
            precision_ppm=3.0,
        )
        self.assertFalse(
            any(qid.startswith(shaping.ISOTOPE_PREFIX) for qid in request.questions)
        )

    def test_an_isotope_question_appears_when_both_sides_exist(self) -> None:
        request = shaping.build_request(
            peaks=PEAKS,
            candidates=make_candidates(),
            spectrum_facts={"peak_count": len(PEAKS)},
            precision_ppm=3.0,
        )
        self.assertTrue(
            any(qid.startswith(shaping.ISOTOPE_PREFIX) for qid in request.questions)
        )


class BudgetGuard(unittest.TestCase):
    def test_a_normal_request_is_well_inside_the_budget(self) -> None:
        request = shaping.build_request(
            peaks=PEAKS,
            candidates=make_candidates(),
            spectrum_facts={"peak_count": len(PEAKS)},
            precision_ppm=3.0,
        )
        budget = request.budget()
        self.assertLess(budget["state_tokens"], 4_000)
        self.assertLess(budget["longest_question_tokens"], 1_000)

    def test_an_oversized_request_is_refused_with_the_knobs_named(self) -> None:
        found = make_candidates()
        request = shaping.build_request(
            peaks=PEAKS,
            candidates=found,
            spectrum_facts={"peak_count": len(PEAKS)},
            precision_ppm=3.0,
            enforce_budget=False,
        )
        original = shaping.STATE_BUDGET_TOKENS
        try:
            shaping.STATE_BUDGET_TOKENS = 10
            with self.assertRaises(GateError) as caught:
                shaping.build_request(
                    peaks=PEAKS,
                    candidates=found,
                    spectrum_facts={"peak_count": len(PEAKS)},
                    precision_ppm=3.0,
                )
        finally:
            shaping.STATE_BUDGET_TOKENS = original
        self.assertEqual(caught.exception.code, "BAD_CONFIG")
        self.assertIn("maxCandidatesPerRequest", caught.exception.message)
        self.assertGreater(request.budget()["state_tokens"], 0)

    def test_an_empty_candidate_set_is_refused(self) -> None:
        with self.assertRaises(GateError) as caught:
            shaping.build_request(
                peaks=PEAKS,
                candidates=[],
                spectrum_facts={"peak_count": len(PEAKS)},
                precision_ppm=3.0,
            )
        self.assertEqual(caught.exception.code, "BAD_CONFIG")
        self.assertIn("nothing", caught.exception.message)

    def test_a_single_candidate_is_flagged(self) -> None:
        request = shaping.build_request(
            peaks=PEAKS,
            candidates=make_candidates()[:1],
            spectrum_facts={"peak_count": len(PEAKS)},
            precision_ppm=3.0,
        )
        self.assertTrue(any("single candidate" in warning for warning in request.warnings))


class Slicing(unittest.TestCase):
    def test_slices_cover_every_candidate_exactly_once(self) -> None:
        found = make_candidates()
        slices = shaping.split_candidates(found, 2)
        flattened = [candidate.candidate_id for group in slices for candidate in group]
        self.assertEqual(flattened, [candidate.candidate_id for candidate in found])

    def test_a_per_request_of_zero_is_refused(self) -> None:
        with self.assertRaises(GateError):
            shaping.split_candidates(make_candidates(), 0)

    def test_one_slice_when_the_set_fits(self) -> None:
        found = make_candidates()[:2]
        self.assertEqual(len(shaping.split_candidates(found, 10)), 1)


class NegativeZero(unittest.TestCase):
    """A near-exact match must not put ``-0.0`` into the request.

    JSON has one zero: ``-0.0`` serialises as ``0``, so a payload carrying one is not
    lossless and the tool layer rejects the whole call. A candidate whose mass error is
    -0.001 ppm rounds to ``-0.0``, and an exact match is the case a gate should handle best.
    """

    def test_a_near_exact_match_serialises_as_zero_not_negative_zero(self) -> None:
        candidate = candidates.Candidate(
            candidate_id="cand_001",
            source=candidates.SOURCE_ENUMERATED,
            label="C8H10N4O2",
            formula="C8H10N4O2",
            neutral_mass=194.080375584,
            mass_error_ppm=-1e-9,
            rdbe=-1e-12,
            mass_error_ppm_by_adduct={"[M+H]+": -1e-9},
        )
        request = shaping.build_request(
            peaks=PEAKS,
            candidates=[candidate],
            spectrum_facts={"peak_count": len(PEAKS)},
            precision_ppm=5.0,
            max_peaks=3,
        )
        state = request.state
        self.assertNotIn("-0.0", json.dumps(state))
        self.assertNotIn("-0.0", json.dumps(request.questions))
        listed = state["candidate_set"][0]
        self.assertEqual(listed["mass_error_ppm"], 0.0)
        self.assertEqual(listed["mass_error_ppm_by_adduct"]["[M+H]+"], 0.0)
        self.assertEqual(listed["rdbe"], 0.0)
        self.assertIn("0.0 ppm", request.questions["mass_error_acceptable__cand_001"]["instructions"])


if __name__ == "__main__":
    unittest.main()
