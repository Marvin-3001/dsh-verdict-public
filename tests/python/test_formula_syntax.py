"""The formula grammar, the charge convention, and the RDBE applicability rule.

These are the cases the flat tokenizer could not express: nested groups, dot-separated
components, a charge. They are pinned here because the judgement path consumes them —
a formula the parser refuses leaves a candidate with no mass, no RDBE and no isotope
pattern, and the run then proceeds without saying so.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from gate_core import candidates, chemistry, shaping
from gate_bridge import ops
from gate_core.formula_syntax import (
    CHARGE_TAKEN_FROM_COUNT_DIGITS,
    Formula,
    FormulaSyntaxError,
)


class GroupsAndComponents(unittest.TestCase):
    def test_a_parenthesised_group_is_multiplied(self) -> None:
        self.assertEqual(str(Formula.parse("C6H5(OH)")), "C6H6O")
        self.assertEqual(str(Formula.parse("(C2H5)2O")), "C4H10O")

    def test_a_dot_separates_components_and_the_total_is_kept(self) -> None:
        species = Formula.parse("C2H6O.H2O")
        self.assertEqual(species.as_dict, {"C": 2, "H": 8, "O": 2})
        self.assertEqual([str(component) for component in species.components], ["C2H6O", "H2O"])
        self.assertEqual(str(species), "C2H8O2")

    def test_a_bracketed_ion_keeps_its_charge(self) -> None:
        species = Formula.parse("[C13H26NO2]+")
        self.assertEqual(species.charge, 1)
        self.assertEqual(species.as_dict["O"], 2)
        self.assertEqual(str(species), "[C13H26NO2]+")

    def test_an_unbalanced_bracket_is_refused(self) -> None:
        with self.assertRaises(FormulaSyntaxError) as caught:
            Formula.parse("(C2H5")
        self.assertEqual(caught.exception.code, "UNBALANCED_BRACKET")


class Charge(unittest.TestCase):
    def test_a_neutral_composition_carries_both_masses(self) -> None:
        self.assertAlmostEqual(chemistry.monoisotopic_mass("C13H26NO2"), 228.196354, places=6)
        self.assertAlmostEqual(
            chemistry.ion_monoisotopic_mass("[C13H26NO2]+"), 228.195805, places=6
        )

    def test_a_bare_trailing_digit_is_read_as_a_charge_and_reported(self) -> None:
        """I-10: the convention that makes [SO4]2- work also eats an oxygen here."""

        notes = []
        species = Formula.parse("C13H26NO2+", notes=notes)
        self.assertEqual(species.charge, 2)
        self.assertEqual(species.as_dict["O"], 1)
        self.assertEqual([note.code for note in notes], [CHARGE_TAKEN_FROM_COUNT_DIGITS])
        self.assertIn("O2", notes[0].message)

    def test_a_bare_sign_is_not_an_ambiguity(self) -> None:
        for text in ("Na+", "Cl-", "C22H44NO+", "[SO4]2-", "SO4^2-"):
            notes = []
            Formula.parse(text, notes=notes)
            self.assertEqual(notes, [], text)

    def test_an_implausible_charge_is_refused(self) -> None:
        with self.assertRaises(FormulaSyntaxError) as caught:
            Formula.parse("SO42-")
        self.assertEqual(caught.exception.code, "IMPLAUSIBLE_CHARGE")


class Refusals(unittest.TestCase):
    def test_an_unknown_symbol_says_so(self) -> None:
        with self.assertRaises(FormulaSyntaxError) as caught:
            Formula.parse("C5Xx2")
        self.assertEqual(caught.exception.code, "UNKNOWN_ELEMENT")
        self.assertIn("unknown element", str(caught.exception))

    def test_a_real_element_without_table_data_says_so(self) -> None:
        """An element with no naturally occurring isotope is not a typo, and must not look like one."""

        with self.assertRaises(FormulaSyntaxError) as caught:
            Formula.parse("Tc")
        self.assertEqual(caught.exception.code, "ELEMENT_WITHOUT_ISOTOPE_DATA")
        self.assertIn("Tc", str(caught.exception))

    def test_an_element_the_toolkit_has_is_accepted(self) -> None:
        """Calcium used to be refused by name; with the toolkit table it is a composition."""

        species = Formula.parse("Ca(OH)2")
        self.assertEqual(species.as_dict, {"Ca": 1, "H": 2, "O": 2})

    def test_isotope_labels_and_multipliers_are_named(self) -> None:
        for text, code in (("D2O", "ISOTOPE_LABEL_UNSUPPORTED"), ("2H2O", "MULTIPLIER_UNSUPPORTED")):
            with self.assertRaises(FormulaSyntaxError) as caught:
                Formula.parse(text)
            self.assertEqual(caught.exception.code, code, text)

    def test_a_zero_count_is_refused(self) -> None:
        with self.assertRaises(FormulaSyntaxError) as caught:
            Formula.parse("C0H4")
        self.assertEqual(caught.exception.code, "ZERO_COUNT")


class RdbeApplicability(unittest.TestCase):
    def test_silicon_contributes_like_carbon(self) -> None:
        """The old formula had no Si term: SiH4 was reported as -1 instead of 0."""

        self.assertAlmostEqual(chemistry.rdbe("SiH4"), 0.0, places=9)
        self.assertAlmostEqual(chemistry.rdbe("C2H8OSi"), 0.0, places=9)

    def test_a_silicon_composition_is_not_silently_dropped(self) -> None:
        """The silent removal: the only composition in this window used to fail the filter."""

        target = chemistry.monoisotopic_mass("C2H8OSi")
        found = chemistry.enumerate_formulas(
            target,
            5.0,
            bounds={"C": (0, 6), "H": (0, 14), "N": (0, 2), "O": (0, 3), "Si": (0, 2)},
        )
        self.assertIn("C2H8OSi", [candidate.formula for candidate in found])

    def test_a_metal_withholds_the_value_and_says_why(self) -> None:
        self.assertIsNone(chemistry.rdbe("C22H43NNaO"))
        reason = chemistry.rdbe_unavailable_reason("C22H43NNaO")
        self.assertIsNotNone(reason)
        self.assertIn("Na", str(reason))

    def test_phosphorus_is_counted_as_trivalent_and_the_convention_is_named(self) -> None:
        self.assertAlmostEqual(chemistry.rdbe("C3H9O4P"), 0.0, places=9)
        note = chemistry.rdbe_convention_note("C3H9O4P")
        self.assertIsNotNone(note)
        self.assertIn("trivalent", str(note))


class Masses(unittest.TestCase):
    def test_the_average_mass_is_the_conventional_weight(self) -> None:
        self.assertAlmostEqual(chemistry.average_mass("C9H8O4"), 180.159, places=3)

    def test_the_monoisotopic_isotope_is_the_most_abundant_one(self) -> None:
        """The IUPAC definition, not "the first entry in the mass-ordered table"."""

        for symbol, isotopes in chemistry.ISOTOPES.items():
            expected = max(isotopes, key=lambda isotope: isotope[1])
            self.assertEqual(chemistry.MONOISOTOPIC_ISOTOPES[symbol], expected, symbol)

    def test_the_monoisotopic_mass_is_the_most_abundant_isotope(self) -> None:
        """Iron: the lightest isotope is 54Fe, but the monoisotopic one is 56Fe."""

        self.assertAlmostEqual(chemistry.monoisotopic_mass("Fe"), 55.9349375, places=6)
        self.assertAlmostEqual(chemistry.average_mass("Fe"), 55.845, places=3)

    def test_an_isotope_lighter_than_the_monoisotopic_one_is_a_negative_shift(self) -> None:
        """Iron's 54Fe is two neutrons below 56Fe, so the envelope has an M-2 peak."""

        pattern = chemistry.isotope_pattern("Fe", max_shift=2)
        self.assertAlmostEqual(pattern.envelope.get(-2, 0.0), 0.05845, places=4)
        self.assertAlmostEqual(pattern.envelope.get(-1, 0.0), 0.0, places=12)
        self.assertAlmostEqual(pattern.envelope.get(0, 0.0), 0.91754, places=4)
        self.assertAlmostEqual(pattern.m_plus_1, 0.02119, places=4)

    def test_the_tool_reports_the_negative_peaks_not_only_m_plus_one_two(self) -> None:
        value = ops.op_formula({"formula": "Fe"})
        self.assertEqual(value["toolkit"], chemistry.toolkit_version())
        entry = value["results"][0]
        envelope = {peak["shift"]: peak["relativeToM0"] for peak in entry["isotopeEnvelope"]}
        self.assertAlmostEqual(envelope[-2], 0.05845 / 0.91754, places=4)
        self.assertAlmostEqual(envelope[1], 0.02119 / 0.91754, places=4)

    def test_a_charged_composition_keeps_both_forms(self) -> None:
        self.assertAlmostEqual(
            chemistry.ion_monoisotopic_mass("[C13H26NO2]+")
            - chemistry.monoisotopic_mass("C13H26NO2"),
            -chemistry.ELECTRON_MASS,
            places=12,
        )


class StateMarker(unittest.TestCase):
    def test_the_state_says_which_chemistry_rules_produced_it(self) -> None:
        state = shaping.build_state(
            peaks=[(100.0, 1.0)],
            max_peaks=20,
            spectrum_facts={},
            precision_ppm=5.0,
            adduct_hypotheses=["[M+H]+"],
            candidate_list=[],
        )
        self.assertEqual(state["chemistry_rules"], chemistry.CHEMISTRY_RULES)


class HitTables(unittest.TestCase):
    """A hit table is the other place a formula enters the judgement path."""

    HEADER = "rank,match,reverse_match,probability,name,cas,formula,mw,library,library_id,retention_index\n"

    def _load(self, formula: str):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "hits.csv"
            path.write_text(
                self.HEADER + f'1,900,900,50,"compound",50-00-0,{formula},100,mainlib,1,0\n',
                encoding="utf-8",
            )
            return candidates.load_nist_hits(path)[0]

    def test_a_hydrate_is_no_longer_merged_into_its_summed_formula(self) -> None:
        hit = self._load("C2H6O.H2O")
        self.assertFalse([note for note in hit.notes if "formula not usable" in note])
        self.assertEqual(hit.formula, "C2H8O2")
        self.assertAlmostEqual(hit.neutral_mass or 0.0, 64.052429, places=6)

    def test_a_charged_hit_formula_carries_the_ambiguity_note(self) -> None:
        hit = self._load("C13H26NO2+")
        self.assertTrue(any("charge" in note for note in hit.notes), hit.notes)
        self.assertEqual(hit.formula, "[C13H26NO]2+")

    def test_a_sodium_hit_has_no_rdbe_and_says_why(self) -> None:
        hit = self._load("C22H43NNaO")
        self.assertIsNone(hit.rdbe)
        self.assertTrue(any("RDBE not computed" in note for note in hit.notes), hit.notes)


if __name__ == "__main__":
    unittest.main()
