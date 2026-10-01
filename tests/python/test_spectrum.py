"""Tests for input handling: content detection, the peak-CSV path, and the refusals.

The refusals carry the weight here. This plugin reads two file shapes and no others, and a
partial parse of anything else would produce a spectrum the instrument never measured
while nothing downstream could tell. So each unsupported shape is asserted to be refused
*by content* with a message that names what the file appears to be.
"""

from __future__ import annotations

import pathlib
import tempfile
import unittest

from gate_core import spectrum
from gate_core.errors import GateError


def write_bytes(suffix: str, payload: bytes) -> pathlib.Path:
    handle = tempfile.NamedTemporaryFile("wb", suffix=suffix, delete=False)
    with handle:
        handle.write(payload)
    return pathlib.Path(handle.name)


def write_text(suffix: str, text: str) -> pathlib.Path:
    return write_bytes(suffix, text.encode("utf-8"))


class ContentDetection(unittest.TestCase):
    def test_a_peak_csv_is_detected_by_its_header(self) -> None:
        path = write_text(".csv", "mz,intensity\n100,5\n")
        self.assertEqual(spectrum.detect_kind(path), "peaks-csv")

    def test_the_header_check_is_case_insensitive_and_accepts_synonyms(self) -> None:
        for header in ("MZ,Intensity", "mz , abundance", "mz,i"):
            with self.subTest(header=header):
                path = write_text(".csv", f"{header}\n100,5\n")
                self.assertEqual(spectrum.detect_kind(path), "peaks-csv")

    def test_an_mzml_file_is_detected_by_content_not_extension(self) -> None:
        path = write_text(".txt", '<?xml version="1.0"?>\n<mzML xmlns="x"></mzML>\n')
        self.assertEqual(spectrum.detect_kind(path), "mzml")

    def test_the_mzml_marker_is_case_insensitive(self) -> None:
        """A lowercase comparison would miss `<mzML>`, the actual root element."""

        path = write_bytes(".bin", b'<?xml version="1.0"?><mzML></mzML>')
        self.assertEqual(spectrum.detect_kind(path), "mzml")

    def test_a_zip_is_not_a_spectrum_even_with_a_csv_extension(self) -> None:
        path = write_bytes(".csv", b"PK\x03\x04rest of a zip")
        self.assertEqual(spectrum.detect_kind(path), "unsupported")

    def test_a_pdf_is_not_a_spectrum(self) -> None:
        path = write_bytes(".csv", b"%PDF-1.7\n")
        self.assertEqual(spectrum.detect_kind(path), "unsupported")

    def test_an_image_is_not_a_spectrum(self) -> None:
        png = write_bytes(".png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)
        jpeg = write_bytes(".jpg", b"\xff\xd8\xff\xe0" + b"\x00" * 16)
        self.assertEqual(spectrum.detect_kind(png), "unsupported")
        self.assertEqual(spectrum.detect_kind(jpeg), "unsupported")

    def test_a_missing_file_is_refused(self) -> None:
        with self.assertRaises(GateError) as caught:
            spectrum.detect_kind(pathlib.Path("definitely-not-here.csv"))
        self.assertEqual(caught.exception.code, "UNSUPPORTED_INPUT")


class RefusalMessages(unittest.TestCase):
    def test_the_pdf_refusal_says_what_it_is(self) -> None:
        path = write_bytes(".csv", b"%PDF-1.7\n")
        message = spectrum.unsupported_message(path)
        self.assertIn("PDF", message)

    def test_the_image_refusal_explains_why_pixels_are_not_used(self) -> None:
        path = write_bytes(".png", b"\x89PNG\r\n\x1a\n")
        message = spectrum.unsupported_message(path)
        self.assertIn("image", message)
        self.assertIn("pixels", message)

    def test_the_zip_refusal_mentions_the_directory_bundle(self) -> None:
        path = write_bytes(".d", b"PK\x03\x04")
        message = spectrum.unsupported_message(path)
        self.assertIn("ZIP", message)

    def test_the_generic_refusal_names_both_accepted_shapes(self) -> None:
        path = write_text(".txt", "just some prose about a spectrum\n")
        message = spectrum.unsupported_message(path)
        self.assertIn("mzML", message)
        self.assertIn("mz,intensity", message)

    def test_a_directory_refusal_says_how_to_convert_it(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            message = spectrum.unsupported_message(pathlib.Path(directory))
        self.assertIn("directory", message)
        self.assertIn("mzML", message)
        self.assertIn("mz,intensity", message)

    def test_reading_an_unsupported_file_raises_with_the_message(self) -> None:
        path = write_text(".txt", "prose\n")
        with self.assertRaises(GateError) as caught:
            spectrum.read_spectrum(path)
        self.assertEqual(caught.exception.code, "UNSUPPORTED_INPUT")
        self.assertIn("mzML", caught.exception.message)


class PeakCsv(unittest.TestCase):
    def test_reads_the_pairs_and_reports_the_facts(self) -> None:
        path = write_text(".csv", "mz,intensity\n107.99,100\n180.88,40\n182.88,39\n")
        loaded = spectrum.read_peak_csv(path)
        self.assertEqual(loaded.peak_count, 3)
        self.assertEqual(loaded.ms_level, None)
        self.assertAlmostEqual(loaded.base_peak_mz or 0.0, 107.99)
        facts = loaded.facts()
        self.assertEqual(facts["peak_count"], 3)
        self.assertAlmostEqual(facts["base_peak_mz"], 107.99)
        self.assertEqual(facts["peak_count_above_1pct_of_base"], 3)

    def test_the_facts_carry_no_conclusion(self) -> None:
        """A threshold or a "looks like" in the state would hand the model its answer."""

        path = write_text(".csv", "mz,intensity\n100,100\n200,1\n")
        facts = spectrum.read_peak_csv(path).facts()
        rendered = " ".join(str(value) for value in facts.values()).lower()
        for forbidden in ("noise", "blank", "good", "poor", "informative", "quality"):
            self.assertNotIn(forbidden, rendered)

    def test_a_header_with_no_rows_is_refused(self) -> None:
        path = write_text(".csv", "mz,intensity\n")
        with self.assertRaises(GateError) as caught:
            spectrum.read_peak_csv(path)
        self.assertEqual(caught.exception.code, "NO_SPECTRUM")

    def test_unreadable_rows_are_skipped_and_counted(self) -> None:
        path = write_text(".csv", "mz,intensity\n100,5\nnot,a,row\n200,7\n")
        loaded = spectrum.read_peak_csv(path)
        self.assertEqual(loaded.peak_count, 2)
        self.assertTrue(any("skipped" in warning for warning in loaded.warnings))

    def test_a_wrong_header_names_what_was_expected(self) -> None:
        path = write_text(".csv", "rt,area\n1,2\n")
        with self.assertRaises(GateError) as caught:
            spectrum.read_peak_csv(path)
        self.assertEqual(caught.exception.code, "UNSUPPORTED_INPUT")
        self.assertIn("mz,intensity", caught.exception.message)

    def test_a_bom_is_tolerated(self) -> None:
        """Files written on Windows often start with one."""

        path = write_bytes(".csv", "\ufeffmz,intensity\n100,5\n".encode("utf-8"))
        loaded = spectrum.read_peak_csv(path)
        self.assertEqual(loaded.peak_count, 1)


class MzmlSelection(unittest.TestCase):
    def test_a_retention_time_is_required_for_an_mzml_file(self) -> None:
        path = write_text(".mzML", '<?xml version="1.0"?><mzML></mzML>')
        with self.assertRaises(GateError) as caught:
            spectrum.read_mzml_spectrum(path, retention_time_min=None)
        self.assertEqual(caught.exception.code, "NO_SPECTRUM")
        self.assertIn("retentionTimeMin", caught.exception.message)

    def test_a_peak_csv_needs_no_retention_time(self) -> None:
        path = write_text(".csv", "mz,intensity\n100,5\n")
        self.assertEqual(spectrum.read_spectrum(path).peak_count, 1)


class SpectrumValue(unittest.TestCase):
    def test_peaks_and_intensity_range(self) -> None:
        loaded = spectrum.Spectrum(mz=[100.0, 200.0], intensity=[5.0, 50.0])
        self.assertEqual(loaded.peaks, [(100.0, 5.0), (200.0, 50.0)])
        self.assertEqual(loaded.intensity_range(), (5.0, 50.0))
        self.assertAlmostEqual(loaded.base_peak_mz or 0.0, 200.0)

    def test_an_empty_spectrum_has_no_base_peak(self) -> None:
        loaded = spectrum.Spectrum(mz=[], intensity=[])
        self.assertIsNone(loaded.base_peak_mz)
        self.assertEqual(loaded.intensity_range(), (0.0, 0.0))
        self.assertEqual(loaded.facts()["peak_count"], 0)


if __name__ == "__main__":
    unittest.main()
