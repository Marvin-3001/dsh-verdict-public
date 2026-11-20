"""Tests for the candidate sources.

The rule under test is the plugin's first line of defence: a candidate can only come
from a NIST hit table or from code enumeration, every candidate carries its source, and
neither source silently drops a candidate it could not enrich.
"""

from __future__ import annotations

import json
import pathlib
import tempfile
import unittest

from gate_core import candidates, chemistry
from gate_core.errors import GateError

HEADER = (
    "rank,match,reverse_match,probability,name,cas,formula,mw,library,library_id,retention_index\n"
)


def write_hits(rows: list[str]) -> pathlib.Path:
    handle = tempfile.NamedTemporaryFile(
        "w", suffix=".hits.csv", delete=False, encoding="utf-8", newline=""
    )
    with handle:
        handle.write(HEADER)
        for row in rows:
            handle.write(row + "\n")
    return pathlib.Path(handle.name)


class NistHitSource(unittest.TestCase):
    def test_reads_the_real_column_names(self) -> None:
        """The columns match the header a library search exports."""

        path = write_hits(
            [
                '1,800,850,55.50,"Example compound",888-88-0,C5H2Cl3N,181,mainlib,12345,123456',
            ]
        )
        found = candidates.load_nist_hits(path)
        self.assertEqual(len(found), 1)
        hit = found[0]
        self.assertEqual(hit.source, candidates.SOURCE_NIST_HIT)
        self.assertEqual(hit.label, "Example compound")
        self.assertEqual(hit.formula, "C5H2Cl3N")
        self.assertEqual(hit.library, "mainlib")
        self.assertAlmostEqual(hit.library_probability or 0.0, 55.50)
        self.assertAlmostEqual(hit.library_retention_index or 0.0, 123456.0)

    def test_computes_the_numbers_rather_than_leaving_them_to_the_model(self) -> None:
        path = write_hits(["1,800,850,55.50,X,0,C5H2Cl3N,181,mainlib,1,0"])
        hit = candidates.load_nist_hits(path)[0]
        self.assertAlmostEqual(hit.neutral_mass or 0.0, chemistry.monoisotopic_mass("C5H2Cl3N"))
        self.assertAlmostEqual(hit.rdbe or 0.0, 4.0)
        self.assertIsNotNone(hit.isotope_theory)
        self.assertGreater(hit.isotope_theory["m_plus_2"], 0.0)

    def test_a_hit_without_a_formula_is_kept_and_flagged(self) -> None:
        """Dropping it would shrink the candidate set without saying so."""

        path = write_hits(["1,500,500,50,Mystery compound,,,200,replib,2,0"])
        found = candidates.load_nist_hits(path)
        self.assertEqual(len(found), 1)
        self.assertIsNone(found[0].formula)
        self.assertIsNone(found[0].mass_error_ppm)
        self.assertTrue(any("no formula" in note for note in found[0].notes))

    def test_mass_error_is_computed_against_one_stated_adduct(self) -> None:
        """Not against the best of five: the adduct is a property of the acquisition.

        Taking the smallest absolute error across several hypothetical adducts would let a
        candidate through on whichever hypothesis flattered it, and the number would then be
        quoted as if it meant one thing.
        """

        neutral = chemistry.monoisotopic_mass("C5H2Cl3N")
        precursor = neutral + chemistry.PROTON_MASS
        path = write_hits(["1,800,850,55.50,X,0,C5H2Cl3N,181,mainlib,1,0"])
        hit = candidates.load_nist_hits(path, precursor_mz=precursor)[0]
        self.assertEqual(set(hit.mass_error_ppm_by_adduct), {"[M+H]+"})
        self.assertEqual(hit.assumed_adduct, "[M+H]+")
        self.assertAlmostEqual(hit.mass_error_ppm_by_adduct["[M+H]+"], 0.0, places=6)
        self.assertIsNotNone(hit.mass_error_ppm)
        self.assertAlmostEqual(hit.mass_error_ppm, 0.0, places=6)  # type: ignore[arg-type]

    def test_a_different_adduct_gives_a_different_error(self) -> None:
        """The same precursor read as a sodium adduct is a different measurement."""

        neutral = chemistry.monoisotopic_mass("C5H2Cl3N")
        precursor = neutral + 22.98976928
        path = write_hits(["1,800,850,55.50,X,0,C5H2Cl3N,181,mainlib,1,0"])
        sodium = candidates.load_nist_hits(path, precursor_mz=precursor, adduct="[M+Na]+")[0]
        self.assertEqual(sodium.assumed_adduct, "[M+Na]+")
        self.assertLess(abs(sodium.mass_error_ppm or 1e9), 5.0)
        # And the protonated reading of that same precursor is nowhere near.
        protonated = candidates.load_nist_hits(path, precursor_mz=precursor, adduct="[M+H]+")[0]
        self.assertGreater(abs(protonated.mass_error_ppm or 0.0), 10_000.0)

    def test_an_unknown_adduct_is_refused_before_any_file_work(self) -> None:
        path = write_hits(["1,800,850,55.50,X,0,C5H2Cl3N,181,mainlib,1,0"])
        with self.assertRaises(ValueError):
            candidates.load_nist_hits(path, precursor_mz=200.0, adduct="[2M+H]+")

    def test_the_assumed_adduct_reaches_the_state(self) -> None:
        """The number is only interpretable alongside the ion it refers to."""

        neutral = chemistry.monoisotopic_mass("C5H2Cl3N")
        path = write_hits(["1,800,850,55.50,X,0,C5H2Cl3N,181,mainlib,1,0"])
        hit = candidates.load_nist_hits(
            path, precursor_mz=neutral + chemistry.PROTON_MASS, adduct="[M+H]+"
        )[0]
        state = hit.as_state()
        self.assertEqual(state["assumed_adduct"], "[M+H]+")
        self.assertIn("mass_error_ppm", state)

    def test_no_adduct_is_recorded_when_no_precursor_was_given(self) -> None:
        path = write_hits(["1,800,850,55.50,X,0,C5H2Cl3N,181,mainlib,1,0"])
        hit = candidates.load_nist_hits(path)[0]
        self.assertIsNone(hit.assumed_adduct)
        self.assertNotIn("assumed_adduct", hit.as_state())

    def test_ids_are_regular_and_generated(self) -> None:
        path = write_hits(
            [
                "1,800,850,55.50,First,0,C5H2Cl3N,181,mainlib,1,0",
                "2,500,600,20.5,Second,0,C6H6,78,mainlib,2,0",
            ]
        )
        found = candidates.load_nist_hits(path)
        self.assertEqual([c.candidate_id for c in found], ["cand_001", "cand_002"])

    def test_rejects_a_file_that_is_not_a_hit_table(self) -> None:
        handle = tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False, encoding="utf-8")
        with handle:
            handle.write("mz,intensity\n100,5\n")
        with self.assertRaises(GateError) as caught:
            candidates.load_nist_hits(pathlib.Path(handle.name))
        self.assertEqual(caught.exception.code, "UNSUPPORTED_INPUT")
        self.assertIn("not a NIST hit table", caught.exception.message)

    def test_refuses_an_empty_hit_table(self) -> None:
        path = write_hits([])
        with self.assertRaises(GateError) as caught:
            candidates.load_nist_hits(path)
        self.assertEqual(caught.exception.code, "NO_CANDIDATES")

    def test_the_state_form_omits_absent_facts(self) -> None:
        path = write_hits(["1,500,500,50,Mystery compound,,,200,replib,2,0"])
        hit = candidates.load_nist_hits(path)[0]
        state = hit.as_state()
        self.assertEqual(state["source"], candidates.SOURCE_NIST_HIT)
        self.assertNotIn("mass_error_ppm", state)
        self.assertNotIn("formula", state)


class EnumeratedSource(unittest.TestCase):
    def test_refuses_without_a_stated_mass_accuracy(self) -> None:
        """The single most important refusal in this module."""

        with self.assertRaises(GateError) as caught:
            candidates.enumerate_candidates(180.9, None)
        self.assertEqual(caught.exception.code, "PRECISION_REQUIRED")
        self.assertIn("ppm", caught.exception.message)
        self.assertIn("precisionPpm", caught.exception.message)

    def test_refuses_a_zero_mass_accuracy(self) -> None:
        with self.assertRaises(GateError) as caught:
            candidates.enumerate_candidates(180.9, 0.0)
        self.assertEqual(caught.exception.code, "PRECISION_REQUIRED")

    def test_finds_the_composition_behind_a_protonated_precursor(self) -> None:
        neutral = chemistry.monoisotopic_mass("C5H2Cl3N")
        precursor = neutral + chemistry.PROTON_MASS
        found = candidates.enumerate_candidates(
            precursor, 3.0, adducts=["[M+H]+"], require_integer_rdbe=True
        )
        self.assertIn("C5H2Cl3N", [c.formula for c in found])
        for candidate in found:
            self.assertEqual(candidate.source, candidates.SOURCE_ENUMERATED)
            self.assertIsNotNone(candidate.mass_error_ppm)
            self.assertIsNotNone(candidate.isotope_theory)

    def test_candidates_carry_generated_ids(self) -> None:
        found = candidates.enumerate_candidates(180.9260, 5.0, adducts=["[M+H]+"])
        self.assertEqual(found[0].candidate_id, "cand_001")

    def test_a_tighter_tolerance_yields_no_more_candidates(self) -> None:
        wide = candidates.enumerate_candidates(180.9260, 20.0, adducts=["[M+H]+"])
        tight = candidates.enumerate_candidates(180.9260, 2.0, adducts=["[M+H]+"])
        self.assertLessEqual(len(tight), len(wide))

    def test_reports_no_candidates_rather_than_an_empty_set(self) -> None:
        """A window this narrow contains nothing, and the search finishes saying so.

        Every other element is set to ``(0, 0)`` on purpose: the ranges are an **overlay**, so
        narrowing C and H alone would leave the other ten elements at their defaults and the
        5000 Da walk would still hit the visit budget. With the element space this small the
        search terminates, which is what makes "no composition" an answer rather than a guess.
        """

        tiny = {symbol: [0, 0] for symbol in chemistry.DEFAULT_BOUNDS}
        tiny.update({"C": [1, 2], "H": [0, 4]})
        with self.assertRaises(GateError) as caught:
            candidates.enumerate_candidates(5000.0, 0.0001, adducts=["[M+H]+"], bounds=tiny)
        self.assertEqual(caught.exception.code, "NO_CANDIDATES")

    def test_a_visit_budget_is_not_reported_as_an_empty_window(self) -> None:
        """The refusal means "not established", so it must not share the empty-window code."""

        with self.assertRaises(GateError) as caught:
            candidates.enumerate_candidates(5000.0, 0.0001, adducts=["[M+H]+"])
        self.assertEqual(caught.exception.code, "BUDGET_EXCEEDED")
        self.assertIn("bounds", caught.exception.message)
        self.assertIn("not \"no composition exists\"", caught.exception.message)


class BoundsAndDerivation(unittest.TestCase):
    """The element ranges a caller may pass, and the record of what they searched.

    The record exists so ``"19 candidates"`` cannot be read as "19 compositions exist": it
    states how many were inside the window, how many each filter removed, and which ranges
    were searched.
    """

    #: CHNOPS only, expressed the way the tool takes it: an element set to (0, 0) is excluded.
    CHNOPS = {
        "C": [1, 40], "H": [0, 80], "N": [0, 8], "O": [0, 12], "P": [0, 2], "S": [0, 2],
        "F": [0, 0], "Cl": [0, 0], "Br": [0, 0], "I": [0, 0], "Si": [0, 0], "Na": [0, 0],
    }

    def test_bounds_narrow_the_search_without_dropping_other_elements(self) -> None:
        found = candidates.enumerate_candidates(195.0885, 5.0, bounds={"H": [0, 40]})
        self.assertEqual(len(found), 13)
        for candidate in found:
            species = chemistry.Formula.parse(candidate.formula)
            self.assertLessEqual(species.as_dict.get("H", 0), 40)

    def test_an_excluded_element_is_gone_from_the_results(self) -> None:
        """The default table searches sodium; the default filter then withholds its RDBE.

        Sodium compositions are inside the mass window but no RDBE is defined for them,
        so the judgement path drops them and records how many. The tool-facing behaviour
        is the other way round, and this test pins both sides: asking for the withheld
        ones brings them back.
        """

        default = candidates.enumerate_candidates(195.0885, 5.0)
        self.assertFalse([c for c in default if "Na" in c.formula])
        with_named = candidates.enumerate_candidates(195.0885, 5.0, keep_undefined_rdbe=True)
        self.assertTrue(any("Na" in c.formula for c in with_named), "sodium is reachable")
        without_na = candidates.enumerate_candidates(195.0885, 5.0, bounds={"Na": [0, 0]})
        self.assertFalse([c for c in without_na if "Na" in c.formula])

    def test_bounds_make_a_383_da_target_enumerable(self) -> None:
        """The same target refuses on the default table and succeeds on CHNOPS."""

        with self.assertRaises(GateError) as caught:
            candidates.enumerate_candidates(383.24301, 5.0)
        self.assertEqual(caught.exception.code, "BUDGET_EXCEEDED")

        found = candidates.enumerate_candidates(383.24301, 5.0, bounds=self.CHNOPS)
        self.assertEqual(len(found), 15)
        self.assertIn("C21H34O6", [candidate.formula for candidate in found])

    def test_an_unusable_bounds_table_is_a_config_error(self) -> None:
        with self.assertRaises(GateError) as caught:
            candidates.enumerate_candidates(195.0885, 5.0, bounds={"Q": [0, 1]})
        self.assertEqual(caught.exception.code, "BAD_CONFIG")
        self.assertIn("Q", caught.exception.message)

    def test_the_derivation_records_the_window_and_the_filter(self) -> None:
        stats: dict = {}
        found = candidates.enumerate_candidates(195.0885, 5.0, stats=stats)
        derivation = candidates.derivation_record(stats, precursor=195.0885, candidates=found)
        self.assertIsNotNone(derivation)
        assert derivation is not None
        self.assertEqual(derivation["source"], candidates.SOURCE_ENUMERATED)
        self.assertEqual(derivation["compositions_within_window"], 108)
        self.assertEqual(derivation["candidates_from_source"], 13)
        self.assertEqual(
            derivation["excluded"],
            {"rdbe_outside_window": 51, "rdbe_not_defined": 44},
        )
        self.assertEqual(derivation["rdbe_window"], [-0.5, 40.0])
        self.assertGreater(derivation["combinations_visited"], 0)
        self.assertEqual(derivation["adducts"], ["[M+H]+"])
        self.assertTrue(str(derivation["element_bounds"]).startswith("C1-60"))
        self.assertIn("filters above", str(derivation["note"]))

    def test_a_hit_table_run_has_no_derivation(self) -> None:
        """No enumeration ran, so there is no search to describe — not an empty description."""

        self.assertIsNone(
            candidates.derivation_record(None, precursor=195.0885, candidates=[])
        )

    def test_225_now_enumerates_and_254_still_refuses(self) -> None:
        """A5 moved the reachable mass; both sides of the new boundary are pinned.

        The boundary is stated on the **neutral** mass (252 finishes, 254 does not), and a caller
        passes a **precursor** m/z, so the refusing case is ``254 + 1.007276 = 255.0073``. Mixing
        the two is exactly the kind of off-by-a-proton that this plugin refuses everywhere else.
        """

        found = candidates.enumerate_candidates(225.0, 5.0)
        self.assertEqual(len(found), 114)
        with self.assertRaises(GateError) as caught:
            candidates.enumerate_candidates(255.0073, 5.0)
        self.assertEqual(caught.exception.code, "BUDGET_EXCEEDED")


class Merging(unittest.TestCase):
    def test_structural_isomers_are_both_kept(self) -> None:
        """C6H6 is benzene *and* 1,5-hexadiyne. Collapsing on the formula silently lost one.

        This is the case that made the old key wrong: mass, RDBE and isotope envelope are all
        identical for isomers, so a candidate dropped here could not be recovered from anything
        else in the pipeline.
        """

        path = write_hits(
            [
                '1,782,782,75.25,"1,5-Hexadiyne",628-16-0,C6H6,78,replib,1,0',
                '2,635,635,2.69,"1,5-Hexadien-3-yne",821-08-9,C6H6,78,mainlib,2,0',
            ]
        )
        found = candidates.load_nist_hits(path)
        self.assertEqual(len(found), 2)
        self.assertEqual([c.label for c in found], ["1,5-Hexadiyne", "1,5-Hexadien-3-yne"])
        merged, dropped = candidates.merge_candidates(found)
        self.assertEqual(len(merged), 2, "both isomers must survive the merge")
        self.assertEqual(dropped, 0)
        self.assertEqual(sorted(c.formula for c in merged), ["C6H6", "C6H6"])

    def test_a_library_hit_and_an_enumerated_composition_are_not_merged(self) -> None:
        """They share a formula but not a label, and nothing may call them the same compound."""

        from_hits = candidates.load_nist_hits(
            write_hits(["1,800,850,55.50,Some name,0,C5H2Cl3N,181,mainlib,1,0"])
        )
        neutral = chemistry.monoisotopic_mass("C5H2Cl3N")
        enumerated = candidates.enumerate_candidates(
            neutral + chemistry.PROTON_MASS, 3.0, adducts=["[M+H]+"]
        )
        same = [c for c in enumerated if c.formula == "C5H2Cl3N"][:1]
        self.assertTrue(same, "the composition should have been enumerated")
        merged, dropped = candidates.merge_candidates(from_hits, same)
        self.assertEqual(dropped, 0)
        self.assertEqual(len(merged), 2)
        self.assertEqual(len({c.label for c in merged}), 2)

    def test_the_baseline_order_is_the_librarys_own(self) -> None:
        """The rank the library reported is what a judgement gets compared against."""

        path = write_hits(
            [
                "1,782,782,75.25,first,0,C6H6,78,replib,1,0",
                "2,635,635,2.69,second,0,C6H6,78,mainlib,2,0",
                "3,500,500,1.00,third,0,C5H2Cl3N,181,mainlib,3,0",
            ]
        )
        found = {c.label: c for c in candidates.load_nist_hits(path)}
        self.assertEqual(found["first"].source_order, 1)
        self.assertEqual(found["second"].source_order, 2)
        self.assertEqual(found["third"].source_order, 3)

    def test_truncation_is_counted_not_hidden(self) -> None:
        enumerated = candidates.enumerate_candidates(180.9260, 20.0, adducts=["[M+H]+"])
        self.assertGreater(len(enumerated), 2)
        merged, dropped = candidates.merge_candidates(enumerated, limit=2)
        self.assertEqual(len(merged), 2)
        self.assertEqual(dropped, len(enumerated) - 2)

    def test_truncation_keeps_the_closest_fits(self) -> None:
        enumerated = candidates.enumerate_candidates(180.9260, 20.0, adducts=["[M+H]+"])
        merged, _dropped = candidates.merge_candidates(enumerated, limit=1)
        errors = [
            abs(c.mass_error_ppm) for c in enumerated if c.mass_error_ppm is not None
        ]
        self.assertAlmostEqual(abs(merged[0].mass_error_ppm or 0.0), min(errors), places=6)

    def test_source_summary_counts_each_source(self) -> None:
        from_hits = candidates.load_nist_hits(write_hits(["1,800,850,55.50,X,0,C6H6,78,mainlib,1,0"]))
        enumerated = candidates.enumerate_candidates(180.9260, 10.0, adducts=["[M+H]+"])
        merged, _dropped = candidates.merge_candidates(from_hits, enumerated)
        summary = candidates.summarize_sources(merged)
        self.assertEqual(summary[candidates.SOURCE_NIST_HIT], 1)
        self.assertIn(candidates.SOURCE_ENUMERATED, summary)


class PlausibilityNotes(unittest.TestCase):
    """Chemistry remarks are notes, never filters, and never reach the state."""

    def test_a_negative_rdbe_is_annotated(self) -> None:
        notes = candidates.plausibility_notes(-0.5)
        self.assertEqual(len(notes), 1)
        self.assertIn("RDBE is negative", notes[0])

    def test_a_half_integer_rdbe_is_annotated(self) -> None:
        notes = candidates.plausibility_notes(2.5)
        self.assertEqual(len(notes), 1)
        self.assertIn("not a whole number", notes[0])

    def test_a_whole_rdbe_is_left_alone(self) -> None:
        self.assertEqual(candidates.plausibility_notes(4.0), [])
        self.assertEqual(candidates.plausibility_notes(None), [])

    def test_an_annotated_composition_is_kept_not_dropped(self) -> None:
        """The element bounds stay permissive; the reader is told rather than the candidate cut."""

        enumerated = candidates.enumerate_candidates(144.9825, 3.0, adducts=["[M+H]+"])
        annotated = [c for c in enumerated if c.reader_notes]
        self.assertTrue(annotated, "this precursor is meant to admit a negative-RDBE composition")
        for candidate in annotated:
            self.assertIn(candidate.candidate_id, [c.candidate_id for c in enumerated])
            self.assertIn("RDBE", " ".join(candidate.reader_notes))
        # ... and an unremarkable composition carries no remark.
        self.assertTrue(any(not c.reader_notes for c in enumerated))

    def test_the_annotation_is_for_the_reader_and_not_for_the_model(self) -> None:
        """`notes` reaches the state; `reader_notes` must not, or it is an argument, not a remark.

        The state is built from `Candidate.as_state`, so this asserts on the serialised form
        rather than on the field: a new field is only invisible to the model if `as_state`
        leaves it out.
        """

        enumerated = candidates.enumerate_candidates(144.9825, 3.0, adducts=["[M+H]+"])
        annotated = [c for c in enumerated if c.reader_notes]
        self.assertTrue(annotated)
        for candidate in annotated:
            state = candidate.as_state()
            self.assertNotIn("reader_notes", state)
            self.assertNotIn("RDBE is", json.dumps(state))
            # The computed number itself is still there: the model weighs the value, not a
            # sentence about what the value implies.
            self.assertIn("rdbe", state)

    def test_a_note_that_the_model_needs_still_reaches_the_state(self) -> None:
        """The two channels are not interchangeable: a note about the candidate's own data stays."""

        path = write_hits(["1,800,850,55.50,No formula here,888-88-0,,181,mainlib,1,0"])
        found = candidates.load_nist_hits(path)
        self.assertTrue(found[0].notes)
        self.assertIn("notes", found[0].as_state())


class ObservedIsotope(unittest.TestCase):
    def test_reads_m_plus_one_and_two_from_a_peak_list(self) -> None:
        peaks = [(180.0, 100.0), (181.0, 10.0), (182.0, 32.0)]
        observed = candidates.observed_isotope_from_peaks(peaks, 180.0)
        self.assertIsNotNone(observed)
        self.assertAlmostEqual(observed["m_plus_1"], 0.10, places=6)
        self.assertAlmostEqual(observed["m_plus_2"], 0.32, places=6)

    def test_returns_nothing_without_a_monoisotopic_peak(self) -> None:
        self.assertIsNone(candidates.observed_isotope_from_peaks([(100.0, 5.0)], None))
        self.assertIsNone(candidates.observed_isotope_from_peaks([(100.0, 5.0)], 200.0))

    def test_returns_nothing_for_an_empty_peak_list(self) -> None:
        self.assertIsNone(candidates.observed_isotope_from_peaks([], 100.0))

    def test_a_perfect_theoretical_spectrum_matches_its_own_pattern(self) -> None:
        """Both sides of the isotope question must be on one scale.

        A peak list built to be exactly the theoretical envelope is the one spectrum whose
        answer is known in advance: the observed ratio must equal the theoretical ratio.
        If the theory side is left as an absolute probability it comes out at
        ``1 / P(M+0)`` instead — 1.113 with caffeine — and that is the bug this pins.
        """

        for formula in ("C8H10N4O2", "C21H34O6"):
            with self.subTest(formula=formula):
                pattern = chemistry.isotope_pattern(formula)
                peaks = [
                    (500.0, pattern.envelope[0]),
                    (501.0, pattern.envelope[1]),
                    (502.0, pattern.envelope[2]),
                ]
                observed = candidates.observed_isotope_from_peaks(peaks, 500.0)
                self.assertIsNotNone(observed)
                theory = pattern.as_observed_ratios()
                self.assertAlmostEqual(
                    observed["m_plus_1"] / theory["m_plus_1"], 1.0, places=6
                )
                self.assertAlmostEqual(
                    observed["m_plus_2"] / theory["m_plus_2"], 1.0, places=6
                )

    def test_the_stored_theoretical_pattern_is_on_the_observed_scale(self) -> None:
        """What reaches the state is the ratio, not the absolute probability."""

        path = write_hits(["1,800,850,55.50,X,0,C8H10N4O2,194.08,mainlib,1,0"])
        hit = candidates.load_nist_hits(path)[0]
        pattern = chemistry.isotope_pattern("C8H10N4O2")
        self.assertIsNotNone(hit.isotope_theory)
        self.assertAlmostEqual(
            hit.isotope_theory["m_plus_1"], pattern.m_plus_1 / pattern.envelope[0], places=5
        )
        self.assertAlmostEqual(hit.isotope_theory["m_plus_1"], 0.103051, places=5)
        self.assertNotAlmostEqual(hit.isotope_theory["m_plus_1"], 0.092625, places=3)


class MolecularIonGuess(unittest.TestCase):
    def test_takes_the_heaviest_peak_above_the_floor(self) -> None:
        peaks = [(100.0, 100.0), (150.0, 2.0), (180.0, 40.0)]
        self.assertEqual(candidates.highest_mass_plausible_molecular_ion(peaks), 180.0)

    def test_ignores_a_peak_below_the_floor(self) -> None:
        peaks = [(100.0, 100.0), (180.0, 0.2)]
        self.assertEqual(candidates.highest_mass_plausible_molecular_ion(peaks), 100.0)

    def test_returns_nothing_for_an_empty_spectrum(self) -> None:
        self.assertIsNone(candidates.highest_mass_plausible_molecular_ion([]))


if __name__ == "__main__":
    unittest.main()
