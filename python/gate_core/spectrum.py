"""Reading a spectrum from a file.

Two input shapes are accepted, both of which the sibling plugins already produce:

* a **peak CSV** with ``mz,intensity`` columns, as written by ``dsh-ms``'s
  ``ms_spectrum`` — pure standard library, no third-party package;
* an **mzML** file as produced by ``dsh-ms``'s ``ms_convert`` — needs ``pymzML``, and
  is imported lazily so the peak-CSV path keeps working without it.

What is deliberately **not** accepted: vendor raw data (``.d``, ``.raw``), images, PDFs
and free text. Each is refused by content with a message saying what the file appears
to be, in the same spirit as the sibling ``dsh-ms`` plugin's format detection. The
alternative — guessing at a partial parse — would produce a plausible spectrum that is
not the one the instrument measured, and nothing downstream could tell.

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

    def facts(self) -> dict[str, object]:
        """The numeric facts about the spectrum that go into a state.

        Only measurements and counts live here. No threshold, no quality verdict and no
        "this looks like" sentence: those are the judgement's business, and putting a
        conclusion in the state would hand the model its own answer.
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
            f"'{path}' is a directory, which this plugin does not read: vendor raw data is "
            "the sibling `dsh-ms` plugin's job. Convert it first (`ms_convert`) and pass the "
            "resulting mzML, or pass a peak CSV written by `ms_spectrum`."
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
        "Accepted inputs are the two files the sibling plugins produce: `ms_convert` output "
        "(mzML) and `ms_spectrum` output (peak CSV)."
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
                "of 'mz,intensity', as written by the sibling plugin's `ms_spectrum`.",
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
            "plugin does not have. Install it (see README), or pass a peak CSV written by "
            "the sibling plugin's `ms_spectrum` instead.",
        ) from error

    reader = pymzml.run.Reader(str(path))
    try:
        selected = _select_from_reader(
            reader,
            retention_time_min=retention_time_min,
            ms_level=ms_level,
            mode=mode,
            window_min=window_min,
            merge_tolerance=merge_tolerance,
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
            f"'{path}' holds no MS{ms_level if ms_level is not None else ''} spectrum within "
            f"{window_min} min of {retention_time_min} min"
            + (f" in mode '{mode}'" if mode != "nearest" else "")
            + ". Check the retention time against the run, or relax `windowMin`.",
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
) -> Spectrum | None:
    """Walk a pymzML reader and build the requested spectrum."""

    best_distance = float("inf")
    best: Spectrum | None = None
    merged: dict[float, float] = {}

    for run_spectrum in reader:  # type: ignore[union-attr]
        level = _ms_level_of(run_spectrum)
        if ms_level is not None and level != ms_level:
            continue
        rt = _retention_time_of(run_spectrum)
        if rt is None:
            continue
        distance = abs(rt - retention_time_min)
        if distance > window_min:
            continue
        peaks = _peak_arrays(run_spectrum)
        if not peaks:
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


def _retention_time_of(run_spectrum: object) -> float | None:
    """The scan's retention time in minutes.

    pymzML reports seconds in ``scan_time``; the conversion is done here once so every
    other module can assume minutes, which is what the mzML standard and the sibling
    plugins use.
    """

    scan_time = getattr(run_spectrum, "scan_time", None)
    if callable(scan_time):
        try:
            return float(scan_time()) / 60.0
        except Exception:  # noqa: BLE001
            return None
    return None


def _peak_arrays(run_spectrum: object) -> tuple[list[float], list[float]] | None:
    peaks = getattr(run_spectrum, "peaks", None)
    if not peaks:
        return None
    mz: list[float] = []
    intensity: list[float] = []
    for peak in peaks:
        try:
            mz.append(float(peak[0]))
            intensity.append(float(peak[1]))
        except (IndexError, TypeError, ValueError):
            continue
    if not mz:
        return None
    return mz, intensity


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
