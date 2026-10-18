"""Tests for input handling: content detection, the peak-CSV path, and the refusals.

The refusals carry the weight here. This plugin reads two file shapes and no others, and a
partial parse of anything else would produce a spectrum the instrument never measured
while nothing downstream could tell. So each unsupported shape is asserted to be refused
*by content* with a message that names what the file appears to be.
"""

from __future__ import annotations

import importlib.util
import pathlib
import tempfile
import types
import unittest

from gate_core import spectrum
from gate_core.errors import GateError

try:  # the suite is run with `-t .`, where `tests` is a package
    from tests.python import mzml_fixture
except ImportError:  # pragma: no cover - direct execution from inside this directory
    import mzml_fixture  # type: ignore[no-redef]

_HAVE_PYMZML = importlib.util.find_spec("pymzml") is not None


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


_MISSING = object()


class _FakeScan:
    """A scan shaped like pymzML 2.6: ``scan_time`` is a tuple, ``peaks`` is a method.

    Each attribute can be withheld with ``_MISSING`` so the old shapes (a callable
    ``scan_time``, a plain ``peaks`` attribute) can be exercised too.
    """

    def __init__(self, *, scan_time: object = _MISSING, minutes: object = _MISSING,
                 rows: object = _MISSING) -> None:
        self._scan_time = scan_time
        self._minutes = minutes
        self._rows = rows
        self.peak_types: list[str] = []

    @property
    def scan_time(self) -> object:
        if self._scan_time is _MISSING:
            raise AttributeError("scan_time")
        return self._scan_time

    def scan_time_in_minutes(self) -> object:
        if self._minutes is _MISSING:
            raise AttributeError("scan_time_in_minutes")
        return self._minutes

    def peaks(self, peak_type: str) -> object:
        self.peak_types.append(peak_type)
        if self._rows is _MISSING:
            raise AttributeError("peaks")
        return self._rows


class _ArrayWithoutTruthValue:
    """A numpy-like array: ``len()`` and iteration work, ``bool()`` raises.

    ``peaks("raw")`` returns an ndarray, and ``if not peaks`` on one raises ValueError.
    Reproducing that here pins the rule without requiring numpy in the test environment.
    """

    def __init__(self, rows: list[list[float]]) -> None:
        self._rows = rows

    def __len__(self) -> int:
        return len(self._rows)

    def __iter__(self):
        return iter(self._rows)

    def __bool__(self) -> bool:
        raise ValueError("truth value of an array with more than one element is ambiguous")


class MzmlAccessors(unittest.TestCase):
    """The two pymzML accessors, on shapes taken from pymzML 2.6 and its predecessors.

    These run without pymzML and without a file. They exist because the mzML path was
    dead for as long as it was precisely because nothing executed these two functions.
    """

    def test_a_scan_time_tuple_is_read_in_minutes(self) -> None:
        scan = _FakeScan(scan_time=(0.5, "minute"))
        self.assertAlmostEqual(spectrum._retention_time_of(scan) or 0.0, 0.5)

    def test_a_scan_time_in_seconds_is_converted(self) -> None:
        scan = _FakeScan(scan_time=(30.0, "second"))
        self.assertAlmostEqual(spectrum._retention_time_of(scan) or 0.0, 0.5)

    def test_a_millisecond_scan_time_is_converted(self) -> None:
        scan = _FakeScan(scan_time=(500.0, "millisecond"))
        self.assertAlmostEqual(spectrum._retention_time_of(scan) or 0.0, 500 / 60000.0)

    def test_an_unknown_unit_is_not_guessed(self) -> None:
        scan = _FakeScan(scan_time=(0.5, "unicorns"))
        self.assertIsNone(spectrum._retention_time_of(scan))

    def test_a_missing_scan_time_is_none(self) -> None:
        self.assertIsNone(spectrum._retention_time_of(_FakeScan(scan_time=(None, None))))
        self.assertIsNone(spectrum._retention_time_of(_FakeScan()))

    def test_the_library_conversion_is_preferred(self) -> None:
        scan = _FakeScan(scan_time=(999.0, "minute"), minutes=7.5)
        self.assertAlmostEqual(spectrum._retention_time_of(scan) or 0.0, 7.5)

    def test_a_legacy_callable_scan_time_is_still_seconds(self) -> None:
        scan = types.SimpleNamespace(scan_time=lambda: 30.0)
        self.assertAlmostEqual(spectrum._retention_time_of(scan) or 0.0, 0.5)

    def test_the_peak_method_is_called_with_a_peak_type(self) -> None:
        scan = _FakeScan(rows=[[100.0, 5.0]])
        spectrum._peak_arrays(scan)
        self.assertEqual(scan.peak_types, ["raw"])

    def test_peak_rows_are_normalised_to_two_lists(self) -> None:
        got = spectrum._peak_arrays(_FakeScan(rows=[[100.0, 5.0], [200.0, 9.0]]))
        self.assertEqual(got, ([100.0, 200.0], [5.0, 9.0]))
        self.assertIsNotNone(got)
        self.assertIsInstance(got[0], list)

    def test_an_array_like_peak_list_is_not_truth_tested(self) -> None:
        rows = _ArrayWithoutTruthValue([[100.0, 5.0], [200.0, 9.0]])
        got = spectrum._peak_arrays(_FakeScan(rows=rows))
        self.assertEqual(got, ([100.0, 200.0], [5.0, 9.0]))

    def test_a_legacy_peak_attribute_is_still_read(self) -> None:
        scan = types.SimpleNamespace(peaks=[[100.0, 5.0]])
        self.assertEqual(spectrum._peak_arrays(scan), ([100.0], [5.0]))

    def test_an_empty_peak_list_is_none(self) -> None:
        self.assertIsNone(spectrum._peak_arrays(_FakeScan(rows=[])))

    def test_a_peak_method_that_raises_is_a_missing_peak_list(self) -> None:
        self.assertIsNone(spectrum._peak_arrays(_FakeScan(rows=_MISSING)))


@unittest.skipUnless(_HAVE_PYMZML, "reading mzML needs pymzML")
class MzmlFile(unittest.TestCase):
    """The whole path against the real pymzML reader, on a generated mzML file.

    Three scans: two MS1 scans four thousandths of a minute apart (for apex and window)
    and one MS2 scan whose start time is written in seconds (for the unit conversion).
    """

    SCANS = (
        {"rt": 0.5, "unit": "minute", "level": 1,
         "mz": [100.0, 150.0, 200.0], "intensity": [10.0, 50.0, 30.0]},
        {"rt": 0.504, "unit": "minute", "level": 1,
         "mz": [100.0, 200.0, 300.0], "intensity": [5.0, 70.0, 8.0]},
        {"rt": 30.0, "unit": "second", "level": 2,
         "mz": [80.0, 100.0, 120.0], "intensity": [5.0, 20.0, 8.0], "precursor": 233.09},
    )

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = mzml_fixture.write_minimal_mzml(
            pathlib.Path(directory.name) / "minimal.mzML", self.SCANS
        )

    def test_nearest_returns_the_scan_at_that_time(self) -> None:
        loaded = spectrum.read_mzml_spectrum(self.path, retention_time_min=0.5, ms_level=1)
        self.assertAlmostEqual(loaded.retention_time_min or 0.0, 0.5)
        self.assertEqual(loaded.peak_count, 3)
        self.assertAlmostEqual(loaded.base_peak_mz or 0.0, 150.0)
        self.assertEqual(max(loaded.intensity), 50.0)

    def test_a_scan_time_in_seconds_is_selected_by_its_minute_value(self) -> None:
        loaded = spectrum.read_mzml_spectrum(self.path, retention_time_min=0.5, ms_level=2)
        self.assertAlmostEqual(loaded.retention_time_min or 0.0, 0.5)
        self.assertEqual(loaded.ms_level, 2)
        self.assertAlmostEqual(loaded.precursor_mz or 0.0, 233.09)

    def test_apex_takes_the_most_intense_scan_in_the_window(self) -> None:
        loaded = spectrum.read_mzml_spectrum(self.path, retention_time_min=0.5, mode="apex")
        self.assertAlmostEqual(loaded.retention_time_min or 0.0, 0.504)
        self.assertAlmostEqual(loaded.base_peak_mz or 0.0, 200.0)
        self.assertEqual(max(loaded.intensity), 70.0)

    def test_window_merges_the_scans_in_the_window(self) -> None:
        loaded = spectrum.read_mzml_spectrum(
            self.path, retention_time_min=0.5, mode="window", ms_level=1
        )
        by_mz = {round(mz, 4): intensity for mz, intensity in loaded.peaks}
        self.assertEqual(len(by_mz), 4)
        self.assertAlmostEqual(by_mz[100.0], 15.0)
        self.assertAlmostEqual(by_mz[150.0], 50.0)
        self.assertAlmostEqual(by_mz[200.0], 100.0)
        self.assertAlmostEqual(by_mz[300.0], 8.0)

    def test_a_time_outside_the_file_says_what_it_saw(self) -> None:
        with self.assertRaises(GateError) as caught:
            spectrum.read_mzml_spectrum(self.path, retention_time_min=99.0)
        self.assertEqual(caught.exception.code, "NO_SPECTRUM")
        self.assertIn("3 scan(s)", caught.exception.message)
        self.assertIn("none fell within the window", caught.exception.message)

    def test_a_level_the_file_does_not_have_is_named_as_the_reason(self) -> None:
        """The old message blamed the retention time for what was an MS-level mismatch."""

        with self.assertRaises(GateError) as caught:
            spectrum.read_mzml_spectrum(self.path, retention_time_min=0.5, ms_level=3)
        self.assertIn("3 at another MS level", caught.exception.message)
        self.assertNotIn("Check the retention time", caught.exception.message)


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
