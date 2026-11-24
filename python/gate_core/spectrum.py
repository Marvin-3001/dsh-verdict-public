"""Reading a spectrum from a file.

Two input shapes are accepted:

* a **peak CSV** with ``mz,intensity`` columns — pure standard library, no third-party
  package;
* an **mzML** file — needs ``pymzML``, and is imported lazily so the peak-CSV path keeps
  working without it.

What is deliberately **not** accepted: vendor raw data (``.d``, ``.raw``), images, PDFs
and free text. Each is refused by content with a message saying what the file appears to
be. The alternative — guessing at a partial parse — would produce a plausible spectrum
that is not the one the instrument measured, and nothing downstream could tell.

Reading one mzML/peak file never touches the network, and this module holds no state
between calls: a spectrum is a value.
"""

from __future__ import annotations

import csv
import pathlib
import re
from dataclasses import dataclass, field

from .errors import GateError, NO_SPECTRUM, UNSUPPORTED_INPUT

#: How close two m/z values must be to count as the same peak when merging a window.
DEFAULT_MERGE_TOLERANCE = 0.01

#: Selecting the closest scan is only meaningful within a sane distance; beyond this the
#: caller almost certainly named the wrong run or the wrong retention time.
DEFAULT_MAX_RT_DISTANCE_MIN = 1.0

_CSV_HEADER_RE = re.compile(r"^\s*mz\s*,\s*(intensity|abundance|i)\s*$", re.IGNORECASE)
_MZML_OPEN_RE = re.compile(rb"<\?xml|<mzml|<\s*mzml", re.IGNORECASE)


def strongest_peak_near(
    peaks: list[tuple[float, float]], target_mz: float, tolerance_da: float
) -> tuple[float, float] | None:
    """The tallest peak within ``tolerance_da`` of ``target_mz``, or ``None``.

    This is the **single** rule for "where is the peak this evidence is anchored on". It is
    a module-level function rather than a method so that the two places that need the answer
    can share one implementation: the measurement itself, and the state's declaration of what
    that measurement rests on. Two copies of the rule would eventually disagree, and the
    symptom would be a state that cites an anchor its own peak list cannot produce.

    The returned tuple is the element of ``peaks`` itself, so a caller can ask whether the
    anchor survived a reduction by identity rather than by re-matching m/z values.
    """

    nearby = [
        (mz, intensity)
        for mz, intensity in peaks
        if abs(mz - target_mz) <= tolerance_da
    ]
    if not nearby:
        return None
    return max(nearby, key=lambda peak: peak[1])


@dataclass
class Spectrum:
    """One selected spectrum, plus the facts a reader needs to interpret it."""

    mz: list[float]
    intensity: list[float]
    source: str = ""
    source_kind: str = ""
    ms_level: int | None = None
    retention_time_min: float | None = None
    precursor_mz: float | None = None
    warnings: list[str] = field(default_factory=list)

    @property
    def peak_count(self) -> int:
        return len(self.mz)

    @property
    def is_product_ion_spectrum(self) -> bool:
        """Whether this is an MS2 (or higher) product-ion spectrum.

        The distinction decides which evidence may be computed at all: the isotope envelope of
        the *precursor* is not a measurable quantity in a product-ion spectrum, because every
        peak there is a fragment carrying its own elemental composition. Comparing a candidate's
        theoretical precursor isotope pattern against such a spectrum produces a mismatch on
        every candidate, which carries no information and yet would drive a verdict.
        """

        return self.ms_level is not None and self.ms_level >= 2

    #: Half-width of the window that counts as "a peak at this m/z", in daltons.
    PEAK_MATCH_TOLERANCE = 0.02

    #: A peak must reach this fraction of the base peak to be used as an anchor. Below it the
    #: value would be mostly noise, and a noisy anchor produces a confident wrong number, which is
    #: worse than no number.
    MIN_ANCHOR_SHARE = 0.01

    def _looks_like_product_ions(self, precursor_mz: float) -> bool:
        """Whether the peak list has the shape of a product-ion scan.

        A product-ion spectrum puts most of its peaks *below* the precursor, because they are
        fragments of it. MS1 data does not have that shape. The test is deliberately crude and is
        used only to raise a caveat, never to decide anything: guessing the MS level from peak
        positions would be the same class of mistake as guessing the molecular ion.
        """

        if not self.mz:
            return False
        below = sum(1 for mz in self.mz if mz < precursor_mz - 1.0)
        return below / len(self.mz) >= 0.5

    def anchor_share(self, target_mz: float) -> float:
        """How tall the tallest peak at ``target_mz`` is, as a fraction of the base peak.

        Returns ``0.0`` when nothing is there. This is the **single** predicate behind both the
        evidence-availability decision and the measurement itself: two independent versions of
        "is the precursor present" would eventually disagree, and the symptom would be a state
        that claims isotope is available while no reading was taken, or the reverse.
        """

        base = max((intensity for _mz, intensity in self.peaks), default=0.0)
        if base <= 0:
            return 0.0
        anchor = strongest_peak_near(self.peaks, target_mz, self.PEAK_MATCH_TOLERANCE)
        return (anchor[1] / base) if anchor is not None else 0.0

    def anchor_is_usable(
        self, target_mz: float, *, tolerance_da: float | None = None
    ) -> tuple[bool, float]:
        """Whether ``target_mz`` can serve as the M+0 anchor, and the share that decided it."""

        base = max((intensity for _mz, intensity in self.peaks), default=0.0)
        if base <= 0:
            return False, 0.0
        tolerance = self.PEAK_MATCH_TOLERANCE if tolerance_da is None else tolerance_da
        anchor = strongest_peak_near(self.peaks, target_mz, tolerance)
        share = (anchor[1] / base) if anchor is not None else 0.0
        return share >= self.MIN_ANCHOR_SHARE, share

    def evidence_availability(
        self, *, precision_ppm: float | None, precursor_mz: float | None
    ) -> dict[str, dict[str, object]]:
        """Which kinds of evidence this spectrum can actually support, and why.

        Every entry is one of ``available`` / ``not_available`` / ``not_computed`` with a reason.
        The point of naming the unavailable ones explicitly is that ``isotope_observed = 0`` (a
        measurement that found nothing) and ``isotope not measurable here`` (no measurement) must
        never look the same to a reader or to the model. Collapsing those two is how a fabricated
        number gets to decide a verdict.
        """

        evidence: dict[str, dict[str, object]] = {}

        if precision_ppm is None:
            evidence["mass"] = {
                "status": "not_available",
                "reason": "no mass accuracy is configured, so no mass error can be computed",
            }
        elif precursor_mz is None:
            evidence["mass"] = {
                "status": "not_available",
                "reason": (
                    "no precursor m/z was supplied or recorded, so there is no reference mass to "
                    "compute an error against"
                ),
            }
        else:
            evidence["mass"] = {
                "status": "available",
                "reason": f"computed against {precursor_mz:.4f} at {precision_ppm:g} ppm",
            }

        if self.is_product_ion_spectrum:
            # The decisive case. In an MS2 product-ion spectrum the peak at the precursor m/z is a
            # fragment, and a neutral-loss product one or two daltons below it lands inside the
            # M+1 window. Its envelope belongs to that fragment's composition, not the candidate's,
            # so comparing it against the candidate's theoretical precursor envelope is a category
            # error - and one that produces a mismatch for every candidate, carrying no information
            # while still driving a verdict.
            evidence["isotope"] = {
                "status": "not_available",
                "reason": (
                    f"this is an MS{self.ms_level} product-ion spectrum: every peak is a fragment "
                    "carrying its own elemental composition, so the candidate's precursor M+1/M+2 "
                    "envelope is not a measurable quantity here"
                ),
            }
        elif precursor_mz is None:
            evidence["isotope"] = {
                "status": "not_available",
                "reason": (
                    "no precursor m/z, so nothing in the peak list identifies which peak is M+0; "
                    "in EI data the molecular ion cannot be identified from the peaks alone"
                ),
            }
        else:
            usable, share = self.anchor_is_usable(precursor_mz)
            if usable:
                evidence["isotope"] = {
                    "status": "available",
                    "reason": (
                        f"anchored on the peak at the precursor m/z {precursor_mz:.4f}, present at "
                        f"{share * 100:.1f}% of the base peak"
                    ),
                }
                # A peak list with its mass almost entirely below the precursor is the shape of a
                # product-ion scan. Nothing in the file says so, and the MS level is what decides
                # whether this reading means anything, so the ambiguity is surfaced rather than
                # resolved by guessing: treating an MS2 scan as MS1 is what produced a fabricated
                # isotope mismatch in the first place.
                if self.ms_level is None and self._looks_like_product_ions(precursor_mz):
                    evidence["isotope"]["caveat"] = (
                        "most of this peak list lies below the precursor m/z. That is the shape of a "
                        "product-ion scan, and equally the shape of an MS1 scan whose analyte sits "
                        "above most of the background, so the peak positions do not decide which it "
                        "is. If the acquisition says this is MS2, pass `readMsLevel=2`: the precursor "
                        "isotope envelope is not measurable there. Do not pass it on the strength of "
                        "this shape alone - on an MS1 scan that removes the isotope evidence instead "
                        "of correcting it. On MS1, note that the envelope is only quantitative while "
                        "M+0 and M+1 are inside the detector's linear range."
                    )
            else:
                evidence["isotope"] = {
                    "status": "not_available",
                    "reason": (
                        f"the precursor m/z {precursor_mz:.4f} is not present in this scan above "
                        f"{self.MIN_ANCHOR_SHARE * 100:g}% of the base peak (found {share * 100:.2f}%), "
                        "so nothing in the peak list identifies M+0 - the usual case for EI data"
                    ),
                }

        evidence["fragmentation"] = {
            "status": "not_computed",
            "reason": (
                "fragment-to-structure consistency is not computed by this version; the judgement "
                "does not rest on the fragmentation pattern"
            ),
        }
        # Whether both isotope peaks sit inside the detector's linear range is recorded nowhere in
        # the input, and an omitted axis reads exactly like a checked-and-fine one. Saturation
        # compresses the tallest peak first; when that peak is M+0 it raises M+1/M+0 on its own,
        # which a centroided peak list cannot distinguish from a fragment in the same window. The
        # gap is a fact about the input, not a number this version failed to compute, so it is
        # declared rather than measured.
        evidence["linearity"] = {
            "status": "not_available",
            "reason": (
                "the acquisition does not record the detector's linear range, so whether the "
                "precursor peak and its M+1 satellite are both inside it is unknown. Outside "
                "that range the M+1/M+0 ratio is not quantitative: saturation compresses the "
                "taller peak first, and when that peak is M+0 both ratios rise together. A peak "
                "list cannot tell that apart from a fragment in the same window"
            ),
        }
        return evidence

    @property
    def base_peak_mz(self) -> float | None:
        if not self.intensity:
            return None
        index = max(range(len(self.intensity)), key=lambda i: self.intensity[i])
        return self.mz[index]

    @property
    def peaks(self) -> list[tuple[float, float]]:
        return list(zip(self.mz, self.intensity))

    def intensity_range(self) -> tuple[float, float]:
        if not self.intensity:
            return (0.0, 0.0)
        return (min(self.intensity), max(self.intensity))

    def facts(self, evidence: dict[str, dict[str, object]] | None = None) -> dict[str, object]:
        """The numeric facts about the spectrum that go into a state.

        Only measurements and counts live here. No threshold, no quality verdict and no
        "this looks like" sentence: those are the judgement's business, and putting a
        conclusion in the state would hand the model its own answer.

        ``evidence`` is the availability map from :meth:`evidence_availability`. It is passed in
        rather than computed here because it depends on the caller's accuracy and precursor, and
        because the same map has to be recorded in the archive alongside the state it shaped.
        """

        low, high = self.intensity_range()
        facts: dict[str, object] = {
            "peak_count": self.peak_count,
            "intensity_min": round(low, 3),
            "intensity_max": round(high, 3),
            "peak_count_above_1pct_of_base": sum(
                1 for value in self.intensity if high > 0 and value >= high * 0.01
            ),
        }
        if evidence:
            facts["evidence_available"] = evidence
        if self.retention_time_min is not None:
            facts["retention_time_min"] = round(self.retention_time_min, 4)
        if self.ms_level is not None:
            facts["ms_level"] = self.ms_level
        if self.precursor_mz is not None:
            facts["precursor_mz"] = round(self.precursor_mz, 4)
        if self.mz:
            facts["mz_min"] = round(min(self.mz), 4)
            facts["mz_max"] = round(max(self.mz), 4)
        base = self.base_peak_mz
        if base is not None:
            facts["base_peak_mz"] = round(base, 4)
        return facts


def detect_kind(path: pathlib.Path) -> str:
    """Classify the file by content: ``peaks-csv``, ``mzml`` or ``unsupported``.

    Content, not extension. Thermo and Waters both use ``.raw``; Agilent and Bruker
    both use ``.d``, with completely different internals. An extension-based guess
    would be silently wrong on real data, which is what makes this worth a function.
    """

    if not path.exists():
        raise GateError(UNSUPPORTED_INPUT, f"'{path}' does not exist")

    if path.is_dir():
        if any(path.glob("*.d")) or (path / "AcqData").exists():
            return "vendor-directory"
        return "unsupported"

    with path.open("rb") as handle:
        head = handle.read(4096)

    if head.startswith(b"PK\x03\x04"):
        return "unsupported"
    if head.startswith(b"%PDF"):
        return "unsupported"
    if _MZML_OPEN_RE.search(head):
        return "mzml"
    if head.startswith(b"\x89PNG") or head.startswith(b"\xff\xd8\xff"):
        return "unsupported"

    try:
        text = head.decode("utf-8-sig", errors="strict")
    except UnicodeDecodeError:
        return "unsupported"

    first_line = text.splitlines()[0] if text.splitlines() else ""
    if _CSV_HEADER_RE.match(first_line):
        return "peaks-csv"
    return "unsupported"


def unsupported_message(path: pathlib.Path) -> str:
    """Explain what an unsupported file appears to be, so the refusal is actionable."""

    if path.is_dir():
        return (
            f"'{path}' is a directory, which this plugin does not read: directory-shaped raw "
            "data belongs to the tool that converts it. Convert it to mzML first and pass that, "
            "or pass a peak CSV with 'mz,intensity' columns."
        )
    with path.open("rb") as handle:
        head = handle.read(8)
    if head.startswith(b"PK\x03\x04"):
        return f"'{path}' is a ZIP archive (it may be a .d bundle), not a readable spectrum."
    if head.startswith(b"%PDF"):
        return f"'{path}' is a PDF. Text and images are not a spectrum, and this plugin will not guess one."
    if head.startswith(b"\x89PNG") or head.startswith(b"\xff\xd8\xff"):
        return (
            f"'{path}' is an image. A model that accepts only text cannot read a plot of a "
            "spectrum, and reading the pixels instead of the data would be a different measurement."
        )
    return (
        f"'{path}' is not an mzML file and not a peak CSV with 'mz,intensity' columns. "
        "Accepted inputs are an mzML file and a two-column peak CSV."
    )


def read_peak_csv(path: pathlib.Path) -> Spectrum:
    """Read a two-column ``mz,intensity`` peak table.

    Raises:
        GateError: with ``UNSUPPORTED_INPUT`` if the header is not a peak table, or
            ``NO_SPECTRUM`` if no usable row remains.
    """

    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.reader(handle)
        try:
            header = next(reader)
        except StopIteration:
            raise GateError(NO_SPECTRUM, f"'{path}' is empty") from None
        if len(header) < 2 or not _CSV_HEADER_RE.match(",".join(header[:2])):
            raise GateError(
                UNSUPPORTED_INPUT,
                f"'{path}' has header {header[:2]!r}, not a peak table. Expected a first row "
                "of 'mz,intensity'.",
            )

        mz: list[float] = []
        intensity: list[float] = []
        skipped = 0
        for row in reader:
            if len(row) < 2:
                skipped += 1
                continue
            try:
                mz_value = float(row[0])
                intensity_value = float(row[1])
            except ValueError:
                skipped += 1
                continue
            mz.append(mz_value)
            intensity.append(intensity_value)

    if not mz:
        raise GateError(
            NO_SPECTRUM,
            f"'{path}' has a peak-table header but no readable data row"
            + (f" ({skipped} row(s) were unreadable)" if skipped else ""),
        )

    spectrum = Spectrum(mz=mz, intensity=intensity, source=str(path), source_kind="peaks-csv")
    if skipped:
        spectrum.warnings.append(
            f"{skipped} row(s) of '{path}' were not two numbers each and were skipped"
        )
    return spectrum


@dataclass
class _SelectionStats:
    """What the mzML walk saw, so an empty selection can say why it is empty.

    The buckets are disjoint: each scan increments at most one of them. A scan that is
    selected, or merely outside the window, increments none. That is what lets the error
    message be read as a breakdown of the run rather than a list of guesses.
    """

    scans: int = 0
    other_level: int = 0
    no_retention_time: int = 0
    no_peaks: int = 0


def _selection_message(
    path: pathlib.Path,
    *,
    ms_level: int | None,
    mode: str,
    window_min: float,
    retention_time_min: float,
    stats: _SelectionStats,
) -> str:
    """The ``NO_SPECTRUM`` message, including what the walk saw when it saw anything."""

    level = f"MS{ms_level}" if ms_level is not None else "MS"
    message = (
        f"'{path}' holds no {level} spectrum within {window_min} min of "
        f"{retention_time_min} min" + (f" in mode '{mode}'" if mode != "nearest" else "")
    )
    if stats.scans == 0:
        return message + ". The file contains no spectra at all."

    counts = (
        (stats.other_level, "at another MS level"),
        (stats.no_retention_time, "without a readable retention time"),
        (stats.no_peaks, "within the window without a readable peak list"),
    )
    parts = [f"{count} {label}" for count, label in counts if count]
    if parts:
        detail = f"{stats.scans} scan(s) were read: " + ", ".join(parts)
    else:
        detail = f"{stats.scans} scan(s) were read and none fell within the window"

    # The advice must not point at the retention time when the counts already name a
    # different cause: that is exactly how this message misled its first readers.
    if stats.other_level == stats.scans or stats.no_retention_time == stats.scans:
        advice = ""
    elif stats.no_peaks:
        advice = " Check that the scans have readable peak arrays."
    else:
        advice = " Check the retention time against the run, or relax `windowMin`."
    return message + ". " + detail + "." + advice


def read_mzml_spectrum(
    path: pathlib.Path,
    *,
    retention_time_min: float | None = None,
    ms_level: int | None = None,
    mode: str = "nearest",
    window_min: float = 0.05,
    merge_tolerance: float = DEFAULT_MERGE_TOLERANCE,
) -> Spectrum:
    """Read one spectrum out of an mzML file.

    Only used when ``pymzML`` is importable. The import is inside the function so a
    deployment that only ever reads peak CSVs needs no third-party package at all.

    Raises:
        GateError: with ``NO_SPECTRUM`` for a missing retention time, an empty run, or a
            selection that is further away than :data:`DEFAULT_MAX_RT_DISTANCE_MIN`.
    """

    # The retention-time check comes first on purpose: it is a statement about the caller's
    # arguments, and reporting it as a missing dependency would send the reader to install a
    # package that would not have helped.
    if retention_time_min is None:
        raise GateError(
            NO_SPECTRUM,
            "an mzML file holds a whole run, so `retentionTimeMin` is required to select a "
            "spectrum from it. A peak CSV holds one spectrum already and needs no time.",
        )

    try:
        import pymzml  # noqa: PLC0415 - deliberately lazy
    except ImportError as error:  # pragma: no cover - depends on the interpreter
        raise GateError(
            UNSUPPORTED_INPUT,
            "reading mzML needs the pymzML package, which the interpreter running this "
            "plugin does not have. Install it (see README), or pass a two-column peak CSV "
            "with 'mz,intensity' columns instead.",
        ) from error

    stats = _SelectionStats()
    reader = pymzml.run.Reader(str(path))
    try:
        selected = _select_from_reader(
            reader,
            retention_time_min=retention_time_min,
            ms_level=ms_level,
            mode=mode,
            window_min=window_min,
            merge_tolerance=merge_tolerance,
            stats=stats,
        )
    finally:
        # pymzML opens the file before parsing and does not close it on every error path,
        # which on Windows shows up as a file that cannot be deleted. Closing explicitly
        # in a `finally` is the only reliable place.
        close = getattr(reader, "close", None)
        if callable(close):
            close()
        else:  # pragma: no cover - older pymzML
            inner = getattr(reader, "file_object", None)
            if inner is not None and hasattr(inner, "close"):
                inner.close()

    if selected is None:
        raise GateError(
            NO_SPECTRUM,
            _selection_message(
                path,
                ms_level=ms_level,
                mode=mode,
                window_min=window_min,
                retention_time_min=retention_time_min,
                stats=stats,
            ),
        )
    selected.source = str(path)
    selected.source_kind = "mzml"
    return selected


def _select_from_reader(
    reader: object,
    *,
    retention_time_min: float,
    ms_level: int | None,
    mode: str,
    window_min: float,
    merge_tolerance: float,
    stats: _SelectionStats | None = None,
) -> Spectrum | None:
    """Walk a pymzML reader and build the requested spectrum."""

    best_distance = float("inf")
    best: Spectrum | None = None
    merged: dict[float, float] = {}

    for run_spectrum in reader:  # type: ignore[union-attr]
        if stats is not None:
            stats.scans += 1
        level = _ms_level_of(run_spectrum)
        if ms_level is not None and level != ms_level:
            if stats is not None:
                stats.other_level += 1
            continue
        rt = _retention_time_of(run_spectrum)
        if rt is None:
            if stats is not None:
                stats.no_retention_time += 1
            continue
        distance = abs(rt - retention_time_min)
        if distance > window_min:
            continue
        peaks = _peak_arrays(run_spectrum)
        if peaks is None:
            if stats is not None:
                stats.no_peaks += 1
            continue
        if mode == "window":
            for mz, intensity in zip(*peaks):
                key = round(mz / merge_tolerance) * merge_tolerance
                merged[key] = merged.get(key, 0.0) + intensity
            continue
        if mode == "apex":
            candidate = Spectrum(mz=list(peaks[0]), intensity=list(peaks[1]), ms_level=level,
                                 retention_time_min=rt,
                                 precursor_mz=_precursor_of(run_spectrum))
            if best is None or max(candidate.intensity, default=0.0) > max(best.intensity, default=0.0):
                best = candidate
            continue
        if distance < best_distance:
            best_distance = distance
            best = Spectrum(mz=list(peaks[0]), intensity=list(peaks[1]), ms_level=level,
                            retention_time_min=rt, precursor_mz=_precursor_of(run_spectrum))

    if mode == "window":
        if not merged:
            return None
        keys = sorted(merged)
        return Spectrum(
            mz=keys,
            intensity=[merged[key] for key in keys],
            retention_time_min=retention_time_min,
        )

    if best is not None and mode == "nearest" and best_distance > DEFAULT_MAX_RT_DISTANCE_MIN:
        return None
    return best


def _ms_level_of(run_spectrum: object) -> int | None:
    value = getattr(run_spectrum, "ms_level", None)
    if callable(value):
        try:
            value = value()
        except Exception:  # noqa: BLE001 - a malformed scan must not abort the read
            return None
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


#: mzML time units → minutes. An unknown unit is not guessed: a wrong conversion would
#: move the selection to a different scan, and nothing downstream could tell.
_TIME_UNIT_TO_MINUTES = {
    "minute": 1.0,
    "minutes": 1.0,
    "second": 1.0 / 60.0,
    "seconds": 1.0 / 60.0,
    "millisecond": 1.0 / 60000.0,
    "milliseconds": 1.0 / 60000.0,
    "hour": 60.0,
    "hours": 60.0,
}


def _retention_time_of(run_spectrum: object) -> float | None:
    """The scan's retention time in minutes, or None when it cannot be stated.

    pymzML 2.6 exposes ``scan_time`` as a ``(value, unitName)`` tuple, not as a number of
    seconds. Its own ``scan_time_in_minutes()`` applies the unit table and is asked first;
    the tuple form is the fallback for a scan whose unit pymzML cannot convert. An unknown
    unit yields None rather than a best guess.
    """

    as_minutes = getattr(run_spectrum, "scan_time_in_minutes", None)
    if callable(as_minutes):
        try:
            return float(as_minutes())
        except Exception:  # noqa: BLE001 - unknown unit or a scan without the element
            pass

    scan_time = getattr(run_spectrum, "scan_time", None)
    if isinstance(scan_time, (tuple, list)) and len(scan_time) >= 2:
        try:
            value = float(scan_time[0])
        except (TypeError, ValueError):
            return None
        factor = _TIME_UNIT_TO_MINUTES.get(str(scan_time[1]).strip().lower())
        return None if factor is None else value * factor

    if callable(scan_time):  # pymzML releases that reported seconds
        try:
            return float(scan_time()) / 60.0
        except Exception:  # noqa: BLE001
            return None
    return None


def _peak_arrays(run_spectrum: object) -> tuple[list[float], list[float]] | None:
    """The scan's peak list as ``(mz, intensity)`` lists, or None when it has no peaks.

    pymzML 2.6 exposes ``peaks`` as a method that takes a peak type and returns an
    ``(n, 2)`` array. It is called with ``"raw"``: this module reads the arrays the file
    records and does not centroid inside the reader. The result is normalised to two
    Python lists because the caller indexes ``peaks[0]`` / ``peaks[1]`` and zips them.

    The length checks are written as ``len(rows) == 0`` rather than ``not rows``: a numpy
    array's truth value is ambiguous (ValueError) as soon as it holds more than one
    element, and ``peaks`` is an array in every real pymzML release.
    """

    getter = getattr(run_spectrum, "peaks", None)
    if callable(getter):
        try:
            rows = getter("raw")
        except Exception:  # noqa: BLE001 - one malformed scan must not abort the read
            return None
    else:
        rows = getter

    if rows is None:
        return None
    try:
        if len(rows) == 0:
            return None
    except TypeError:  # an iterator without len(); materialise it
        rows = list(rows)
        if not rows:
            return None

    mz: list[float] = []
    intensity: list[float] = []
    for peak in rows:
        try:
            mz.append(float(peak[0]))
            intensity.append(float(peak[1]))
        except (IndexError, TypeError, ValueError):
            continue
    return (mz, intensity) if mz else None


def _precursor_of(run_spectrum: object) -> float | None:
    """The precursor m/z of one pymzML spectrum, or None.

    ``selected_precursors`` is asked first because it is the accessor that does not
    depend on a ``spectrumRef`` attribute: msconvert records only ``isolationWindow``
    and ``selectedIonList`` for a data-dependent scan, and ``spectrum.precursors``
    raises ``TypeError`` on that shape (rather than returning nothing), so a
    ``precursors``-based reader silently yields no precursor at all. The
    ``precursor_mz`` attribute is still tried afterwards for pymzML releases that
    expose it. A missing value stays None: this is never inferred.
    """

    try:
        for item in getattr(run_spectrum, "selected_precursors", None) or []:
            value = item.get("mz") if isinstance(item, dict) else None
            if isinstance(value, (int, float)) and value > 0:
                return float(value)
    except Exception:  # noqa: BLE001 - a malformed scan must not abort the read
        pass

    value = getattr(run_spectrum, "precursor_mz", None)
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def read_spectrum(path: pathlib.Path, **kwargs: object) -> Spectrum:
    """Read a spectrum from any supported input.

    Raises:
        GateError: with ``UNSUPPORTED_INPUT`` when the content is not a spectrum this
            plugin reads, carrying a message that names what the file appears to be.
    """

    kind = detect_kind(path)
    if kind == "peaks-csv":
        return read_peak_csv(path)
    if kind == "mzml":
        return read_mzml_spectrum(path, **kwargs)  # type: ignore[arg-type]
    raise GateError(UNSUPPORTED_INPUT, unsupported_message(path))
