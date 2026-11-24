"""Tests for evidence availability.

The rule under test is the one that a real defect produced: a measurement that is **not
possible** on a given kind of data must be reported as not available, never as a number.
The defect it comes from compared a candidate's theoretical precursor isotope envelope
against an MS2 product-ion spectrum, found nothing at those m/z values, and rejected the
candidate for "isotope mismatch" - a mismatch that happens for every candidate, so it
carried no information, and it still decided a verdict.
"""

from __future__ import annotations

import unittest

from gate_core import spectrum


def ms1(*, precursor_in_list: bool = True) -> spectrum.Spectrum:
    """A small MS1 peak list with the precursor as the base peak, or without it."""

    mz = [100.0, 150.0, 200.0]
    intensity = [10.0, 5.0, 100.0]
    if not precursor_in_list:
        # Precursor at 260 is simply absent from the scan: the EI case.
        return spectrum.Spectrum(mz=mz, intensity=intensity, ms_level=1)
    return spectrum.Spectrum(mz=[200.100, 201.103, 100.0], intensity=[100.0, 8.6, 5.0], ms_level=1)


def ms2() -> spectrum.Spectrum:
    """A product-ion scan: most peaks below the precursor, as a real one looks."""

    return spectrum.Spectrum(
        mz=[62.93, 103.96, 144.98, 146.99],
        intensity=[159.0, 100.0, 20.9, 1.0],
        ms_level=2,
    )


class ProductIonSpectra(unittest.TestCase):
    def test_the_level_decides_the_case(self) -> None:
        self.assertTrue(ms2().is_product_ion_spectrum)
        self.assertFalse(ms1().is_product_ion_spectrum)

    def test_an_unset_level_is_not_a_product_ion_spectrum(self) -> None:
        """Unknown means unset, and the caller is warned separately rather than guessed at."""

        unknown = spectrum.Spectrum(mz=[100.0], intensity=[1.0])
        self.assertFalse(unknown.is_product_ion_spectrum)

    def test_isotope_is_unavailable_on_ms2(self) -> None:
        """The whole point: no isotope number is produced for a product-ion spectrum."""

        evidence = ms2().evidence_availability(precision_ppm=10.0, precursor_mz=144.982)
        self.assertEqual(evidence["isotope"]["status"], "not_available")
        self.assertIn("MS2", evidence["isotope"]["reason"])
        self.assertIn("fragment", evidence["isotope"]["reason"])

    def test_mass_stays_available_on_ms2(self) -> None:
        """A precursor mass error is still meaningful; only the isotope envelope is not."""

        evidence = ms2().evidence_availability(precision_ppm=10.0, precursor_mz=144.982)
        self.assertEqual(evidence["mass"]["status"], "available")

    def test_fragmentation_is_declared_not_computed(self) -> None:
        evidence = ms2().evidence_availability(precision_ppm=10.0, precursor_mz=144.982)
        self.assertEqual(evidence["fragmentation"]["status"], "not_computed")


class UnsetLevelAmbiguity(unittest.TestCase):
    def test_a_product_ion_shaped_peak_list_raises_a_caveat(self) -> None:
        """Same data, no declared level: the reading looks available but probably is not."""

        undeclared = spectrum.Spectrum(
            mz=[62.93, 103.96, 144.98], intensity=[159.0, 100.0, 20.9]
        )
        evidence = undeclared.evidence_availability(precision_ppm=10.0, precursor_mz=144.982)
        self.assertEqual(evidence["isotope"]["status"], "available")
        caveat = evidence["isotope"].get("caveat")
        self.assertIsInstance(caveat, str)
        self.assertIn("readMsLevel=2", str(caveat))

    def test_an_ms1_shaped_peak_list_raises_no_caveat(self) -> None:
        evidence = ms1().evidence_availability(precision_ppm=3.0, precursor_mz=200.100)
        self.assertEqual(evidence["isotope"]["status"], "available")
        self.assertNotIn("caveat", evidence["isotope"])

    def test_the_caveat_is_absent_when_the_level_is_declared(self) -> None:
        evidence = ms2().evidence_availability(precision_ppm=10.0, precursor_mz=144.982)
        self.assertNotIn("caveat", evidence["isotope"])

    def test_the_caveat_does_not_claim_the_shape_decides_the_level(self) -> None:
        """A dense MS1 scan of a small molecule has the same shape, so the caveat must not decide.

        The peak positions say where the analyte sits in the scan's m/z range, not whether the
        scan is MS2. Saying otherwise is how an MS1 peak CSV above ~m/z 500 came to be told it
        was a product-ion scan - and the advice that followed removes the isotope axis.
        """

        undeclared = spectrum.Spectrum(
            mz=[62.93, 103.96, 144.98], intensity=[159.0, 100.0, 20.9]
        )
        caveat = undeclared.evidence_availability(precision_ppm=10.0, precursor_mz=144.982)[
            "isotope"
        ]["caveat"]
        self.assertIn("do not decide", str(caveat))
        self.assertIn("linear range", str(caveat))
        self.assertIn("removes the isotope evidence", str(caveat))


class LinearityIsDeclaredNotMeasured(unittest.TestCase):
    """The detector's linear range is not recorded in the input, so it is declared, not measured.

    Outside that range M+1/M+0 is not quantitative: saturation compresses the tallest peak
    first, and when that peak is M+0 both ratios rise together. A peak list cannot tell that
    apart from a fragment in the same window, which is why the fix names both causes instead of
    choosing one - and why this axis exists on every input, not only on the ambiguous ones.
    """

    def test_every_evidence_map_declares_linearity_unavailable(self) -> None:
        cases = (
            ("ms1", ms1(), 200.100),
            ("ms2", ms2(), 144.982),
            ("unknown-level", spectrum.Spectrum(mz=[100.0], intensity=[1.0]), None),
        )
        for name, scan, precursor in cases:
            with self.subTest(name=name):
                entry = scan.evidence_availability(precision_ppm=10.0, precursor_mz=precursor)[
                    "linearity"
                ]
                self.assertEqual(entry["status"], "not_available")
                self.assertTrue(str(entry["reason"]).strip())
                self.assertIn("linear range", str(entry["reason"]))


class MassAvailability(unittest.TestCase):
    def test_mass_needs_an_accuracy(self) -> None:
        evidence = ms1().evidence_availability(precision_ppm=None, precursor_mz=200.100)
        self.assertEqual(evidence["mass"]["status"], "not_available")

    def test_mass_needs_a_precursor(self) -> None:
        evidence = ms1().evidence_availability(precision_ppm=3.0, precursor_mz=None)
        self.assertEqual(evidence["mass"]["status"], "not_available")

    def test_mass_is_available_with_both(self) -> None:
        evidence = ms1().evidence_availability(precision_ppm=3.0, precursor_mz=200.100)
        self.assertEqual(evidence["mass"]["status"], "available")
        self.assertIn("200.1000", evidence["mass"]["reason"])


class IsotopeAvailability(unittest.TestCase):
    def test_no_precursor_means_no_isotope(self) -> None:
        """The EI case: nothing in the peak list identifies M+0."""

        evidence = ms1().evidence_availability(precision_ppm=3.0, precursor_mz=None)
        self.assertEqual(evidence["isotope"]["status"], "not_available")
        self.assertIn("EI", evidence["isotope"]["reason"])

    def test_a_precursor_absent_from_the_scan_means_no_isotope(self) -> None:
        scan = spectrum.Spectrum(mz=[100.0, 150.0], intensity=[10.0, 100.0], ms_level=1)
        evidence = scan.evidence_availability(precision_ppm=3.0, precursor_mz=260.0)
        self.assertEqual(evidence["isotope"]["status"], "not_available")
        self.assertIn("260.0000", evidence["isotope"]["reason"])

    def test_a_present_precursor_is_available(self) -> None:
        evidence = ms1().evidence_availability(precision_ppm=3.0, precursor_mz=200.100)
        self.assertEqual(evidence["isotope"]["status"], "available")

    def test_a_faint_precursor_is_refused_rather_than_measured(self) -> None:
        """Below the floor the value would be noise, and a confident wrong number is worse."""

        scan = spectrum.Spectrum(mz=[200.100, 100.0], intensity=[0.5, 100.0], ms_level=1)
        evidence = scan.evidence_availability(precision_ppm=3.0, precursor_mz=200.100)
        self.assertEqual(evidence["isotope"]["status"], "not_available")
        self.assertIn("0.50%", evidence["isotope"]["reason"])


class AnchorPredicate(unittest.TestCase):
    """One predicate decides both availability and the measurement - they cannot disagree."""

    def test_anchor_share_reports_the_fraction(self) -> None:
        scan = spectrum.Spectrum(mz=[200.100, 100.0], intensity=[30.0, 100.0], ms_level=1)
        self.assertAlmostEqual(scan.anchor_share(200.100), 0.3, places=9)

    def test_anchor_share_is_zero_when_nothing_is_there(self) -> None:
        scan = spectrum.Spectrum(mz=[100.0], intensity=[100.0], ms_level=1)
        self.assertEqual(scan.anchor_share(200.0), 0.0)

    def test_anchor_share_is_zero_for_an_empty_spectrum(self) -> None:
        self.assertEqual(spectrum.Spectrum(mz=[], intensity=[]).anchor_share(200.0), 0.0)

    def test_usable_agrees_with_the_availability_decision(self) -> None:
        for scan, precursor in (
            (ms1(), 200.100),
            (spectrum.Spectrum(mz=[100.0], intensity=[100.0], ms_level=1), 260.0),
            (spectrum.Spectrum(mz=[200.100, 100.0], intensity=[0.5, 100.0], ms_level=1), 200.100),
        ):
            with self.subTest(precursor=precursor):
                usable, _share = scan.anchor_is_usable(precursor)
                available = (
                    scan.evidence_availability(precision_ppm=3.0, precursor_mz=precursor)["isotope"][
                        "status"
                    ]
                    == "available"
                )
                self.assertEqual(usable, available)

    def test_the_window_is_the_matching_one(self) -> None:
        """0.02 Da: a peak 0.03 away is not the anchor, a peak 0.01 away is."""

        near = spectrum.Spectrum(mz=[200.110, 100.0], intensity=[30.0, 100.0], ms_level=1)
        far = spectrum.Spectrum(mz=[200.130, 100.0], intensity=[30.0, 100.0], ms_level=1)
        self.assertGreater(near.anchor_share(200.100), 0.0)
        self.assertEqual(far.anchor_share(200.100), 0.0)


class FactsCarryTheMap(unittest.TestCase):
    def test_the_availability_map_reaches_the_state_facts(self) -> None:
        scan = ms2()
        evidence = scan.evidence_availability(precision_ppm=10.0, precursor_mz=144.982)
        facts = scan.facts(evidence)
        self.assertIn("evidence_available", facts)
        self.assertEqual(facts["evidence_available"]["isotope"]["status"], "not_available")

    def test_facts_without_a_map_omits_the_key(self) -> None:
        self.assertNotIn("evidence_available", ms1().facts())


if __name__ == "__main__":
    unittest.main()
