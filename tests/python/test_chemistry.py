"""Tests for :mod:`gate_core.chemistry`.

Every assertion here is a number a reader could check by hand from the constants in
the module, which is the point: this module is the fact source for the whole plugin,
so its values are pinned rather than merely exercised.
"""

from __future__ import annotations

import unittest

from gate_core import chemistry


class FormulaParsing(unittest.TestCase):
    def test_parses_counts_and_implicit_one(self) -> None:
        species = chemistry.Formula.parse("C5H2Cl3N")
        self.assertEqual(
            species.as_dict, {"C": 5, "H": 2, "Cl": 3, "N": 1}
        )

    def test_renders_in_hill_notation(self) -> None:
        species = chemistry.Formula.parse("Cl3NC5H2")
        self.assertEqual(str(species), "C5H2Cl3N")

    def test_renders_omits_a_count_of_one(self) -> None:
        self.assertEqual(str(chemistry.Formula.parse("CH4O")), "CH4O")
        self.assertEqual(str(chemistry.Formula.parse("C1H4O1")), "CH4O")

    def test_rejects_an_unknown_element(self) -> None:
        with self.assertRaises(ValueError) as caught:
            chemistry.Formula.parse("C5Xx2")
        self.assertIn("unknown element", str(caught.exception))

    def test_rejects_trailing_text(self) -> None:
        with self.assertRaises(ValueError):
            chemistry.Formula.parse("C5H2)")

    def test_rejects_a_zero_count(self) -> None:
        with self.assertRaises(ValueError):
            chemistry.Formula.parse("C0H4")

    def test_rejects_an_empty_formula(self) -> None:
        with self.assertRaises(ValueError):
            chemistry.Formula.parse("   ")

    def test_strips_spaces_and_commas(self) -> None:
        self.assertEqual(
            chemistry.Formula.parse(" C5 H2, Cl3 N ").as_dict,
            {"C": 5, "H": 2, "Cl": 3, "N": 1},
        )


class MonoisotopicMass(unittest.TestCase):
    def test_methane_is_16_da(self) -> None:
        self.assertAlmostEqual(chemistry.monoisotopic_mass("CH4"), 16.0313, places=3)

    def test_benzene_is_78_da(self) -> None:
        self.assertAlmostEqual(chemistry.monoisotopic_mass("C6H6"), 78.0470, places=3)

    def test_the_trichloropyridine_hit_from_the_poc(self) -> None:
        """The sample POC hit: C5H2Cl3N, Mw 181 in the NIST table.

        The comparison is loose on purpose. The library's ``Mw`` and the POC's
        ``180.88`` are nominal masses from unit-resolution data, so they can only be
        asked to agree to about a tenth of a dalton — asserting millidalton accuracy
        against a nominal number would be asserting something the data never claimed.
        """

        mass = chemistry.monoisotopic_mass("C5H2Cl3N")
        self.assertAlmostEqual(mass, 180.93, delta=0.05)
        self.assertAlmostEqual(mass, 181.0, delta=0.5)

    def test_accepts_a_parsed_formula(self) -> None:
        species = chemistry.Formula.parse("C6H6")
        self.assertAlmostEqual(
            chemistry.monoisotopic_mass(species), chemistry.monoisotopic_mass("C6H6")
        )


class MassError(unittest.TestCase):
    def test_sign_is_positive_when_the_measurement_is_heavier(self) -> None:
        self.assertAlmostEqual(chemistry.mass_error_ppm(101.0, 100.0), 10000.0, places=6)

    def test_is_antisymmetric(self) -> None:
        heavier = chemistry.mass_error_ppm(100.001, 100.0)
        lighter = chemistry.mass_error_ppm(99.999, 100.0)
        self.assertAlmostEqual(heavier, -lighter, places=9)

    def test_a_perfect_match_is_zero(self) -> None:
        self.assertEqual(chemistry.mass_error_ppm(180.9260, 180.9260), 0.0)

    def test_refuses_a_zero_theoretical_mass(self) -> None:
        with self.assertRaises(ValueError):
            chemistry.mass_error_ppm(10.0, 0.0)

    def test_one_ppm_at_mz_200_is_two_ten_thousandths(self) -> None:
        """The arithmetic behind the accuracy table in the design document."""

        self.assertAlmostEqual(200.0 * 1e-6, 0.0002, places=9)
        self.assertAlmostEqual(200.0 * 10e-6, 0.002, places=9)


class Adducts(unittest.TestCase):
    def test_known_adduct_shifts(self) -> None:
        self.assertAlmostEqual(chemistry.adduct_mass("[M+H]+")[0], 1.00728, places=5)
        self.assertEqual(chemistry.adduct_mass("[M+H]+")[1], 1)

    def test_protonated_benzene_precursor(self) -> None:
        """C6H6 = 78.0470; [M+H]+ is therefore near m/z 79.0543."""

        mass = chemistry.neutral_mass_from_precursor(79.0543, "[M+H]+")
        self.assertAlmostEqual(mass, 78.0470, places=3)

    def test_a_protonated_precursor_recovers_its_own_neutral_mass(self) -> None:
        neutral = chemistry.monoisotopic_mass("C5H2Cl3N")
        precursor = neutral + chemistry.PROTON_MASS
        self.assertAlmostEqual(
            chemistry.neutral_mass_from_precursor(precursor, "[M+H]+"), neutral, places=9
        )

    def test_an_unknown_adduct_is_an_error(self) -> None:
        with self.assertRaises(ValueError):
            chemistry.adduct_mass("[2M+H]+")


class RingAndDoubleBondEquivalent(unittest.TestCase):
    def test_benzene_is_four(self) -> None:
        self.assertAlmostEqual(chemistry.rdbe("C6H6"), 4.0, places=9)

    def test_methane_is_zero(self) -> None:
        self.assertAlmostEqual(chemistry.rdbe("CH4"), 0.0, places=9)

    def test_halogens_count_as_hydrogen(self) -> None:
        """Chlorobenzene C6H5Cl has the same ring count as benzene, not one more."""

        self.assertAlmostEqual(chemistry.rdbe("C6H5Cl"), 4.0, places=9)

    def test_trivalent_nitrogen_adds_a_half(self) -> None:
        """Pyridine C5H5N: 5 - 5/2 + 1/2 + 1 = 4."""

        self.assertAlmostEqual(chemistry.rdbe("C5H5N"), 4.0, places=9)

    def test_the_poc_hit_is_a_whole_number(self) -> None:
        """C5H2Cl3N: 5 - (2+3)/2 + 1/2 + 1 = 4."""

        self.assertAlmostEqual(chemistry.rdbe("C5H2Cl3N"), 4.0, places=9)

    def test_a_saturated_chain_is_zero(self) -> None:
        self.assertAlmostEqual(chemistry.rdbe("C6H14"), 0.0, places=9)

    def test_an_impossible_formula_goes_negative(self) -> None:
        self.assertLess(chemistry.rdbe("C2H20"), 0.0)


class IsotopePattern(unittest.TestCase):
    """Intensities are relative to the monoisotopic peak, which is itself < 1.

    The expected values are hand calculations from the constants in
    :mod:`gate_core.chemistry`, term by term. Two traps are pinned here because the
    first implementation fell into both:

    * the atoms that do *not* change must keep the monoisotopic abundance, so
      ``M+1 / M`` is not "1.1 % per carbon";
    * a heavy isotope belongs to a *specific* isotope, so a single 34S makes an M+2
      peak even though "one heavy sulfur atom" sounds like M+1. Sulfur needs an
      isotope-subset enumeration, not a count of heavy atoms.
    """

    def test_dichloromethane_matches_the_hand_calculation(self) -> None:
        """CH2Cl2 at the default depth: M+0 = 0.5680, M+1 = 0.006274, M+2 = 0.36307.

        The instructive number is the ratio, not the absolute one. Two chlorines make
        M+0 a minority peak, so ``M+1 / M+0`` is only 1.1 % — far below the "about
        1.1 % per carbon" rule of thumb, because that rule is stated for molecules
        whose monoisotopic peak is essentially the whole molecule. Both chlorine
        atoms contribute to M+2, which is why M+2 is 63.9 % of M+0.
        """

        pattern = chemistry.isotope_pattern("CH2Cl2")
        self.assertAlmostEqual(pattern.envelope[0], 0.5679856, places=6)
        self.assertAlmostEqual(pattern.m_plus_1, 0.0062738, places=6)
        self.assertAlmostEqual(pattern.m_plus_2, 0.3630685, places=6)
        self.assertAlmostEqual(pattern.m_plus_1 / pattern.envelope[0], 0.011046, places=5)
        self.assertAlmostEqual(pattern.m_plus_2 / pattern.envelope[0], 0.639221, places=5)

    def test_the_envelope_sums_to_almost_one(self) -> None:
        """A closed-form check on the whole computation, not on one term.

        With enough shift depth and a high enough substitution cap the envelope closes:
        what is left over is the weight of compositions above ``max_shift`` neutrons,
        which is what the defaults truncate.
        """

        for formula, depth, substitutions in (
            ("C6H6", 8, 8),
            ("C2H6S", 8, 8),
            ("CH2Cl2", 8, 8),
            ("C6H5Br", 6, 6),
            ("C5H2Cl3N", 8, 8),
        ):
            with self.subTest(formula=formula):
                pattern = chemistry.isotope_pattern(
                    formula, max_shift=depth, max_substitutions=substitutions
                )
                self.assertAlmostEqual(sum(pattern.envelope.values()), 1.0, places=4)

    def test_the_substitution_cap_truncates_without_rescaling_the_ratio(self) -> None:
        """The cap decides which choices exist, never how they are weighted.

        It truncates the tail on M+3 and above, so it moves the envelope's total weight
        and nothing else: the M+1/M+0 ratio is the same at every cap. Reading the cap as
        part of the binomial's ``n`` is exactly the mistake this pins — it made every
        substitution weight too small by ``n / min(n, cap)``.
        """

        # The default cap (== max_shift) leaves essentially nothing out of this envelope.
        default = chemistry.isotope_pattern("C6H6", max_shift=4)
        self.assertLess(1.0 - sum(default.envelope.values()), 1e-6)

        # A genuinely tight cap does truncate: one substitution cannot carry the tail.
        tight = chemistry.isotope_pattern("C6H6", max_shift=4, max_substitutions=1)
        self.assertGreater(1.0 - sum(tight.envelope.values()), 0.001)

        # ... and the ratio it is compared on does not move at all.
        ratios = {
            cap: (
                lambda p: p.m_plus_1 / p.envelope[0]
            )(chemistry.isotope_pattern("C6H6", max_shift=4, max_substitutions=cap))
            for cap in (1, 2, 4, 200)
        }
        for cap, ratio in ratios.items():
            with self.subTest(cap=cap):
                self.assertAlmostEqual(ratio, ratios[4], places=9)
        self.assertAlmostEqual(ratios[4], 0.065584, places=5)

    def test_a_substitution_cap_below_one_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            chemistry.isotope_pattern("C6H6", max_substitutions=0)

    def test_two_chlorines_make_the_second_peak_the_tallest(self) -> None:
        """The diagnostic fact about a dichlorinated compound: M+2 dominates M+1."""

        pattern = chemistry.isotope_pattern("CH2Cl2")
        self.assertGreater(pattern.m_plus_2, 8 * pattern.m_plus_1)

    def test_m_plus_one_grows_with_carbon_count(self) -> None:
        one = chemistry.isotope_pattern("CH4", max_shift=8, max_substitutions=8)
        six = chemistry.isotope_pattern("C6H14", max_shift=8, max_substitutions=8)
        self.assertGreater(six.m_plus_1, one.m_plus_1)
        # M+1 / M+0 is the familiar "about 1.1 % per carbon".
        self.assertAlmostEqual(one.m_plus_1 / one.envelope[0], 0.011276, places=5)
        self.assertAlmostEqual(six.m_plus_1 / six.envelope[0], 0.066505, places=5)

    def test_m_plus_one_is_one_substitution_per_atom_not_per_cap(self) -> None:
        """The counterexample for the multinomial weight, pinned as a ratio.

        Each element's M+1 term carries a factor of ``C(n, 1) = n``, the number of atoms
        that could be the heavy one. Weighting by ``min(n, max_substitutions)`` instead
        shrank it by ``n / min(n, 4)``, which left every carbon- or hydrogen-rich formula
        far too small: caffeine came out at 0.0591 where 0.1032 is right, and
        C60H122O6 at 0.0452 where 0.6653 is right. These four ratios are the closed
        form ``sum(comb(n,1) * a1 * mono**(n-1)) / prod(mono**n)``, computed
        independently of this module.
        """

        for formula, expected in (
            ("C6H6", 0.065584),
            ("C8H10N4O2", 0.103212),
            ("C6H12O6", 0.068560),
            ("C9H8O4", 0.099785),
        ):
            with self.subTest(formula=formula):
                pattern = chemistry.isotope_pattern(formula)
                self.assertAlmostEqual(
                    pattern.m_plus_1 / pattern.envelope[0], expected, places=5
                )

    def test_the_envelope_is_a_probability_distribution(self) -> None:
        """Absolute probabilities, so the envelope closes even at the default cap.

        The same defect that shrank M+1 also left every element's option weights short of
        one, and with it the envelope: caffeine summed to 0.9572, C21H34O6 to 0.8260 and
        C60H122O6 to 0.5375. The residue that is left now is a different quantity — the
        weight of compositions above ``max_shift`` neutrons, which is what ``max_shift``
        is for and which no substitution cap recovers (C60H122O6 keeps 9e-4 of it). Each
        formula's residue is pinned so a future change to either cap has to face it.
        """

        for formula, residue in (
            ("C8H10N4O2", 9.4e-7),
            ("C21H34O6", 3.5e-5),
            ("C6H12O6", 4.6e-6),
            ("C9H8O4", 3.3e-6),
            ("C60H122O6", 9.0e-4),
        ):
            with self.subTest(formula=formula):
                pattern = chemistry.isotope_pattern(formula)
                gap = 1.0 - sum(pattern.envelope.values())
                self.assertLess(gap, residue * 1.5)
                self.assertGreater(gap, residue * 0.5)

    def test_a_single_34s_sulfur_makes_an_m_plus_two_peak(self) -> None:
        """C2H6S: the 34S term alone is 4.2 % of M+0, so M+2/M+1 is about 1.5.

        This is the assertion that fails if heavy isotopes are treated as "k heavy
        atoms of this element": 33S and 34S are different isotopes, and a single
        sulfur atom can only carry one of them.
        """

        pattern = chemistry.isotope_pattern("C2H6S")
        self.assertAlmostEqual(pattern.envelope[0], 0.9284528, places=6)
        self.assertAlmostEqual(pattern.m_plus_1, 0.0281576, places=6)
        self.assertAlmostEqual(pattern.m_plus_2, 0.0422465, places=6)
        self.assertAlmostEqual(pattern.m_plus_2 / pattern.m_plus_1, 1.5004, places=3)

    def test_bromine_gives_a_near_equal_pair_two_daltons_apart(self) -> None:
        """Br is the element whose M+2 approaches M+1, and it sits at +2, not +1."""

        pattern = chemistry.isotope_pattern("C6H5Br", max_shift=6)
        self.assertAlmostEqual(pattern.m_plus_1, 0.0310942, places=6)
        self.assertAlmostEqual(pattern.m_plus_2, 0.4628632, places=6)

    def test_a_single_chlorine_is_a_third_at_m_plus_two(self) -> None:
        pattern = chemistry.isotope_pattern("C6H5Cl", max_shift=6)
        self.assertAlmostEqual(pattern.m_plus_1, 0.0464849, places=6)
        self.assertAlmostEqual(pattern.m_plus_2, 0.2282028, places=6)

    def test_three_chlorines_produce_the_observed_poc_envelope(self) -> None:
        """The sample POC spectrum shows 180.88 : 182.88 : 184.87 ≈ 40 : 39 : 13.

        The diagnostic content is the *ratio*, not the absolute values: the POC
        normalised to its base peak while these intensities are relative to the
        monoisotopic peak, which is a minority species here (41 %). What has to hold
        is a tall M+2 and a still-substantial M+4, which is what three chlorines do
        and what no chlorine-free composition does.
        """

        pattern = chemistry.isotope_pattern("C5H2Cl3N", max_shift=8)
        self.assertGreater(pattern.m_plus_2 / pattern.m_plus_1, 10.0)
        self.assertGreater(pattern.m_plus_2 / pattern.envelope[0], 0.9)
        ratio_4_over_2 = pattern.envelope[4] / pattern.m_plus_2
        self.assertGreater(ratio_4_over_2, 0.25)
        self.assertLess(ratio_4_over_2, 0.4)

    def test_a_single_isotope_element_does_not_disturb_the_envelope(self) -> None:
        """P and I have one stable isotope, so M+1/M+0 is fixed by the carbon count.

        C6H5, C6H5P and C6H5I share that ratio because all three are five-carbon
        aromatics; what changes is the absolute scale, since each adds a different
        monoisotopic mass. This is the isotope-side statement of "a single-isotope
        element only scales M+0".
        """

        plain = chemistry.isotope_pattern("C6H5", max_shift=8, max_substitutions=8)
        with_p = chemistry.isotope_pattern("C6H5P", max_shift=8, max_substitutions=8)
        with_i = chemistry.isotope_pattern("C6H5I", max_shift=8, max_substitutions=8)
        expected = 0.065469
        for pattern in (plain, with_p, with_i):
            self.assertAlmostEqual(pattern.m_plus_1 / pattern.envelope[0], expected, places=5)

    def test_deeper_shifts_are_available_when_asked_for(self) -> None:
        shallow = chemistry.isotope_pattern("C5H2Cl3N", max_shift=2)
        deep = chemistry.isotope_pattern("C5H2Cl3N", max_shift=4)
        self.assertNotIn(4, shallow.envelope)
        self.assertIn(4, deep.envelope)

    def test_the_dictionary_form_is_serialisable(self) -> None:
        value = chemistry.isotope_pattern("C6H6").as_dict()
        self.assertEqual(set(value), {"m_plus_1", "m_plus_2"})

    def test_the_observed_form_is_relative_to_the_monoisotopic_peak(self) -> None:
        """The scale ``isotope_observed`` is in, pinned as a ratio.

        ``as_dict`` returns absolute probabilities, whose denominator is the whole
        envelope. ``isotope_observed`` is read off a peak list relative to the M+0 peak,
        so handing it the absolute form inflates every apparent mismatch by
        ``1 / P(M+0)`` — 1.113x on caffeine, 1.414x on C22H38OS2. These two ratios are
        also what the closed-form multinomial gives; the values are not derived here.
        """

        for formula, expected in (
            ("C6H6", 0.065584),
            ("C8H10N4O2", 0.103212),
        ):
            with self.subTest(formula=formula):
                pattern = chemistry.isotope_pattern(formula)
                ratios = pattern.as_observed_ratios()
                self.assertAlmostEqual(ratios["m_plus_1"], expected, places=5)
                # The absolute form is untouched, and the two differ only by P(M+0).
                self.assertAlmostEqual(
                    ratios["m_plus_1"] * pattern.envelope[0], pattern.m_plus_1, places=12
                )
                self.assertNotAlmostEqual(
                    pattern.as_dict()["m_plus_1"], ratios["m_plus_1"], places=3
                )

    def test_the_enumerated_form_carries_the_same_scale_as_the_state(self) -> None:
        """Same key name, same meaning: ``EnumeratedFormula.as_dict`` is not absolute."""

        target = chemistry.monoisotopic_mass("C6H6")
        best = min(
            chemistry.enumerate_formulas(target, 1.0, elements=["C", "H"]),
            key=lambda candidate: abs(candidate.neutral_mass - target),
        )
        self.assertEqual(best.formula, "C6H6")
        self.assertAlmostEqual(
            best.as_dict()["isotope_theory"]["m_plus_1"], 0.065584, places=5
        )


class Enumeration(unittest.TestCase):
    def test_finds_the_known_formula_from_its_exact_mass(self) -> None:
        target = chemistry.monoisotopic_mass("C5H2Cl3N")
        found = chemistry.enumerate_formulas(target, 3.0)
        self.assertIn("C5H2Cl3N", [candidate.formula for candidate in found])

    def test_every_candidate_is_inside_the_window(self) -> None:
        target = chemistry.monoisotopic_mass("C6H6")
        found = chemistry.enumerate_formulas(target, 5.0, elements=["C", "H"])
        for candidate in found:
            self.assertLessEqual(abs(chemistry.mass_error_ppm(target, candidate.neutral_mass)), 5.0)

    def test_results_are_sorted_by_distance_from_the_target(self) -> None:
        target = chemistry.monoisotopic_mass("C6H6")
        found = chemistry.enumerate_formulas(target, 20.0, elements=["C", "H"])
        distances = [abs(candidate.neutral_mass - target) for candidate in found]
        self.assertEqual(distances, sorted(distances))

    def test_a_tighter_window_admits_no_more_than_a_wider_one(self) -> None:
        target = chemistry.monoisotopic_mass("C6H6")
        tight = chemistry.enumerate_formulas(target, 1.0, elements=["C", "H"])
        wide = chemistry.enumerate_formulas(target, 20.0, elements=["C", "H"])
        self.assertLessEqual(len(tight), len(wide))

    def test_requiring_a_whole_number_rdbe_removes_radical_compositions(self) -> None:
        target = chemistry.monoisotopic_mass("C6H6")
        loose = chemistry.enumerate_formulas(target, 5.0, elements=["C", "H"])
        strict = chemistry.enumerate_formulas(
            target, 5.0, elements=["C", "H"], require_integer_rdbe=True
        )
        self.assertLessEqual(len(strict), len(loose))
        for candidate in strict:
            self.assertAlmostEqual(candidate.rdbe, round(candidate.rdbe), places=6)

    def test_refuses_a_unit_resolution_tolerance(self) -> None:
        with self.assertRaises(ValueError) as caught:
            chemistry.enumerate_formulas(200.0, 0.0)
        self.assertIn("mass accuracy", str(caught.exception))

    def test_refuses_an_unusable_target_mass(self) -> None:
        with self.assertRaises(ValueError):
            chemistry.enumerate_formulas(0.0, 3.0)

    def test_refuses_an_unknown_element(self) -> None:
        with self.assertRaises(ValueError):
            chemistry.enumerate_formulas(100.0, 3.0, elements=["C", "Xx"])

    def test_refuses_rather_than_running_forever(self) -> None:
        """The budget refusal has its own type, so a caller can say what it means.

        ``EnumerationBudgetExceeded`` means "the search did not finish" — not "the window is
        empty". Reporting the two with one code turns a missing answer into a wrong one.
        """

        with self.assertRaises(chemistry.EnumerationBudgetExceeded) as caught:
            chemistry.enumerate_formulas(5000.0, 2000.0, max_combinations=1000)
        self.assertIn("compositions", str(caught.exception))
        self.assertEqual(caught.exception.max_combinations, 1000)
        self.assertGreater(caught.exception.neutral_mass, 0.0)
        self.assertGreater(caught.exception.tolerance_ppm, 0.0)

    def test_the_stats_separate_the_window_from_the_chemistry_filter(self) -> None:
        """108 compositions are inside this window; the RDBE filter removes 95 of them.

        Fifty-one fall outside the RDBE window and forty-four contain sodium, for which
        the value is withheld — a sodium salt would not be the [M+H]+ ion of this
        precursor, and the old formula gave those a number that only looked like a
        plausibility test. These are the numbers the C6 record is built on, pinned here
        so a change to the default RDBE window or to the filter order cannot pass
        silently.
        """

        stats: dict = {}
        found = chemistry.enumerate_formulas(194.0812235, 5.0, stats=stats)
        self.assertEqual(len(found), 13)
        self.assertEqual(stats["compositions_in_window"], 108)
        self.assertEqual(stats["dropped_by_rdbe_window"], 51)
        self.assertEqual(stats["dropped_by_integer_rdbe"], 0)
        self.assertEqual(stats["dropped_by_undefined_rdbe"], 44)
        self.assertEqual(stats["kept"], 13)
        self.assertEqual(stats["rdbe_window"], [-0.5, 40.0])
        self.assertGreater(stats["combinations_visited"], 0)
        self.assertEqual(stats["max_combinations"], 5_000_000)

    def test_a_zero_max_element_costs_no_nodes(self) -> None:
        """``(0, 0)`` must mean "exclude", in cost as well as in chemistry.

        An element whose maximum is 0 can add nothing, but a naive walk still visits a node for
        it at every level — six of them made a 1.4 M-node search into a 5 M-node refusal. The
        two tables below describe the same search and must therefore agree exactly.
        """

        with_zeros = {**{symbol: (0, 0) for symbol in chemistry.DEFAULT_BOUNDS},
                      "C": (1, 40), "H": (0, 80), "N": (0, 8), "O": (0, 12),
                      "P": (0, 2), "S": (0, 2)}
        only_six = {"C": (1, 40), "H": (0, 80), "N": (0, 8), "O": (0, 12),
                    "P": (0, 2), "S": (0, 2)}
        zero_stats: dict = {}
        six_stats: dict = {}
        zero_found = chemistry.enumerate_formulas(382.23573, 5.0, bounds=with_zeros, stats=zero_stats)
        six_found = chemistry.enumerate_formulas(382.23573, 5.0, bounds=only_six, stats=six_stats)
        self.assertEqual(
            [candidate.formula for candidate in zero_found],
            [candidate.formula for candidate in six_found],
        )
        self.assertEqual(zero_stats["combinations_visited"], six_stats["combinations_visited"])
        self.assertLessEqual(zero_stats["combinations_visited"], 5_000_000)
        self.assertIn("C21H34O6", [candidate.formula for candidate in zero_found])

    def test_the_walk_order_changes_the_cost_not_the_result(self) -> None:
        """A5: two element orders, one window — bit-identical candidates.

        ``assertEqual`` on the floats, not ``assertAlmostEqual``: the point of recomputing the
        leaf mass from the formula is that the recorded numbers stop depending on the order the
        elements were added in. A tolerance here would hide exactly the defect this pins.
        """

        old_order = list(chemistry.DEFAULT_BOUNDS)
        new_order = sorted(
            chemistry.DEFAULT_BOUNDS, key=lambda symbol: -chemistry.MONOISOTOPIC_MASS[symbol]
        )
        for target in (194.0812235, 223.99272):
            with self.subTest(target=target):
                old = {
                    candidate.formula: candidate
                    for candidate in chemistry.enumerate_formulas(
                        target, 5.0, elements=old_order, max_combinations=50_000_000
                    )
                }
                new = {
                    candidate.formula: candidate
                    for candidate in chemistry.enumerate_formulas(target, 5.0, elements=new_order)
                }
                self.assertEqual(set(old), set(new))
                for formula, candidate in old.items():
                    other = new[formula]
                    self.assertEqual(candidate.neutral_mass, other.neutral_mass)
                    self.assertEqual(candidate.rdbe, other.rdbe)
                    self.assertEqual(candidate.isotope.m_plus_1, other.isotope.m_plus_1)
                    self.assertEqual(candidate.isotope.m_plus_2, other.isotope.m_plus_2)

    def test_the_heavier_first_order_reaches_past_the_old_boundary(self) -> None:
        """The default order refused at 224 Da; the new one finishes, and still stops at 254."""

        found = chemistry.enumerate_formulas(223.99272, 5.0)
        self.assertEqual(len(found), 114)
        self.assertEqual(len(chemistry.enumerate_formulas(252.0, 5.0)), 222)
        with self.assertRaises(chemistry.EnumerationBudgetExceeded):
            chemistry.enumerate_formulas(254.0, 5.0)

    def test_the_visit_counts_are_the_measured_ones(self) -> None:
        """Pin the cost: a different order or a lost prune shows up here first."""

        first: dict = {}
        second: dict = {}
        chemistry.enumerate_formulas(194.0812235, 5.0, stats=first)
        chemistry.enumerate_formulas(223.99272, 5.0, stats=second)
        self.assertEqual(first["combinations_visited"], 743_487)
        self.assertEqual(second["combinations_visited"], 2_047_622)
        self.assertEqual(first["element_order"][0], "I", "heavy atoms must be visited first")
        self.assertEqual(len(first["element_order"]), len(chemistry.DEFAULT_BOUNDS))

    def test_a_leaf_mass_is_recomputed_from_its_formula(self) -> None:
        """The recorded mass must be the formula's, not the running total's.

        Before A5 the two differed by up to ~6e-14 Da, and the running total moved with the
        walk order. They are now the same number, so a reader who re-derives the mass from the
        formula string gets the value in the archive.
        """

        found = chemistry.enumerate_formulas(194.0812235, 5.0)
        for candidate in found:
            self.assertEqual(candidate.neutral_mass, chemistry.monoisotopic_mass(candidate.formula))

    def test_the_prune_slack_is_far_above_float_noise(self) -> None:
        """The margin that keeps membership a function of the composition, not of the order."""

        self.assertGreaterEqual(chemistry.PRUNE_SLACK, 1e-12)
        self.assertLess(chemistry.PRUNE_SLACK, 1e-6)

    def test_candidates_carry_their_computed_numbers(self) -> None:
        target = chemistry.monoisotopic_mass("C6H6")
        found = chemistry.enumerate_formulas(target, 1.0, elements=["C", "H"])
        best = min(found, key=lambda candidate: abs(candidate.neutral_mass - target))
        self.assertEqual(best.formula, "C6H6")
        self.assertAlmostEqual(best.rdbe, 4.0, places=9)
        self.assertAlmostEqual(best.isotope.m_plus_1, 0.0614426, places=6)
        self.assertEqual(best.as_dict()["formula"], "C6H6")


class BoundsTable(unittest.TestCase):
    """The user-facing element ranges: overlay semantics, and refusals by name."""

    def test_no_table_is_the_default_table(self) -> None:
        self.assertEqual(chemistry.bounds_over_defaults(None), dict(chemistry.DEFAULT_BOUNDS))

    def test_an_override_keeps_every_element_it_does_not_mention(self) -> None:
        """Forgetting an element must make the search wider, never narrower."""

        effective = chemistry.bounds_over_defaults({"H": [0, 40]})
        self.assertEqual(effective["H"], (0, 40))
        for symbol, default in chemistry.DEFAULT_BOUNDS.items():
            if symbol != "H":
                self.assertEqual(effective[symbol], default)

    def test_a_whole_float_count_is_accepted(self) -> None:
        """Tool arguments arrive as JSON numbers, where 40 may well be 40.0."""

        self.assertEqual(chemistry.bounds_over_defaults({"C": [1.0, 40.0]})["C"], (1, 40))

    def test_an_unusable_table_is_refused_by_name(self) -> None:
        cases = {
            "unknown element": ({"Xx": [0, 1]}, "Xx"),
            "min above max": ({"C": [2, 1]}, "greater than max"),
            "not a pair": ({"C": [1]}, "exactly two"),
            "not numbers": ({"C": ["a", 1]}, "whole number"),
            "negative": ({"C": [-1, 1]}, "negative"),
            "absurd ceiling": ({"C": [0, 100_000]}, "ceiling"),
            "not a mapping": ("C1-60", "mapping"),
        }
        for label, (bounds, needle) in cases.items():
            with self.subTest(label=label):
                with self.assertRaises(ValueError) as caught:
                    chemistry.bounds_over_defaults(bounds)
                self.assertIn(needle, str(caught.exception))

    def test_the_rendered_table_is_one_stable_line(self) -> None:
        text = chemistry.bounds_text(chemistry.bounds_over_defaults({"H": [0, 40]}))
        self.assertIn("H0-40", text)
        self.assertIn("C1-60", text)
        self.assertNotIn("\n", text)


class EnumerationFromPrecursor(unittest.TestCase):
    def test_recovers_the_formula_of_a_protonated_ion(self) -> None:
        neutral = chemistry.monoisotopic_mass("C5H2Cl3N")
        precursor = neutral + chemistry.PROTON_MASS
        found = chemistry.enumerate_from_precursor(precursor, 3.0, adducts=["[M+H]+"])
        self.assertIn("C5H2Cl3N", [candidate.formula for candidate in found])

    def test_every_hypothesis_is_reported_even_though_one_is_closest(self) -> None:
        neutral = chemistry.monoisotopic_mass("C5H2Cl3N")
        precursor = neutral + chemistry.PROTON_MASS
        found = chemistry.enumerate_from_precursor(precursor, 3.0)
        by_formula = {candidate.formula: candidate for candidate in found}
        target = by_formula["C5H2Cl3N"]
        self.assertEqual(
            set(target.mass_error_ppm_by_adduct),
            {label for label, _shift, _charge in chemistry.ADDUCTS},
        )
        self.assertAlmostEqual(target.mass_error_ppm_by_adduct["[M+H]+"], 0.0, places=6)
        self.assertGreater(
            abs(target.mass_error_ppm_by_adduct["[M+Na]+"]), 1000.0
        )

    def test_a_composition_reachable_twice_appears_once(self) -> None:
        precursor = 79.0543
        found = chemistry.enumerate_from_precursor(precursor, 5.0)
        formulas = [candidate.formula for candidate in found]
        self.assertEqual(len(formulas), len(set(formulas)))

    def test_results_are_sorted_by_their_best_hypothesis(self) -> None:
        precursor = 79.0543
        found = chemistry.enumerate_from_precursor(precursor, 5.0)
        errors = [
            min(abs(value) for value in candidate.mass_error_ppm_by_adduct.values())
            for candidate in found
        ]
        self.assertEqual(errors, sorted(errors))

    def test_refuses_without_a_mass_accuracy(self) -> None:
        with self.assertRaises(ValueError) as caught:
            chemistry.enumerate_from_precursor(200.0, 0.0)
        self.assertIn("ppm", str(caught.exception))


class AdductTable(unittest.TestCase):
    """Every adduct shift is pinned against its own derivation.

    These shifts are facts, and a wrong one moves every mass error in a run while nothing
    else fails: the table is used, never checked. One shift that is a whole proton too
    heavy puts every candidate of that run ~5000 ppm away from its true mass error, which
    reads as a confident rejection rather than as a bug.
    """

    def _derivations(self) -> dict[str, float]:
        electron = chemistry.ELECTRON_MASS
        hydrogen = chemistry.MONOISOTOPIC_MASS["H"]
        nitrogen = chemistry.MONOISOTOPIC_MASS["N"]
        return {
            "[M]+": -electron,
            "[M+H]+": chemistry.PROTON_MASS,
            "[M+Na]+": 22.98976928 - electron,
            "[M+NH4]+": nitrogen + 4 * hydrogen - electron,
            "[M+K]+": 38.96370649 - electron,
            "[M-H]-": -chemistry.PROTON_MASS,
        }

    def _shifts(self) -> dict[str, float]:
        return {label: shift for label, shift, _charge in chemistry.ADDUCTS}

    def test_every_shift_matches_its_derivation(self) -> None:
        shifts = self._shifts()
        for label, expected in self._derivations().items():
            self.assertIn(label, shifts)
            self.assertAlmostEqual(shifts[label], expected, places=9, msg=label)

    def test_every_shift_round_trips_to_the_neutral_mass(self) -> None:
        neutral = chemistry.monoisotopic_mass("C8H10N4O2")
        for label, shift in self._shifts().items():
            recovered = chemistry.neutral_mass_from_precursor(neutral + shift, label)
            self.assertAlmostEqual(recovered, neutral, places=6, msg=label)
            self.assertAlmostEqual(
                chemistry.mass_error_ppm(neutral, recovered), 0.0, places=6, msg=label
            )

    def test_the_ammonium_adduct_is_nh4_and_not_nh5(self) -> None:
        shifts = self._shifts()
        self.assertAlmostEqual(shifts["[M+NH4]+"], 18.0338255, places=6)
        neutral = chemistry.monoisotopic_mass("C8H10N4O2")
        recovered = chemistry.neutral_mass_from_precursor(
            neutral + shifts["[M+NH4]+"], "[M+NH4]+"
        )
        self.assertLess(abs(chemistry.mass_error_ppm(neutral, recovered)), 0.01)

    def test_the_radical_cation_is_lighter_by_one_electron(self) -> None:
        shifts = self._shifts()
        self.assertAlmostEqual(shifts["[M]+"], -chemistry.ELECTRON_MASS, places=9)
        self.assertLess(shifts["[M]+"], 0.0)


if __name__ == "__main__":
    unittest.main()
