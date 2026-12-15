"""The operations the worker serves.

One rule runs through every operation: **a failure to judge is a result, not an
exception.** When the judgement source is unavailable, ``op_runGate`` returns a
completed ``unjudged`` result and the tool layer reports it with status ``ok``. Only a
malformed *request* — an unreadable spectrum, a missing mass accuracy, a candidate set
that is too large to send — raises, because those are caller mistakes a retry can fix.

The distinction matters at the boundary. A raise looks like "the tool broke"; an
``unjudged`` result looks like "the tool ran and there is no verdict". Collapsing the
second into the first invites a reader to fill the gap with a guess, which is the one
thing this plugin exists to prevent.
"""

from __future__ import annotations

import csv
import json
import pathlib
import re
import time
from typing import Any, Callable, Sequence

from gate_core import candidates as candidates_module
from gate_core import chemistry, httpstatus, jev, judging, report, shaping, spectrum, transport
from gate_core.errors import (
    BAD_CONFIG,
    BAD_RESPONSE,
    BLOCKED,
    NO_API_KEY,
    NO_CANDIDATES,
    PROXY_AUTH,
    TOOLKIT_UNAVAILABLE,
    GateError,
)

#: Directory names under the output root. Full material on disk, a bounded summary into
#: the conversation.
#:
#: There is deliberately **no** plugin-named level here. The tool layer already resolves the
#: call's output directory to ``<session workspace>/output/dsh-verdict`` and passes it as
#: ``outputDir``, so this module treats that value as the artifact root itself. Adding a
#: ``verdict`` level would produce ``output/dsh-verdict/verdict/...`` and put the plugin's name in two
#: places, which is exactly the confusion the unified layout exists to remove.
STATE_DIR = "states"
QUESTIONS_DIR = "questions"
RESULTS_DIR = "results"
RAW_DIR = "raw"
REPORTS_DIR = "reports"
LOGS_DIR = "logs"


def _output_root(args: dict[str, Any]) -> pathlib.Path | None:
    value = args.get("outputDir")
    if isinstance(value, str) and value.strip():
        return pathlib.Path(value.strip())
    return None


def _run_id(now: float | None = None) -> str:
    return time.strftime("g%Y%m%d-%H%M%S", time.localtime(now))


def _paths(root: pathlib.Path, run_id: str) -> dict[str, pathlib.Path]:
    base = root
    return {
        "state": base / STATE_DIR / f"{run_id}.state.json",
        "questions": base / QUESTIONS_DIR / f"{run_id}.questions.json",
        "result": base / RESULTS_DIR / f"{run_id}.result.json",
        "raw": base / RAW_DIR / f"{run_id}.response.json",
        "report": base / REPORTS_DIR / f"{run_id}.report.md",
        "snapshot": base / LOGS_DIR / f"{run_id}.snapshot.json",
    }


def slice_run_id(run_id: str, index: int) -> str:
    """The run id of one request slice. State and questions are written per slice."""

    return f"{run_id}-p{index}"


def artifact_paths(
    root: pathlib.Path, run_id: str, *, slice_count: int, raw: bool
) -> dict[str, str]:
    """The files a run actually wrote, keyed by what they are.

    ``state`` and ``questions`` are written **per slice**, so their keys carry the slice
    number rather than a bare name: a path printed in the report and followed by a reader has
    to land on a file that exists. Reporting ``<run>.state.json`` for a run that wrote
    ``<run>-p1.state.json`` sent the reader to a name nothing had ever created.

    ``raw`` is listed only when responses were archived. A run in which every request failed
    still produces a result — an ``unjudged`` one — and naming a response file that was never
    written would repeat the same mistake.

    Every name comes from :func:`_paths`, which is the one place that knows what a run's file
    names are, so this list and the files actually written cannot drift apart.
    """

    single = _paths(root, run_id)
    written = {
        "result": str(single["result"]),
        "report": str(single["report"]),
        "snapshot": str(single["snapshot"]),
    }
    if raw:
        written["raw"] = str(single["raw"])
    for index in range(1, slice_count + 1):
        sliced = _paths(root, slice_run_id(run_id, index))
        written[f"state_p{index}"] = str(sliced["state"])
        written[f"questions_p{index}"] = str(sliced["questions"])
    return written


def _write_json(path: pathlib.Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _precision(args: dict[str, Any]) -> float | None:
    value = args.get("precisionPpm")
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise GateError(BAD_CONFIG, f"precisionPpm must be a number, got {value!r}") from None
    if number <= 0:
        raise GateError(
            BAD_CONFIG,
            f"precisionPpm must be positive, got {number}. It is the acquisition's mass "
            "accuracy in ppm; a unit-resolution acquisition has none and cannot enumerate.",
        )
    return number


def _require_chemistry() -> None:
    """Refuse before any chemistry work when the toolkit is not importable.

    RDKit is a declared dependency; a deployment that lacks it should be told so by
    ``verdict_doctor`` and by every chemistry entry point, not by a traceback from deep inside
    a formula parse.
    """

    try:
        chemistry.toolkit_version()
    except chemistry.ChemistryUnavailable as error:
        raise GateError(TOOLKIT_UNAVAILABLE, str(error)) from error


def _bounds(args: dict[str, Any]) -> dict[str, tuple[int, int]] | None:
    """The element bounds this call asked for, validated, or ``None`` for the defaults.

    The tool layer forwards whatever the caller typed as JSON; the shape check lives here so
    an unusable table is refused with a message naming the element and the problem, before
    any enumeration work starts. The overlay itself is
    :func:`gate_core.chemistry.bounds_over_defaults`, so a table that omits an element leaves
    it at its default rather than dropping it from the search.
    """

    value = args.get("bounds")
    if value is None:
        return None
    try:
        return chemistry.bounds_over_defaults(value)
    except ValueError as error:
        raise GateError(BAD_CONFIG, f"bounds is not usable: {error}") from error


def _env_file(args: dict[str, Any]) -> pathlib.Path | None:
    """The `.env` this call was told to read, or ``None`` for the plugin's own.

    The Node layer resolves the same path and forwards it, so both sides read one file. That
    matters: a value named in the file is deliberately *not* forwarded by that layer, which is
    what lets the file outrank the deployment profile without the profile being edited.
    """

    value = args.get("envFile")
    return pathlib.Path(str(value)) if isinstance(value, str) and value.strip() else None


def _setting_int(args: dict[str, Any], name: str, setting: str, default: int) -> int:
    """An integer setting: request argument, then environment, then `.env`, then the default.

    ``name`` is the argument spelling (``maxPeaks``), ``setting`` the ``.env`` setting
    (``max_peaks`` → ``SYSTEMONE_MAX_PEAKS``). A value that is present but unusable is refused
    rather than replaced by the default — see :func:`gate_core.jev.resolve_int`.
    """

    values, path = jev.load_env_file(_env_file(args))
    number, _source = jev.resolve_int(
        setting, param=args.get(name), default=default, values=values, path=path
    )
    return number


def _timeout_s(args: dict[str, Any]) -> float | None:
    """The per-request deadline in seconds, or ``None`` when this call names none.

    ``None`` is not "no deadline": it hands the decision to the resolution chain, so a `.env`
    that names ``SYSTEMONE_TIMEOUT_MS`` is honoured. Defaulting here instead would pin every
    deployment to one compiled number and hide the file.
    """

    value = args.get("requestTimeoutMs")
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise GateError(BAD_CONFIG, f"requestTimeoutMs must be a number, got {value!r}") from None
    if number <= 0:
        raise GateError(BAD_CONFIG, f"requestTimeoutMs must be positive, got {number}")
    return number / 1000.0


def _spectrum_args(args: dict[str, Any]) -> dict[str, Any]:
    """The subset of arguments that select a spectrum from an mzML file."""

    selected: dict[str, Any] = {
        "retention_time_min": args.get("retentionTimeMin"),
        "ms_level": args.get("readMsLevel"),
    }
    if args.get("scanMode") is not None:
        selected["mode"] = args["scanMode"]
    if args.get("windowMin") is not None:
        selected["window_min"] = float(args["windowMin"])
    if args.get("mergeTolerance") is not None:
        selected["merge_tolerance"] = float(args["mergeTolerance"])
    return {key: value for key, value in selected.items() if value is not None or key == "retention_time_min"}


def _load_spectrum(args: dict[str, Any]) -> spectrum.Spectrum:
    """Read the spectrum and record its MS level, which decides what evidence is measurable.

    The level has to come from somewhere. An mzML file states it per scan; a peak CSV cannot carry
    it, which is why `readMsLevel` is an explicit argument. Without this the level stayed unset for
    every peak-CSV input, and an MS2 product-ion spectrum was then treated as MS1 - which is how a
    theoretical precursor isotope pattern came to be compared against a product-ion peak list.
    """

    source = args.get("source")
    if not isinstance(source, str) or not source.strip():
        raise GateError(BAD_CONFIG, "`source` is required: an mzML file or a peak CSV")
    path = pathlib.Path(source.strip())
    loaded = spectrum.read_spectrum(path, **_spectrum_args(args))

    declared = args.get("readMsLevel")
    if isinstance(declared, int) and declared >= 1 and loaded.ms_level is None:
        loaded.ms_level = declared
        loaded.warnings.append(
            f"the MS level was taken from the call (readMsLevel={declared}); a peak CSV cannot carry "
            "it, and it decides whether the precursor isotope envelope is measurable at all"
        )
    return loaded


def _build_candidates(
    args: dict[str, Any],
    loaded: spectrum.Spectrum,
    *,
    precision_ppm: float | None,
    max_total: int,
) -> tuple[
    list[candidates_module.Candidate],
    list[str],
    dict[str, object] | None,
    str,
    dict[str, dict[str, object]],
    shaping.EvidenceAnchor,
    dict[str, object] | None,
    dict[str, object] | None,
]:
    """Build the closed candidate set from whichever sources were given.

    Returns the candidates, warnings, a truncation record when the total limit cut the set down,
    the adduct that was actually used, the evidence-availability map, and — when the enumeration
    source ran — a derivation record naming the parameters it searched and the counters it
    produced. The last one is what makes ``"19 candidates"`` readable: without it the filtered
    set is indistinguishable from the whole mass window.
    Any source that was named but unusable raises, rather than being skipped: a candidate
    set that is quietly smaller than the caller asked for is a judgement about a set the reader
    believes was complete.
    """

    warnings: list[str] = []
    groups: list[Sequence[candidates_module.Candidate]] = []
    adduct_hypotheses: list[str] = []
    adduct = args.get("adduct")
    if not isinstance(adduct, str) or not adduct.strip():
        adduct = candidates_module.DEFAULT_ADDUCT
    adduct = adduct.strip()
    try:
        chemistry.adduct_mass(adduct)
    except ValueError as error:
        raise GateError(BAD_CONFIG, str(error)) from error

    hit_table = args.get("hitTable")
    if isinstance(hit_table, str) and hit_table.strip():
        precursor_for_hits = args.get("precursorMz")
        if precursor_for_hits is None:
            precursor_for_hits = loaded.precursor_mz
        if precursor_for_hits is None:
            # No mass error is computed rather than a guessed one. The molecular ion is
            # not identifiable from a peak list alone — the tallest heavy peak may be an
            # isotope, a fragment or an impurity — and a wrong reference mass produces a
            # mass error in the tens of thousands of ppm, which would then drive a
            # *rejection* on evidence that was never measured. A heuristic is allowed to
            # add a caution; it is not allowed to decide.
            warnings.append(
                "neither the file nor the call supplied a precursor m/z, so no mass error was "
                "computed for the library hits and no mass question will be asked. The "
                "molecular ion cannot be identified reliably from a peak list. Pass "
                "`precursorMz` to enable the mass comparison."
            )
        hits = candidates_module.load_nist_hits(
            pathlib.Path(hit_table.strip()),
            precursor_mz=float(precursor_for_hits) if precursor_for_hits is not None else None,
            adduct=adduct,
        )
        groups.append(hits)
        ion_note = (
            f" Mass errors are computed against the {adduct} ion."
            if precursor_for_hits is not None
            else ""
        )
        warnings.append(
            f"{len(hits)} candidate(s) came from the NIST hit table '{hit_table}'.{ion_note}"
        )

    precursor = args.get("precursorMz")
    if precursor is None:
        precursor = loaded.precursor_mz
    #: The enumeration's parameters and counters, when that source ran. `None` for a hit-table
    #: run: a library search has its own provenance (the result file), and inventing a
    #: derivation for it would suggest a filter that never ran.
    enumeration: dict[str, object] | None = None
    if args.get("enumerateCandidates") is True or (
        args.get("enumerateCandidates") is None and not groups
    ):
        if precursor is None:
            raise GateError(
                BAD_CONFIG,
                "enumeration needs a precursor m/z: pass `precursorMz`, or give a spectrum "
                "that records one, or supply a `hitTable` as the candidate source.",
            )
        enumeration_stats: dict[str, object] = {}
        enumerated = candidates_module.enumerate_candidates(
            float(precursor),
            precision_ppm,
            adducts=[adduct],
            require_integer_rdbe=bool(args.get("requireIntegerRdbe", False)),
            bounds=_bounds(args),
            stats=enumeration_stats,
        )
        groups.append(enumerated)
        adduct_hypotheses = [adduct]
        # The sentence that travels with the archive has to say what the set *is*, not just how
        # many members it has: "19 candidate(s) were enumerated within 5 ppm" reads as "19
        # compositions exist in that window", and it is not true. There are two reasons a
        # composition inside the mass window is not in the set, and they must not be added
        # into one number under one explanation.
        inside = enumeration_stats.get("compositions_in_window")
        dropped_by_rdbe = enumeration_stats.get("dropped_by_rdbe_window")
        dropped_undefined = enumeration_stats.get("dropped_by_undefined_rdbe")
        if isinstance(inside, int) and isinstance(dropped_by_rdbe, int):
            reasons: list[str] = []
            if dropped_by_rdbe:
                reasons.append(
                    f"{dropped_by_rdbe} because their RDBE falls outside "
                    f"{enumeration_stats.get('rdbe_window')}"
                )
            if isinstance(dropped_undefined, int) and dropped_undefined:
                reasons.append(
                    f"{dropped_undefined} because no RDBE is defined for their composition "
                    "(they contain an element the formula does not cover), so they could not be "
                    "tested against the RDBE window"
                )
            dropped_total = dropped_by_rdbe + (
                dropped_undefined if isinstance(dropped_undefined, int) else 0
            )
            exclusion = (
                f"the other {dropped_total} were excluded: " + "; ".join(reasons) + "."
                if reasons
                else "no composition inside the window was excluded by a chemistry filter."
            )
            warnings.append(
                f"{len(enumerated)} of {inside} composition(s) inside {precision_ppm} ppm of "
                f"precursor m/z {float(precursor):.4f} survived the filter; {exclusion} "
                f"The element ranges searched were "
                f"{enumeration_stats.get('element_bounds')}. Mass errors are computed against "
                f"the {adduct} ion."
            )
        else:
            warnings.append(
                f"{len(enumerated)} candidate(s) were enumerated from precursor m/z "
                f"{float(precursor):.4f} within {precision_ppm} ppm under "
                f"{len(adduct_hypotheses)} adduct hypotheses; mass errors are computed against "
                f"the {adduct} ion."
            )
        enumeration = enumeration_stats

    if not groups:
        raise GateError(
            BAD_CONFIG,
            "no candidate source was given. Supply `hitTable` (a candidate table CSV) or let "
            "the enumeration run from a precursor m/z with "
            "`precisionPpm` set. This plugin never invents a candidate.",
        )

    merged, dropped = candidates_module.merge_candidates(*groups, limit=max_total)
    truncation: dict[str, object] | None = None
    if dropped:
        truncation = {"kept": len(merged), "dropped": dropped, "limit": max_total}
        warnings.append(
            f"{dropped} candidate(s) were dropped by the maxCandidatesTotal limit of "
            f"{max_total}, keeping the closest mass errors first. The judgement below is "
            "about the retained set, not about every candidate that was found."
        )

    # Which kinds of evidence this spectrum can actually support. Computed once, recorded in the
    # state and in the snapshot, and used to decide what may be measured below.
    #
    # The rule this enforces: an unavailable measurement is reported as unavailable, never as a
    # number. The mistake it exists to prevent is a real one - a candidate's *precursor* isotope
    # pattern was compared against an MS2 product-ion spectrum, nothing was found at those m/z
    # values, and the candidate was rejected for "isotope mismatch". That mismatch occurs for
    # every candidate, so it carried no information, and it still decided a verdict.
    precursor_for_evidence = args.get("precursorMz")
    if precursor_for_evidence is None:
        precursor_for_evidence = loaded.precursor_mz
    precursor_for_evidence = (
        float(precursor_for_evidence) if precursor_for_evidence is not None else None
    )
    evidence = loaded.evidence_availability(
        precision_ppm=precision_ppm, precursor_mz=precursor_for_evidence
    )
    # An unresolved ambiguity about the MS level is raised where a reader will see it, not left
    # buried in the state: it decides whether the isotope reading means anything.
    caveat = evidence.get("isotope", {}).get("caveat")
    if isinstance(caveat, str):
        warnings.append(caveat)

    # The isotope envelope, anchored on the precursor ion.
    #
    # Two earlier versions of this were wrong in opposite directions, and both mistakes are
    # instructive:
    #
    #   1. anchored on the *base peak* - on a real EI spectrum that reported M+1 = 0.0, because the
    #      base peak was a fragment, so the "M+1" it measured was just the next fragment up;
    #   2. anchored on the precursor but *only when the precursor was the base peak* - that threw
    #      away usable evidence on a spectrum where the precursor was a minor peak.
    #
    # The defensible rule has two parts, and the second is the one that is easy to miss:
    #
    #   * measure from the peak at the precursor m/z, provided that peak is present with
    #     meaningful intensity - the arbitrary "must be the base peak" test is dropped;
    #   * only when the precursor ion is the *intact* molecule, which means MS1. In an MS2
    #     product-ion spectrum the peak at the precursor m/z is a fragment - a neutral loss one or
    #     two daltons down will sit right inside the M+1 window - so its envelope belongs to that
    #     fragment's composition, not to the candidate's. Measuring it and comparing it against
    #     the candidate's theoretical precursor envelope is a category error, and it is why
    #     `evidence_availability` marks isotope not_available for MS2.
    observed: dict[str, float] | None = None
    m0_note = ""
    isotope_peak: tuple[float, float] | None = None
    if evidence["isotope"]["status"] == "available" and precursor_for_evidence is not None:
        # The same predicate that decided availability, so the state cannot claim a reading is
        # available while none was taken - and the measurement window is the one that predicate
        # used, rather than a second copy of the same constant.
        tolerance = spectrum.Spectrum.PEAK_MATCH_TOLERANCE
        usable, share = loaded.anchor_is_usable(
            precursor_for_evidence, tolerance_da=tolerance
        )
        if usable:
            observed = candidates_module.observed_isotope_from_peaks(
                loaded.peaks, precursor_for_evidence, tolerance_da=tolerance
            )
            # The anchor travels with the reading. The state declares what the reading rests on
            # and whether that peak survived the strongest-N reduction; recovering it later by
            # re-matching m/z values would be a second version of the rule above, and the two
            # would eventually disagree.
            isotope_peak = spectrum.strongest_peak_near(
                loaded.peaks, precursor_for_evidence, tolerance
            )
            m0_note = (
                f"anchored on the precursor ion at m/z {precursor_for_evidence:.4f}, which is "
                f"present at {share * 100:.1f}% of the base peak"
            )

    if observed is not None:
        attached = 0
        for candidate in merged:
            if candidate.isotope_theory:
                candidate.isotope_observed = dict(observed)
                attached += 1
        if attached:
            # The counts travel with the percentage: a share of the base peak cannot say whether the
            # peak was near the top of the detector's range, and that is the fact a reader needs to
            # judge the ratio at all. The warning names both causes because a peak list cannot
            # choose between them, and naming one of them was how a saturated MS1 scan came to be
            # explained as a product-ion scan.
            anchor_counts = (
                f"{isotope_peak[1]:,.0f} counts"
                if isotope_peak is not None
                else "an unrecorded intensity"
            )
            warnings.append(
                f"the M+1 and M+2 intensities were read from the peak list (M+1="
                f"{observed['m_plus_1']:.3f}, M+2={observed['m_plus_2']:.3f}), {m0_note} "
                f"({anchor_counts}). Two different things raise these ratios without changing "
                "the molecule, and a peak list cannot tell them apart: a fragment or co-eluting "
                "ion inside the M+1/M+2 windows, and detector saturation, which compresses the "
                "tallest peak first and, when that peak is M+0, raises both ratios together. The "
                "acquisition does not record the detector's linear range. Treat these numbers as "
                "evidence to weigh, not as a measurement."
            )
    elif merged:
        warnings.append(
            f"no isotope envelope was measured: {evidence['isotope']['reason']}. No isotope "
            "question is asked, so the judgement rests on the other evidence alone."
        )

    return (
        merged,
        warnings,
        truncation,
        adduct,
        evidence,
        shaping.EvidenceAnchor(
            precursor_mz=precursor_for_evidence, isotope_peak=isotope_peak
        ),
        candidates_module.derivation_record(
            enumeration, precursor=precursor, candidates=merged
        ),
        enumeration,
    )


def _enumeration_snapshot(
    enumeration: dict[str, object] | None, *, listed: int | None = None
) -> dict[str, object] | None:
    """The same facts, flattened for the parameter snapshot.

    Flat scalars on purpose: the report prints a snapshot row per key, and a nested mapping
    would render as an unreadable one-line dump. ``listed`` is the post-``maxCandidatesTotal``
    count, passed in because the derivation already computed it.
    """

    if enumeration is None:
        return None

    def _scalar(value: object) -> object:
        if isinstance(value, (list, tuple)):
            return ", ".join(str(item) for item in value)
        return value

    facts: dict[str, object] = {
        "adducts": _scalar(enumeration.get("adduct_hypotheses")),
        "tolerance_ppm": enumeration.get("tolerance_ppm"),
        "element_bounds": enumeration.get("element_bounds"),
        "rdbe_window": _scalar(enumeration.get("rdbe_window")),
        "require_integer_rdbe": enumeration.get("require_integer_rdbe"),
        "compositions_in_window": enumeration.get("compositions_in_window"),
        "dropped_by_rdbe_window": enumeration.get("dropped_by_rdbe_window"),
        "dropped_by_integer_rdbe": enumeration.get("dropped_by_integer_rdbe"),
        "candidates_from_source": listed,
        "combinations_visited": enumeration.get("combinations_visited"),
        "max_combinations": enumeration.get("max_combinations"),
        "element_order": _scalar(enumeration.get("element_order")),
        "counts_withheld": enumeration.get("counts_withheld"),
    }
    # A key whose value is unknown is left out rather than recorded as null: the snapshot is
    # read as a list of facts, and "None" in a table cell is a fact about the writer.
    return {key: value for key, value in facts.items() if value is not None}


#: Most formulas one call may carry. A batch is for a table a caller already has; past
#: twenty the rendered summary stops being a summary, and the full table is on disk anyway.
MAX_FORMULAS = 20

#: Largest number of enumerated compositions a call may return inline.
MAX_ENUMERATED = 200

#: Elements a chemist would call the common organic set. A formula outside it is not
#: refused — its counts and masses are still computed — but the reader is told that rules
#: which assume organic valence do not apply.
COMMON_ELEMENTS = frozenset({"C", "H", "N", "O", "S", "F", "Cl", "Br", "I"})


def _derived_path(args: dict[str, Any], kind: str, prefix: str) -> pathlib.Path | None:
    """A path for this call's derived table, or ``None`` when there is no output root.

    The stamp carries nanoseconds as well as the second: the worker is resident across
    calls, so a process id would be the *same* id on the next call and two tables written
    in the same second would silently replace each other. The write itself is exclusive
    (see :func:`_write_csv`), so even a collision fails loudly rather than overwriting.
    """

    root = _output_root(args)
    if root is None:
        return None
    stamp = time.strftime("%Y%m%d-%H%M%S")
    path = root / kind / f"{prefix}-{stamp}-{time.time_ns()}.csv"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _write_csv(path: pathlib.Path, fieldnames: Sequence[str], rows: Sequence[dict[str, Any]]) -> None:
    with path.open("x", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


def _finding(code: str, severity: str, message: str, detail: Any = None) -> dict[str, Any]:
    value: dict[str, Any] = {"code": code, "severity": severity, "message": message}
    if detail is not None:
        value["detail"] = detail
    return value


def _status_of(findings: Sequence[dict[str, Any]]) -> str:
    severities = {finding["severity"] for finding in findings}
    if "error" in severities:
        return "error"
    if "warning" in severities:
        return "warning"
    return "ok"


def _worst_status(statuses: Sequence[str]) -> str:
    rank = {"ok": 0, "warning": 1, "error": 2}
    return max(statuses, key=lambda value: rank.get(value, 0), default="ok")


def _formula_inputs(args: dict[str, Any]) -> list[str]:
    """The formulas this call asked about, as written, validated as a batch."""

    single = args.get("formula")
    batch = args.get("formulas")
    if single is not None and batch is not None:
        raise GateError(
            BAD_CONFIG,
            "give either `formula` (one) or `formulas` (a batch), not both",
        )
    if batch is not None:
        if not isinstance(batch, list) or not batch:
            raise GateError(BAD_CONFIG, "`formulas` must be a non-empty array of formula strings")
        if len(batch) > MAX_FORMULAS:
            raise GateError(
                BAD_CONFIG,
                f"`formulas` carries {len(batch)} entries, above the limit of {MAX_FORMULAS}; "
                "split the table into calls",
            )
        if any(not isinstance(item, str) or not item.strip() for item in batch):
            raise GateError(BAD_CONFIG, "every entry of `formulas` must be a non-empty string")
        return [item.strip() for item in batch]
    if isinstance(single, str) and single.strip():
        return [single.strip()]
    raise GateError(
        BAD_CONFIG,
        "`formula` is required: one formula string, or `formulas` for a batch of up to "
        f"{MAX_FORMULAS}",
    )


def _formula_result(text: str, adduct: str | None, adduct_shift: float | None) -> dict[str, Any]:
    """One formula, parsed and measured. Refusals are results, not exceptions."""

    findings: list[dict[str, Any]] = []
    notes: list[chemistry.ParseNote] = []
    try:
        species = chemistry.Formula.parse(text, notes=notes)
    except chemistry.FormulaSyntaxError as error:
        return {
            "input": text,
            "status": "error",
            "findings": [_finding(error.code, "error", str(error))],
        }
    except ValueError as error:  # defensive: every refusal above is a FormulaSyntaxError
        return {
            "input": text,
            "status": "error",
            "findings": [_finding("INVALID_FORMULA", "error", str(error))],
        }

    for note in notes:
        findings.append(_finding(note.code, "warning", note.message, dict(note.detail)))

    counts = species.as_dict
    value: dict[str, Any] = {
        "input": text,
        "status": "ok",
        "hillFormula": chemistry.hill_formula(counts),
        "formulaAsGiven": text,
        "charge": species.charge,
        "componentCount": len(species.components),
        "components": [
            {
                "label": component.label,
                "formula": str(component),
                "charge": component.charge,
                "counts": component.as_dict,
            }
            for component in species.components
        ],
        "neutralMass": round(chemistry.monoisotopic_mass(species), 6),
        "averageMass": round(chemistry.average_mass(species), 6),
    }

    if len(species.components) > 1:
        findings.append(
            _finding(
                "MULTIPLE_COMPONENTS",
                "info",
                f"the formula has {len(species.components)} components; the total composition "
                f"{value['hillFormula']} is what the masses and the isotope pattern describe",
                {"componentCount": len(species.components)},
            )
        )

    outside = sorted(symbol for symbol in counts if symbol not in COMMON_ELEMENTS)
    if outside:
        findings.append(
            _finding(
                "ELEMENTS_OUTSIDE_COMMON_SET",
                "info",
                "the formula contains elements outside the usual organic set (C, H, N, O, S and "
                "the halogens); their counts and masses are computed, but rules that assume "
                "organic valence do not apply",
                {"elements": outside},
            )
        )

    rdbe_value = chemistry.rdbe(species)
    if rdbe_value is None:
        findings.append(
            _finding(
                "RDBE_NOT_COMPUTED",
                "warning",
                "the value was withheld: "
                + str(chemistry.rdbe_unavailable_reason(species)),
                {"unsupportedElements": sorted(s for s in counts if s not in chemistry.RDBE_ELEMENTS)},
            )
        )
    else:
        value["rdbe"] = round(rdbe_value, 4)
        if rdbe_value < 0:
            findings.append(
                _finding(
                    "RDBE_NEGATIVE",
                    "warning",
                    f"the ring-and-double-bond equivalent is {rdbe_value:g}, which is negative; "
                    "no neutral closed-shell molecule has a negative value, so either a count is "
                    "wrong or this is an ion or a radical",
                    {"rdbe": round(rdbe_value, 4)},
                )
            )
        convention = chemistry.rdbe_convention_note(species)
        if convention is not None:
            value["rdbeConvention"] = convention
            findings.append(_finding("RDBE_CONVENTION", "info", convention))

    try:
        pattern = chemistry.isotope_pattern(species)
    except ValueError as error:
        findings.append(
            _finding("ISOTOPE_NOT_COMPUTED", "warning", f"the isotope pattern was not computed: {error}")
        )
    else:
        value["isotopeTheory"] = {
            key: round(number, 6) for key, number in pattern.as_dict().items()
        }
        value["isotopeRatios"] = {
            "relativeTo": "monoisotopic peak (M+0)",
            **{key: round(number, 6) for key, number in pattern.as_observed_ratios().items()},
        }
        monoisotopic = pattern.envelope.get(0, 0.0)
        value["isotopeEnvelope"] = (
            [
                {"shift": shift, "relativeToM0": round(share / monoisotopic, 6)}
                for shift, share in pattern.envelope.items()
            ]
            if monoisotopic > 0.0
            else []
        )

    if adduct is not None:
        if species.charge != 0:
            findings.append(
                _finding(
                    "ADDUCT_ON_CHARGED_FORMULA",
                    "error",
                    f"the formula carries a net charge of {species.charge:+d} and `adduct` was "
                    "also given; the adduct applies to a neutral composition, so the two are "
                    "contradictory. Give a neutral formula with the adduct, or the ion formula "
                    "without one",
                    {"charge": species.charge, "adduct": adduct},
                )
            )
        elif adduct_shift is not None:
            value["ionMass"] = round(value["neutralMass"] + adduct_shift, 6)
            value["ion"] = adduct
    elif species.charge != 0 and value["neutralMass"] is not None:
        value["ionMass"] = round(chemistry.ion_monoisotopic_mass(species), 6)
        value["ion"] = str(species)

    value["status"] = _status_of(findings)
    if findings:
        value["findings"] = findings
    return value


def op_formula(args: dict[str, Any]) -> dict[str, Any]:
    """Parse formulas and report their numbers. Pure arithmetic: no network, no files needed."""

    _require_chemistry()
    adduct = args.get("adduct")
    adduct_shift: float | None = None
    if adduct is not None:
        if not isinstance(adduct, str) or not adduct.strip():
            raise GateError(BAD_CONFIG, "`adduct` must be a non-empty adduct label")
        adduct = adduct.strip()
        try:
            adduct_shift, _charge = chemistry.adduct_mass(adduct)
        except ValueError as error:
            raise GateError(BAD_CONFIG, f"adduct is not usable: {error}") from error

    inputs = _formula_inputs(args)
    results = [_formula_result(text, adduct, adduct_shift) for text in inputs]

    payload: dict[str, Any] = {
        "ok": True,
        "status": _worst_status([result["status"] for result in results]),
        "chemistryRules": chemistry.CHEMISTRY_RULES,
        "toolkit": chemistry.toolkit_version(),
        "count": len(results),
        "results": results,
    }
    if adduct is not None:
        payload["adduct"] = adduct
    if len(results) > 1:
        path = _derived_path(args, "formulas", "formulas")
        if path is not None:
            _write_csv(
                path,
                [
                    "input", "status", "hillFormula", "charge", "componentCount", "neutralMass",
                    "ionMass", "averageMass", "rdbe", "m_plus_1", "m_plus_2", "findings",
                ],
                [
                    {
                        **result,
                        "m_plus_1": result.get("isotopeRatios", {}).get("m_plus_1"),
                        "m_plus_2": result.get("isotopeRatios", {}).get("m_plus_2"),
                        "findings": " | ".join(
                            f"{finding['severity']}:{finding['code']}"
                            for finding in result.get("findings", [])
                        ),
                    }
                    for result in results
                ],
            )
            payload["csvPath"] = str(path)
    return payload


def _limit(args: dict[str, Any], name: str = "limit", default: int = 20) -> int:
    value = args.get(name, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or int(value) != value:
        raise GateError(BAD_CONFIG, f"`{name}` must be a whole number, got {value!r}")
    number = int(value)
    if number < 1 or number > MAX_ENUMERATED:
        raise GateError(
            BAD_CONFIG, f"`{name}` must be between 1 and {MAX_ENUMERATED}, got {number}"
        )
    return number


def op_enumerate(args: dict[str, Any]) -> dict[str, Any]:
    """Compositions consistent with an observed m/z. Pure arithmetic: no network, no model."""

    _require_chemistry()
    raw_precursor = args.get("precursorMz")
    try:
        precursor = float(raw_precursor)
    except (TypeError, ValueError):
        raise GateError(
            BAD_CONFIG,
            "`precursorMz` is required: the observed precursor m/z, in Th. It is never "
            "inferred from a peak list, because the molecular ion cannot be identified "
            "reliably from peaks alone",
        ) from None
    if precursor <= 0:
        raise GateError(BAD_CONFIG, f"`precursorMz` must be positive, got {precursor}")

    precision = _precision(args)
    adduct_value = args.get("adduct")
    adduct = (
        adduct_value.strip()
        if isinstance(adduct_value, str) and adduct_value.strip()
        else candidates_module.DEFAULT_ADDUCT
    )
    try:
        chemistry.adduct_mass(adduct)
    except ValueError as error:
        raise GateError(BAD_CONFIG, f"adduct is not usable: {error}") from error

    limit = _limit(args)
    stats: dict[str, object] = {}
    try:
        found = candidates_module.enumerate_candidates(
            precursor,
            precision,
            adducts=[adduct],
            require_integer_rdbe=bool(args.get("requireIntegerRdbe", False)),
            # Tool-facing: the set is the answer, so a composition whose RDBE is undefined is
            # shown with the value absent rather than dropped as a plausibility filter would.
            keep_undefined_rdbe=True,
            bounds=_bounds(args),
            stats=stats,
        )
    except GateError as error:
        if error.code != NO_CANDIDATES:
            raise
        found = []

    derivation = candidates_module.derivation_record(stats, precursor=precursor, candidates=found)
    rows: list[dict[str, Any]] = []
    for candidate in found:
        entry = candidate.as_state()
        if candidate.rdbe is None:
            # Structured, so the rendered summary can say *why* the value is absent rather
            # than only that it is. Parsing the formula again is cheaper than carrying the
            # counts through Candidate for this one field.
            try:
                species = chemistry.Formula.parse(candidate.formula)
            except ValueError:
                pass
            else:
                entry["rdbe_unsupported"] = sorted(
                    symbol for symbol in species.as_dict if symbol not in chemistry.RDBE_ELEMENTS
                )
        if candidate.reader_notes:
            entry["notes"] = list(candidate.reader_notes)
        rows.append(entry)

    payload: dict[str, Any] = {
        "ok": True,
        "status": "ok",
        "chemistryRules": chemistry.CHEMISTRY_RULES,
        "toolkit": chemistry.toolkit_version(),
        "precursorMz": precursor,
        "adduct": adduct,
        "count": len(found),
        "candidates": rows[:limit],
        "derivation": derivation,
    }
    if precision is not None:
        payload["precisionPpm"] = precision
    if len(found) > limit:
        payload["omitted"] = len(found) - limit
        payload["note"] = (
            f"{len(found) - limit} further composition(s) are not listed here; the complete "
            "table is in the CSV named by `csvPath`"
        )
    if not found:
        payload["status"] = "ok"
        payload["note"] = (
            "no composition lies inside this window under the stated bounds. That is an answer, "
            "not a failure: widen `precisionPpm` or the element bounds to search further"
        )
    path = _derived_path(args, "enumerations", "enumeration")
    if path is not None:
        _write_csv(
            path,
            [
                "formula", "neutral_mass", "mass_error_ppm", "rdbe", "m_plus_1", "m_plus_2",
                "rdbe_unsupported",
            ],
            [
                {
                    "formula": row.get("formula"),
                    "neutral_mass": row.get("neutral_mass"),
                    "mass_error_ppm": (row.get("mass_error_ppm_by_adduct") or {}).get(adduct),
                    "rdbe": row.get("rdbe"),
                    "m_plus_1": (row.get("isotope_theory") or {}).get("m_plus_1"),
                    "m_plus_2": (row.get("isotope_theory") or {}).get("m_plus_2"),
                    "rdbe_unsupported": " ".join(row.get("rdbe_unsupported") or []),
                }
                for row in rows
            ],
        )
        payload["csvPath"] = str(path)
    return payload


def op_ping(args: dict[str, Any]) -> dict[str, Any]:
    """Handshake. Reports ability, never the key."""

    config = jev.load_config(
        api_key_env=str(args.get("apiKeyEnv") or jev.DEFAULT_API_KEY_ENV),
        model=args.get("model") if isinstance(args.get("model"), str) else None,
        base_url=args.get("baseUrl") if isinstance(args.get("baseUrl"), str) else None,
        env_file=_env_file(args),
    )
    environment = jev.describe_environment(config)
    return {
        "ok": True,
        "version": "0.1.0",
        "apiKeyPresent": environment["api_key_present"],
        "sdkAvailable": environment["sdk_available"],
        "python": __import__("sys").version.split()[0],
    }


#: Probed statuses that mean a judgement cannot run here, even though the host answered. They are
#: kept apart from ``reachable``: a 451 proves the network works and proves the judgement will be
#: refused, and collapsing those two facts is what let this check report "ready" on a machine that
#: could not judge anything. Which statuses those are is decided by ``httpstatus``, never here.


def _probe_endpoint(base_url: str, timeout_s: float = 10.0) -> tuple[bool, str, dict[str, Any]]:
    """Whether the judgement-backend host can be reached at all, with no credentials sent.

    This is a deliberately crude reachability probe, and it is here because the two failures
    it distinguishes look identical from the tool layer and need opposite responses:

    * the host is unreachable (proxy, TLS trust store, firewalled) — nothing will work until
      the network is fixed, so the SDK being missing is beside the point;
    * the host answers with 401 or 403 — the network is fine and the *key* is the problem.

    A HEAD request is used so nothing is sent and nothing is charged. Any HTTP status at all
    counts as reachable, including an error status.

    The third element is the evidence behind the sentence: the status that came back, the stack
    that was probed, and the proxy the probe went through (credentials removed). The sentence
    alone used to say "this is an authentication question rather than a network one" for a 404, a
    407, a 451 and a 500 alike, which is a diagnosis the status does not support.

    ``checkStatus`` in those facts answers a different question from ``reachable``: whether a
    judgement can run here. It is ``fail`` exactly where the difference matters.
    """

    import ssl
    import urllib.error

    status: int | None = None
    proxy = transport.proxy_for(base_url)
    facts: dict[str, Any] = {
        "stack": "urllib",
        "endpointProbed": base_url,
        "proxy": proxy,
        "proxySource": transport.proxy_source(),
    }

    def finish(
        reachable: bool, detail: str, check_status: str, code: str | None = None
    ) -> tuple[bool, str, dict[str, Any]]:
        facts["httpStatus"] = status
        facts["checkStatus"] = check_status
        if code is not None:
            facts["code"] = code
        return reachable, detail, facts

    # Built per call on purpose: the module-level opener inside `urllib.request.urlopen` freezes
    # the proxy configuration at its first use, and this worker answers many calls per process.
    request = urllib.request.Request(base_url, method="HEAD")
    try:
        with transport.fresh_open(request, timeout=timeout_s) as response:
            status = getattr(response, "status", None)
            return finish(
                True,
                f"'{base_url}' answered; the network path is open (no credentials were sent)",
                "ok",
            )
    except urllib.error.HTTPError as error:
        status = error.code
        reading = httpstatus.classify(error.code)

        if reading.code == NO_API_KEY:
            # The shared reading says "the API rejected the credentials", which is true of a
            # judgement and false of this probe: it sends none. A 401/403 here answers the network
            # question and leaves the key question to the check that reads the key.
            check_status = "ok"
            detail = (
                f"'{base_url}' answered HTTP {error.code}; the host is reachable and no "
                "credentials were sent, so this is a credential question rather than a network "
                "one. The api key check above says whether a key is configured at all."
            )
        elif reading.code in (BLOCKED, PROXY_AUTH):
            # Reachable and unusable: the distinction this check exists to keep.
            check_status = "fail"
            detail = f"'{base_url}' answered HTTP {error.code}: {reading.message}"
        else:
            # The host answered and this status leaves the question open: a 404 is usually the
            # URL, a 5xx is the server, and neither says this machine cannot judge.
            check_status = "warn"
            detail = f"'{base_url}' answered HTTP {error.code}: {reading.message}"
        return finish(True, detail, check_status, reading.code)
    except urllib.error.URLError as error:
        reason = getattr(error, "reason", error)
        if isinstance(reason, ssl.SSLError) or "ssl" in str(reason).lower():
            return finish(
                False,
                f"TLS to '{base_url}' could not be established: {reason}. This is usually a "
                "proxy or trust-store problem rather than a missing package — note that it also "
                "blocks `pip install`, so a machine in this state cannot fetch the SDK either.",
                "fail",
            )
        return finish(False, f"'{base_url}' could not be reached: {reason}", "fail")
    except (TimeoutError, OSError) as error:
        return finish(
            False, f"'{base_url}' could not be reached within {timeout_s} s: {error}", "fail"
        )


def _reachability_fix(facts: dict[str, Any], reachable: bool) -> str:
    """What a reader should do about the probe's result. Empty when there is nothing to do."""

    code = facts.get("code")
    if reachable and facts.get("checkStatus") == "ok":
        return ""
    if code == BLOCKED:
        return (
            "this is a region or policy block, not a credential or network problem: point "
            "base_url at a backend that serves this region (the README covers switching "
            "backends). Retrying, re-keying and re-routing the proxy all change nothing."
        )
    if code == PROXY_AUTH:
        return (
            "a proxy in front of the judgement backend wants its own credentials: fix the proxy "
            "configuration. "
            "The API key is not involved."
        )
    if not reachable:
        return (
            "check the proxy, the TLS trust store and outbound access to the judgement-backend "
            "host. "
            "This is an unauthenticated HEAD request: a 401 or 403 means the host IS "
            "reachable and the credentials are a separate question."
        )
    return (
        "the host answered, so the network path is open; this status is about the URL or the "
        "server rather than about access from this machine."
    )


def op_check(args: dict[str, Any]) -> dict[str, Any]:
    """Environment check. Never repairs anything: it reports, and the caller decides."""

    from gate_core import __version__

    config = jev.load_config(
        api_key_env=str(args.get("apiKeyEnv") or jev.DEFAULT_API_KEY_ENV),
        model=args.get("model") if isinstance(args.get("model"), str) else None,
        base_url=args.get("baseUrl") if isinstance(args.get("baseUrl"), str) else None,
        timeout_s=_timeout_s(args),
        env_file=_env_file(args),
    )
    environment = jev.describe_environment(config)

    checks: list[dict[str, Any]] = []

    key_ok = bool(environment["api_key_present"])
    checks.append(
        {
            "name": "api key",
            "status": "ok" if key_ok else "fail",
            "detail": (
                f"found via {environment['api_key_source']}"
                if key_ok
                else f"no value in the {environment['api_key_env']} environment variable and none "
                "in the .env file beside package.json"
            ),
            "fix": (
                ""
                if key_ok
                else f"set {environment['api_key_env']}, or copy .env.example to .env and fill it in"
            ),
        }
    )

    sdk_ok = bool(environment["sdk_available"])
    checks.append(
        {
            "name": "client sdk",
            "status": "ok" if sdk_ok else "warn",
            "detail": (
                f"typesafe_sdk {environment['sdk_version']} is importable"
                if sdk_ok
                else "typesafe_sdk is not importable by this interpreter; the documented HTTP "
                "endpoint will be used instead, which works but skips the SDK's own retry policy"
            ),
            "fix": "" if sdk_ok else (
                "install requirements.txt into the interpreter named by pythonPath "
                "(see README §2). The SDK is optional and changes only the transport."
            ),
        }
    )

    try:
        toolkit = chemistry.toolkit_version()
    except chemistry.ChemistryUnavailable as error:
        checks.append(
            {
                "name": "chemistry toolkit",
                "status": "fail",
                "detail": str(error),
                "fix": (
                    "install requirements.txt into the interpreter named by pythonPath; rdkit is "
                    "required for every mass, RDBE and isotope calculation"
                ),
            }
        )
    else:
        checks.append(
            {
                "name": "chemistry toolkit",
                "status": "ok",
                "detail": f"rdkit {toolkit} is importable",
                "fix": "",
            }
        )

    probe_requested = args.get("probeEndpoint") is not False
    if probe_requested:
        reachable, detail, probe_facts = _probe_endpoint(str(environment["base_url"]))
        # Which transport a judgement would actually use. The probe is always the standard
        # library, so naming the deployment's own transport is what lets a reader see that the
        # check and the judgement are not necessarily the same path.
        probe_facts["transport"] = "typesafe_sdk" if environment["sdk_available"] else "urllib"
        checks.append(
            {
                "name": "endpoint reachability",
                "status": str(probe_facts.get("checkStatus") or ("ok" if reachable else "fail")),
                "detail": detail,
                "fix": _reachability_fix(probe_facts, reachable),
                "facts": probe_facts,
            }
        )

    output_dir = args.get("outputDir")
    if isinstance(output_dir, str) and output_dir.strip():
        target = pathlib.Path(output_dir.strip())
        try:
            target.mkdir(parents=True, exist_ok=True)
            probe = target / ".write-probe"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
            writable, detail = True, f"'{target}' is writable"
        except OSError as error:
            writable, detail = False, f"'{target}' is not writable: {error}"
        checks.append(
            {
                "name": "output directory",
                "status": "ok" if writable else "fail",
                "detail": detail,
                "fix": "" if writable else "choose a writable outputDir, or grant access",
            }
        )

    precision = args.get("precisionPpm")
    precision_ok = precision is not None and float(precision) > 0
    checks.append(
        {
            "name": "mass accuracy",
            "status": "ok" if precision_ok else "warn",
            "detail": (
                f"precisionPpm = {precision}"
                if precision_ok
                else "no precisionPpm is configured, so the enumeration source cannot run and no "
                "mass question will be asked; the NIST hit table source still works"
            ),
            "fix": "" if precision_ok else "set precisionPpm for accurate-mass data (see README)",
        }
    )

    freshness = jev.source_freshness()
    stale = bool(freshness.get("changed_since_import"))
    checks.append(
        {
            "name": "worker code",
            "status": "warn" if stale else "ok",
            "detail": (
                "the resident worker imported its modules from "
                f"'{freshness.get('package_dir')}', and those files have changed since: every "
                "answer from this worker is still coming from the old code"
                if stale
                else f"the modules under '{freshness.get('package_dir')}' are unchanged since "
                "this worker imported them"
            ),
            "fix": (
                "restart the plugin (or the DSH session) so the resident worker reloads — "
                "re-running a tool call is not enough"
                if stale
                else ""
            ),
            "facts": dict(freshness),
        }
    )

    failures = [check for check in checks if check["status"] == "fail"]
    return {
        "ok": not failures,
        "version": __version__,
        "environment": environment,
        "checks": checks,
        "note": (
            "This check reports the environment; it never changes it. "
            + (
                "Reachability was probed with one unauthenticated request to the configured "
                "judgement-backend host — no credentials are sent, which is the only reason it "
                "can be reported here at all. "
                "Pass probeEndpoint=false for a check that touches no network. "
                if probe_requested
                else "Reachability was not probed (probeEndpoint=false), so this check touched "
                "no network. "
            )
            + "The probe re-reads the proxy configuration on every call and reports which proxy it "
            "went through, and it always uses the standard library: a deployment that sends with "
            "the client SDK is probing a different transport than the one a judgement uses. A "
            "reachable host does not prove the credentials work, and a 451 shows that a reachable "
            "host does not prove a judgement can run: the first verdict_judge call is what establishes "
            "both."
        ),
    }


def op_shape(args: dict[str, Any]) -> dict[str, Any]:
    """Build the state and questions without sending anything. Never touches the network."""

    _require_chemistry()
    loaded = _load_spectrum(args)
    precision_ppm = _precision(args)
    max_peaks = _setting_int(args, "maxPeaks", "max_peaks", 20)
    max_total = _setting_int(args, "maxCandidatesTotal", "max_candidates_total", 40)

    found, warnings, truncation, adduct, evidence, anchor, derivation, _ = _build_candidates(
        args, loaded, precision_ppm=precision_ppm, max_total=max_total
    )

    request = shaping.build_request(
        peaks=loaded.peaks,
        candidates=found,
        spectrum_facts=loaded.facts(evidence),
        precision_ppm=precision_ppm,
        adduct_hypotheses=[adduct] if args.get("enumerateCandidates") is not False else [],
        max_peaks=max_peaks,
        truncation=truncation,
        notes=loaded.warnings,
        anchor=anchor,
        derivation=derivation,
    )
    budget = request.budget()

    return {
        "ok": True,
        "sent": False,
        # Everything small comes first and the two bulk blocks come last. The tool layer renders
        # this through a 7k-character cap that cuts the *tail*, so a field ordered after a
        # thousands-of-peaks `state` is a field the reader never sees.
        "candidateCount": len(found),
        "sources": candidates_module.summarize_sources(found),
        "budget": {
            **budget,
            "state_plus_longest_question": budget["state_tokens"] + budget["longest_question_tokens"],
            "budget_tokens": shaping.STATE_BUDGET_TOKENS,
        },
        "evidence": evidence,
        "questionCandidates": request.question_candidates,
        "warnings": warnings + list(request.warnings),
        "note": (
            "This is the exact request body that verdict_judge would send, minus the API call. "
            "Reviewing it costs nothing and needs no key."
        ),
        "state": request.state,
        "questions": request.questions,
    }


def op_run_gate(args: dict[str, Any]) -> dict[str, Any]:
    """The whole pipeline: shape, judge, order, archive, render."""

    _require_chemistry()
    loaded = _load_spectrum(args)
    precision_ppm = _precision(args)
    max_peaks = _setting_int(args, "maxPeaks", "max_peaks", 20)
    max_total = _setting_int(args, "maxCandidatesTotal", "max_candidates_total", 40)
    per_request = _setting_int(args, "maxCandidatesPerRequest", "max_candidates_per_request", 10)

    found, warnings, truncation, adduct, evidence, anchor, derivation, enumeration = _build_candidates(
        args, loaded, precision_ppm=precision_ppm, max_total=max_total
    )

    config = jev.load_config(
        api_key_env=str(args.get("apiKeyEnv") or jev.DEFAULT_API_KEY_ENV),
        model=args.get("model") if isinstance(args.get("model"), str) else None,
        base_url=args.get("baseUrl") if isinstance(args.get("baseUrl"), str) else None,
        timeout_s=_timeout_s(args),
        env_file=_env_file(args),
    )

    root = _output_root(args)
    run_id = str(args.get("runId") or _run_id())
    snapshot: dict[str, object] = {
        "source": str(args.get("source")),
        "run_id": run_id,
        "model_requested": config.model,
        "precision_ppm": precision_ppm,
        "max_peaks": max_peaks,
        "max_candidates_per_request": per_request,
        "max_candidates_total": max_total,
        "candidate_count": len(found),
        "candidate_sources": candidates_module.summarize_sources(found),
        "truncation": truncation,
        "assumed_adduct": adduct,
        "adduct_hypotheses_enumerated": [adduct],
        "evidence_available": {kind: entry["status"] for kind, entry in evidence.items()},
        "numeric_policy": (
            "mass errors, RDBE and theoretical isotope intensities are computed by this "
            "plugin; the model is asked only whether a computed value is acceptable"
        ),
    }
    enumeration_snapshot = _enumeration_snapshot(
        enumeration,
        listed=derivation.get("candidates_from_source") if derivation else None,
    )
    if enumeration_snapshot is not None:
        snapshot["enumeration"] = enumeration_snapshot

    slices = shaping.split_candidates(found, per_request)
    if len(slices) > 1:
        warnings.append(
            f"the candidate set was sent in {len(slices)} requests of at most {per_request} "
            "candidates each. Every request carried the same spectrum, and each candidate was "
            "asked about exactly once."
        )

    responses: list[jev.JevResponse] = []
    answered: list[tuple[Sequence[candidates_module.Candidate], jev.JevResponse]] = []
    failures: list[tuple[int, GateError]] = []
    proxies_before = transport.proxies_in_effect()
    for index, group in enumerate(slices, start=1):
        request = shaping.build_request(
            peaks=loaded.peaks,
            candidates=group,
            spectrum_facts=loaded.facts(evidence),
            precision_ppm=precision_ppm,
            adduct_hypotheses=[adduct] if args.get("enumerateCandidates") is not False else [],
            max_peaks=max_peaks,
            truncation=truncation,
            notes=loaded.warnings,
            anchor=anchor,
            derivation=derivation,
        )
        if root is not None:
            paths = _paths(root, slice_run_id(run_id, index))
            _write_json(paths["state"], request.state)
            _write_json(paths["questions"], request.questions)
        try:
            response = jev.judge(request.state, request.questions, config)
        except GateError as error:
            failures.append((index, error))
        else:
            # Paired with its own group here, where both are known, never by position later: a
            # failed request leaves a hole in the sequence, and zipping the responses back onto
            # the slices would hand one slice's answers to another slice's candidates - a verdict
            # attributed to the wrong composition, which nothing downstream could detect.
            responses.append(response)
            answered.append((group, response))
        snapshot[f"request_{index}_questions"] = len(request.questions)
        snapshot[f"request_{index}_candidates"] = len(group)
        snapshot[f"request_{index}_budget"] = request.budget()

    # Where the bytes went, and whether that answer changed while they were being sent. Written
    # here, on the shared path, because the answered branch was the only place that recorded a
    # transport fact: a run that failed — the run a reader most needs to explain — carried none.
    # A proxy setting that moved between the first and last request is itself an explanation for a
    # failure that looks like a network fault.
    snapshot["transport"] = jev.transport_label(config)
    snapshot["delivery_setting"] = config.delivery
    if config.max_len is not None:
        # Recorded because it changes what the backend could see, so a run with and a run without
        # it are not comparable — and because "why did the truncation stop?" is answered here.
        snapshot["max_len"] = config.max_len
    snapshot["proxy"] = transport.proxy_for(config.endpoint)
    snapshot["proxy_changed_during_request"] = proxies_before != transport.proxies_in_effect()

    # What the backend said about its own input, per request, verbatim. Recorded even when it said
    # it read everything (`truncated: false`): "declared complete" and "declared nothing" are two
    # different statements, and only the first one is evidence.
    providers: dict[str, object] = {
        f"request_{index}": response.provider_truncation
        for index, response in enumerate(responses, start=1)
        if response.provider_truncation
    }
    if providers:
        snapshot["provider_truncation"] = providers
    truncated_slices = [
        index
        for index, (_group, response) in enumerate(answered, start=1)
        if jev.declares_truncation(response)
    ]
    if truncated_slices:
        dropped = "; ".join(
            filter(
                None,
                (
                    jev.describe_truncation(response)
                    for _group, response in answered
                    if jev.declares_truncation(response)
                ),
            )
        )
        warnings.append(
            f"{len(truncated_slices)} of {len(answered)} answered request(s) declared their own "
            f"input truncated ({dropped or 'no detail given'}). The answers are archived as they "
            "arrived, but a verdict computed from a truncated prompt is not a determined verdict: "
            "those candidates are marked provider_truncated."
        )

    if failures or not responses:
        error = failures[0][1] if failures else GateError(BAD_RESPONSE, "no request was sent")
        for index, failure in failures[1:]:
            warnings.append(f"request {index} also failed: {failure.code} — {failure.message}")
        warnings.append(
            f"{len(failures)} of {len(slices)} request(s) failed, so no candidate was judged: a "
            "candidate set judged only in part is not a judged set. The state and questions of "
            "every slice are on disk; re-run to judge the whole set."
        )
        result = judging.unjudged_result(found, error, snapshot=snapshot, warnings=warnings)
    else:
        # The two global questions are asked in every slice and carry the same state, so
        # any slice answers them. The first is used, and the snapshots of the others stay
        # on disk for a reader who wants to check they agreed.
        first_index, first = answered[0]
        global_quality = first.answers.get(shaping.DATA_QUALITY_ID)
        global_covers = first.answers.get(shaping.CANDIDATE_SET_COVERS_ID)
        for index, response in answered[1:]:
            other = response.answers.get(shaping.DATA_QUALITY_ID)
            if other is not None and global_quality is not None and other.choice != global_quality.choice:
                warnings.append(
                    f"the data-quality question answered '{other.choice}' in request {index} "
                    f"and '{global_quality.choice}' in request {first_index}; the two requests "
                    "carried the same spectrum, so this disagreement is a property of the "
                    "judgement rather than of the data"
                )

        per_slice = _collect_per_slice(answered, loaded, precision_ppm, max_peaks, evidence, anchor)
        verdicts = [verdict for group in per_slice for verdict in group]
        quality_probabilities = global_quality.probabilities if global_quality else {}
        quality_undetermined = bool(
            quality_probabilities
            and max(quality_probabilities.values()) <= judging.MARGINAL_CHOICE_PROBABILITY
        )
        result = judging.GateResult(
            verdicts=judging.order_verdicts(verdicts),
            data_quality=global_quality.choice if global_quality else None,
            data_quality_confidence=global_quality.confidence if global_quality else None,
            data_quality_probabilities=quality_probabilities,
            data_quality_undetermined=quality_undetermined,
            candidate_set_covers=global_covers.noul if global_covers else None,
            model=first.model,
            delivery=first.delivery,
            snapshot=snapshot,
            warnings=warnings,
        )
        if quality_undetermined:
            result.warnings.append(
                "the data-quality question was underdetermined: no option exceeded "
                f"{judging.MARGINAL_CHOICE_PROBABILITY}, so "
                f"'{result.data_quality}' is the argmax of a flat distribution and says nothing "
                "about the spectrum. Treat every verdict below it as carrying no identification "
                "weight."
            )
        if result.candidate_set_covers is not None and result.candidate_set_covers >= judging.NOUL_YES_THRESHOLD:
            result.warnings.append(
                "the completeness question answered that the responsible compound could "
                "plausibly be absent from the candidate set, so no verdict here is an "
                "identification; widen the candidate source and run again"
            )
        if not result.usable_for_identification and result.carried_forward:
            result.warnings.append(
                "candidates were carried forward even though the spectrum was judged unable "
                "to support a judgement; treat the verdicts as carrying no identification weight"
            )
        # This path builds the result itself rather than going through `judging.collect`, so the
        # baseline has to be attached here too. Leaving it out is exactly how the report came to
        # claim "no baseline to compare against" for a library-hit run that had one.
        result.baseline = judging.baseline_delta(found, result)

    snapshot["model_reported"] = result.model
    snapshot["delivery"] = result.delivery

    written: dict[str, str] = {}
    if root is not None:
        paths = _paths(root, run_id)
        # Through the archive writer, not through `as_dict()` directly: one serialiser means the
        # file the report is rendered from and the file `verdict_report` later re-reads are the same
        # shape, including `reject_reason_distribution`.
        judging.write_archive(result, paths["result"])
        wrote_raw = bool(responses)
        if wrote_raw:
            _write_json(
                paths["raw"],
                {
                    "model": result.model,
                    "delivery": result.delivery,
                    "response_count": len(responses),
                    "raw": [response.raw for response in responses],
                },
            )
        written = artifact_paths(root, run_id, slice_count=len(slices), raw=wrote_raw)
        markdown = report.render_report(
            judging.read_archive(paths["result"]),
            run_id=run_id,
            paths=written,
        )
        paths["report"].parent.mkdir(parents=True, exist_ok=True)
        paths["report"].write_text(markdown, encoding="utf-8")
        _write_json(paths["snapshot"], snapshot)

    return {
        "ok": True,
        "runId": run_id,
        # Small fields first, bulk last: the tool layer renders this through a 7k-character cap
        # that cuts the tail, and `paths` is the pointer the truncation notice tells the reader to
        # follow. Ordered after `result` (every verdict plus the whole snapshot) it was cut off at
        # ten candidates - the default pack size.
        "summary": report.render_summary(result),
        "conclusions": list(report.summarize_conclusions(result)),
        "paths": written,
        "warnings": result.warnings,
        "readerContract": report.READER_CONTRACT,
        "result": result.as_dict(),
    }


def _collect_per_slice(
    answered: Sequence[tuple[Sequence[candidates_module.Candidate], jev.JevResponse]],
    loaded: spectrum.Spectrum,
    precision_ppm: float | None,
    max_peaks: int,
    evidence: dict[str, dict[str, object]],
    anchor: shaping.EvidenceAnchor,
) -> list[list[judging.CandidateVerdict]]:
    """Collect each slice's verdicts against the slice's own question mapping.

    Each response arrives already paired with the group it answered, so a slice whose request
    failed simply has no entry here rather than shifting every later response onto the wrong
    candidates. Pairing by position (`zip(slices, responses)`) is only correct while a failure
    discards the whole run, and silently wrong the moment that changes.

    The request is rebuilt **only to recover the question-id to candidate-id mapping**, and
    nothing else about it is read. The spectrum facts and the evidence anchor are passed in for
    the same reason they were given to the sent request - so the mapping comes from the same state
    shape rather than from a lookalike. This is deliberately *not* a claim that the two requests
    are byte-identical: the rebuilt one carries no truncation record, no notes and no adduct
    hypotheses, none of which the mapping depends on.
    """

    groups: list[list[judging.CandidateVerdict]] = []
    for group, response in answered:
        request = shaping.build_request(
            peaks=loaded.peaks,
            candidates=group,
            spectrum_facts=loaded.facts(evidence),
            precision_ppm=precision_ppm,
            adduct_hypotheses=[],
            max_peaks=max_peaks,
            anchor=anchor,
        )
        collected = judging.collect(
            response,
            group,
            {
                question_id: candidate_id
                for question_id, candidate_id in request.question_candidates.items()
            },
        )
        groups.append(collected.verdicts)
    return groups


def sibling_artifacts(result_path: pathlib.Path, run_id: str) -> dict[str, str]:
    """The artifacts that sit beside an archive, for a report re-rendered from it.

    §7 exists so that a reader can follow a path and land on something. It used to hold one fixed
    row — the result file — which told a reader that a run that archived six files had archived
    one; the state and questions files it did not mention are the only basis for reproducing the
    judgement.

    Only files that exist are listed, and the slice files are matched by an exact
    ``<run>-p<digits>`` pattern so a neighbouring run cannot be mistaken for this one. Pointed at
    a result file that sits outside the usual layout, every path simply fails its existence check
    and the list degrades to the one file that was named.

    The artifact root sits one level above ``results/`` because ``outputDir`` already names this
    plugin's own directory (``<workspace>/output/dsh-verdict``) — see the note above :func:`_paths`.
    """

    root = result_path.parents[1]
    canonical = _paths(root, run_id)
    found = {"result": str(result_path)}
    for name in ("raw", "report", "snapshot"):
        if canonical[name].is_file():
            found[name] = str(canonical[name])
    for directory, key, extension in (
        (canonical["state"].parent, "state", ".state"),
        (canonical["questions"].parent, "questions", ".questions"),
    ):
        # Matched on the whole name: a slice file has two extensions
        # (`<run>-p1.state.json`), and `Path.stem` keeps the first one.
        pattern = re.compile(rf"^{re.escape(run_id)}-p(\d+){re.escape(extension)}\.json$")
        for item in sorted(directory.glob(f"{run_id}-p*{extension}.json")):
            match = pattern.match(item.name)
            if match and item.is_file():
                found[f"{key}_p{match.group(1)}"] = str(item)
    return found


def run_id_from_archive(path: pathlib.Path) -> str:
    """Recover the run id from an archive's file name: ``<run>.result.json`` -> ``<run>``.

    ``Path.stem`` is not enough — it removes only ``.json`` and leaves ``<run>.result``, which is
    not the id any sibling file is named after. The report's title was wrong for the same reason,
    so both are fixed by the one function.
    """

    suffix = ".result.json"
    return path.name[: -len(suffix)] if path.name.endswith(suffix) else path.stem


def op_read_archive(args: dict[str, Any]) -> dict[str, Any]:
    """Re-render a report from an existing archive. Never contacts the API."""

    path_value = args.get("resultPath")
    if not isinstance(path_value, str) or not path_value.strip():
        raise GateError(BAD_CONFIG, "`resultPath` is required: a .result.json written earlier")
    path = pathlib.Path(path_value.strip())
    if not path.exists():
        raise GateError(BAD_CONFIG, f"'{path}' does not exist")

    archive = judging.read_archive(path)
    run_id = str(args.get("runId") or run_id_from_archive(path))
    markdown = report.render_report(
        archive,
        run_id=run_id,
        paths=sibling_artifacts(path, run_id),
    )
    written: dict[str, str] = {}
    root = _output_root(args)
    if root is not None:
        target = root / REPORTS_DIR / f"{run_id}.report.md"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(markdown, encoding="utf-8")
        written["report"] = str(target)
    return {
        "ok": True,
        "runId": run_id,
        "report": markdown,
        "paths": written,
        "note": "Rendered from the archive; the API was not contacted and nothing was re-decided.",
    }


#: Operation name to handler. The worker's only entry point.
OPERATIONS: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "ping": op_ping,
    "check": op_check,
    "shape": op_shape,
    "runGate": op_run_gate,
    "readArchive": op_read_archive,
    "formula": op_formula,
    "enumerate": op_enumerate,
}
