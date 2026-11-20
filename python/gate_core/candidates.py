"""Building the closed candidate set — the plugin's first line of defence.

A judgement is only worth anything if the thing being judged exists. This module is
therefore the **only** place a candidate can enter the system, and it admits exactly
two sources:

``nist_hit``
    A row of a candidate table (``hits.csv``) written by a library search. Reproducible:
    the search's result file, the query that produced it and the parameter snapshot all
    exist on disk.

``enumerated``
    An elemental composition derived from the observed precursor m/z by
    :mod:`gate_core.chemistry`. Reproducible: the bounds and tolerance are code.

There is deliberately no third source. In particular **no language model produces a
candidate here**: a candidate invented by one model and then "confirmed" with high
confidence by another is a three-stage pipeline in which every stage looks correct and
the conclusion is wrong, which is the hardest kind of error to find later.

Every candidate carries ``source`` into the state and the report, so a reader can
always tell where a suggestion came from.
"""

from __future__ import annotations

import csv
import pathlib
from dataclasses import dataclass, field
from typing import Iterable, Mapping, Sequence

from . import chemistry
from .errors import (
    GateError,
    BAD_CONFIG,
    BAD_RESPONSE,
    BUDGET_EXCEEDED,
    NO_CANDIDATES,
    PRECISION_REQUIRED,
    UNSUPPORTED_INPUT,
)
from .rounding import rounded

#: Candidate source labels. These strings reach the model, the archive and the report,
#: so they are part of the contract.
SOURCE_NIST_HIT = "nist_hit"
SOURCE_ENUMERATED = "enumerated"

#: The example element ranges carried by the budget refusal. It is **example, not default**:
#: the point is that "reduce the element bounds" was advice with no executable mechanism, and
#: a concrete map is what makes it executable. It deliberately zeroes the halogens, Si and Na,
#: and the message says so — copying it without reading that would drop real compositions.
BUDGET_EXAMPLE_BOUNDS = (
    '{"C": [1, 40], "H": [0, 80], "N": [0, 8], "O": [0, 12], "P": [0, 2], "S": [0, 2], '
    '"F": [0, 0], "Cl": [0, 0], "Br": [0, 0], "I": [0, 0], "Si": [0, 0], "Na": [0, 0]}'
)

#: The adduct a supplied precursor m/z is taken to be. Positive-mode protonation is the common
#: case; a deployment acquiring in another mode states its own through the `adduct` argument.
DEFAULT_ADDUCT = "[M+H]+"

#: Column names of a hit table, in the order a library search exports them.
NIST_HIT_COLUMNS = (
    "rank",
    "match",
    "reverse_match",
    "probability",
    "name",
    "cas",
    "formula",
    "mw",
    "library",
    "library_id",
    "retention_index",
)


@dataclass
class Candidate:
    """One member of the closed candidate set, with every number already computed.

    ``mass_error_ppm`` and ``rdbe`` are computed here rather than by the model: a
    model asked to subtract two masses produces a fluent wrong number, and that
    number then supports a wrong verdict. The model is asked only whether a
    computed value is acceptable in context.
    """

    candidate_id: str
    source: str
    label: str
    formula: str | None = None
    library: str | None = None
    neutral_mass: float | None = None
    mass_error_ppm: float | None = None
    rdbe: float | None = None
    isotope_observed: dict[str, float] | None = None
    isotope_theory: dict[str, float] | None = None
    mass_error_ppm_by_adduct: dict[str, float] = field(default_factory=dict)
    #: Which adduct `mass_error_ppm` was computed against. Recorded so the number is
    #: interpretable: an error is only meaningful relative to a stated ion.
    assumed_adduct: str | None = None
    library_rank: int | None = None
    library_match: float | None = None
    library_probability: float | None = None
    library_retention_index: float | None = None
    #: Position in the source the candidate came from — for a library hit, the rank the library
    #: reported. This is the **baseline** a judgement is measured against: without it a reader
    #: cannot tell whether the gate changed anything, which is the only question that decides
    #: whether running the gate was worth it.
    source_order: int | None = None
    #: Remarks that travel with the candidate **to the model** — `as_state` serialises this
    #: field, so anything written here becomes an input the judgement can rest on. Use it only
    #: for facts about the candidate's own data ("formula not usable"), never for an opinion
    #: about whether the candidate is plausible.
    notes: list[str] = field(default_factory=list)
    #: Remarks for whoever reads the report, which `as_state` deliberately does **not** carry.
    #: This is where a chemistry observation belongs: the element bounds are permissive on
    #: purpose, so a composition no neutral molecule can have does reach the set, and the reader
    #: should see that without the model being handed an argument it was not asked to weigh.
    reader_notes: list[str] = field(default_factory=list)

    def as_state(self) -> dict[str, object]:
        """The candidate as it appears in the ``state``.

        Absent facts are omitted rather than filled with placeholders: a ``null`` in
        the state invites the model to reason about the absence, and no field is
        present that the code did not actually compute.
        """

        value: dict[str, object] = {
            "candidate_id": self.candidate_id,
            "source": self.source,
            "label": self.label,
        }
        if self.formula is not None:
            value["formula"] = self.formula
        if self.library is not None:
            value["library"] = self.library
        if self.neutral_mass is not None:
            value["neutral_mass"] = rounded(self.neutral_mass, 6)
        if self.mass_error_ppm is not None:
            value["mass_error_ppm"] = rounded(self.mass_error_ppm, 2)
        if self.assumed_adduct is not None:
            value["assumed_adduct"] = self.assumed_adduct
        if self.rdbe is not None:
            value["rdbe"] = rounded(self.rdbe, 2)
        if self.isotope_theory is not None:
            value["isotope_theory"] = {
                key: rounded(number, 4) for key, number in self.isotope_theory.items()
            }
        if self.isotope_observed is not None:
            value["isotope_observed"] = {
                key: rounded(number, 4) for key, number in self.isotope_observed.items()
            }
        if self.mass_error_ppm_by_adduct:
            value["mass_error_ppm_by_adduct"] = {
                label: rounded(number, 2)
                for label, number in self.mass_error_ppm_by_adduct.items()
            }
        if self.library_rank is not None:
            value["library_rank"] = self.library_rank
        if self.library_match is not None:
            value["library_match"] = rounded(self.library_match, 1)
        if self.library_probability is not None:
            value["library_probability"] = rounded(self.library_probability, 2)
        if self.library_retention_index is not None:
            value["library_retention_index"] = rounded(self.library_retention_index, 1)
        if self.notes:
            value["notes"] = list(self.notes)
        # `reader_notes` is intentionally absent: it is written for the report's reader, and the
        # state is the one place where a remark would become an input to the judgement.
        return value


def _number(text: object) -> float | None:
    """Parse an optional numeric field, returning ``None`` for a blank or a dash."""

    if text is None:
        return None
    stripped = str(text).strip()
    if stripped in ("", "-", "—", "None"):
        return None
    try:
        return float(stripped)
    except ValueError:
        return None


def _integer(text: object) -> int | None:
    value = _number(text)
    return None if value is None else int(value)


def _assign_ids(candidates: list[Candidate]) -> list[Candidate]:
    """Give every candidate a stable, regular id: ``cand_001``, ``cand_002``, …

    The ids are generated, never chosen by a model, because each one becomes a
    question id and therefore a key in the answer map. A model-chosen id could not be
    matched back to a candidate with certainty.
    """

    for index, candidate in enumerate(candidates, start=1):
        candidate.candidate_id = f"cand_{index:03d}"
    return candidates


def load_nist_hits(
    path: pathlib.Path,
    *,
    precursor_mz: float | None = None,
    adduct: str = DEFAULT_ADDUCT,
) -> list[Candidate]:
    """Read a candidate table (``hits.csv``) written by a library search.

    A hit whose formula the library records gets its neutral mass, RDBE, theoretical
    isotope pattern and — when a precursor m/z is supplied — its mass error computed
    here. A hit with no formula is still carried, with those fields absent and a note
    saying so, because dropping it would silently shrink the candidate set.

    **The mass error is computed against one stated adduct**, not against the best of
    several. Taking the smallest absolute error across five hypothetical adducts lets a
    candidate through on whichever hypothesis flattered it — a five-way multiple comparison
    collapsed into one number, which then carries a judgement it has not earned. The adduct
    is a property of the acquisition, so the caller states it, and it is recorded on every
    candidate.

    Args:
        path: the hit table.
        precursor_mz: observed precursor m/z. Treated as the ion of ``adduct``.
        adduct: the adduct ``precursor_mz`` refers to. Defaults to ``[M+H]+``.

    Raises:
        GateError: with ``UNSUPPORTED_INPUT`` if the header is not a hit table, or
            ``NO_CANDIDATES`` if every row is unusable.
    """

    if not path.exists():
        raise GateError(UNSUPPORTED_INPUT, f"hit table '{path}' does not exist")
    chemistry.adduct_mass(adduct)  # refuses an unknown label before any file work

    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        header = reader.fieldnames or []
        missing = [column for column in ("name", "formula") if column not in header]
        if missing:
            raise GateError(
                UNSUPPORTED_INPUT,
                f"'{path}' is not a NIST hit table: it has no {', '.join(missing)} column. "
                f"Expected columns: {', '.join(NIST_HIT_COLUMNS)}.",
            )
        rows = list(reader)

    candidates: list[Candidate] = []
    for row in rows:
        name = (row.get("name") or "").strip()
        formula_text = (row.get("formula") or "").strip()
        if not name and not formula_text:
            continue

        candidate = Candidate(
            candidate_id="",
            source=SOURCE_NIST_HIT,
            label=name or formula_text,
            formula=formula_text or None,
            library=(row.get("library") or "").strip() or None,
            library_rank=_integer(row.get("rank")),
            library_match=_number(row.get("match")),
            library_probability=_number(row.get("probability")),
            library_retention_index=_number(row.get("retention_index")),
        )

        if formula_text:
            parse_notes: list[chemistry.ParseNote] = []
            try:
                species = chemistry.Formula.parse(formula_text, notes=parse_notes)
            except ValueError as error:
                candidate.notes.append(f"formula not usable: {error}")
            else:
                candidate.formula = str(species)
                candidate.neutral_mass = chemistry.monoisotopic_mass(species)
                candidate.rdbe = chemistry.rdbe(species)
                # A withheld RDBE and a parse observation both reach the state: a reader
                # (and the model) must be able to tell "this rule does not apply" from
                # "the number went missing", and an ambiguous parse from a clean one.
                if candidate.rdbe is None:
                    candidate.notes.append(
                        "RDBE not computed: " + str(chemistry.rdbe_unavailable_reason(species))
                    )
                for note in parse_notes:
                    candidate.notes.append(note.message)
                pattern = chemistry.isotope_pattern(species)
                # Relative to the monoisotopic peak, the scale `isotope_observed` is in.
                candidate.isotope_theory = pattern.as_observed_ratios()
                if precursor_mz is not None:
                    target = chemistry.neutral_mass_from_precursor(precursor_mz, adduct)
                    candidate.assumed_adduct = adduct
                    candidate.mass_error_ppm = chemistry.mass_error_ppm(
                        candidate.neutral_mass, target
                    )
                    candidate.mass_error_ppm_by_adduct = {adduct: candidate.mass_error_ppm}
        else:
            candidate.notes.append(
                "the library records no formula for this hit, so no exact mass, RDBE or "
                "theoretical isotope pattern could be computed"
            )

        candidates.append(candidate)

    if not candidates:
        raise GateError(
            NO_CANDIDATES,
            f"'{path}' contains no usable hit row; the report cannot judge an empty candidate set",
        )

    # The baseline: the order the library itself proposed, best first. `rank` is used when the
    # table carries it, otherwise the file order is taken as the ranking - which is what a
    # library search exports. Assigning it here rather than in the caller keeps it a property of
    # the source, so nothing downstream can accidentally recompute it from a different key.
    for position, candidate in enumerate(
        sorted(
            candidates,
            key=lambda c: (
                c.library_rank if c.library_rank is not None else 10_000,
                -(c.library_match if c.library_match is not None else -1.0),
                -(c.library_probability if c.library_probability is not None else -1.0),
            ),
        ),
        start=1,
    ):
        candidate.source_order = position
    return _assign_ids(candidates)


def plausibility_notes(rdbe: float | None) -> list[str]:
    """Chemistry remarks about an enumerated composition, for the report's reader.

    These are **notes, not filters**. The element bounds are deliberately permissive because a
    bound that is too tight removes the true formula silently, so compositions
    that no neutral molecule can have do reach the candidate set. Dropping them would repeat that
    mistake with different bounds; annotating them lets a reader see what the enumeration did not
    decide for them.

    They are returned for :attr:`Candidate.reader_notes`, which ``as_state`` does not serialise:
    the remark cannot become an input the model reasons about, only something a reader of the
    report sees. `notes`, by contrast, does reach the state and is for facts about the
    candidate's own data.
    """

    if rdbe is None:
        return []
    if rdbe < 0:
        return ["RDBE is negative: no neutral closed-shell structure has this composition"]
    if abs(rdbe - round(rdbe)) > 1e-9:
        return [
            "RDBE is not a whole number: this composition fits a radical ion rather than a "
            "closed-shell neutral"
        ]
    return []


def enumerate_candidates(
    precursor_mz: float,
    precision_ppm: float | None,
    *,
    adducts: Sequence[str] | None = None,
    require_integer_rdbe: bool = False,
    keep_undefined_rdbe: bool = False,
    include_isotope_theory: bool = True,
    bounds: Mapping[str, Sequence[float]] | None = None,
    stats: dict[str, object] | None = None,
) -> list[Candidate]:
    """Derive elemental compositions from an observed precursor m/z.

    This is the ``enumerated`` source. It **refuses to run without a stated mass
    accuracy**: from a unit-resolution mass the tolerance window admits hundreds of
    compositions, so an enumeration would produce a candidate set that looks thorough
    and means nothing.

    Args:
        precursor_mz: observed precursor m/z.
        precision_ppm: the acquisition's mass accuracy. ``None`` is refused.
        adducts: adduct hypotheses; defaults to every adduct known.
        require_integer_rdbe: keep only closed-shell-consistent compositions.
        keep_undefined_rdbe: keep compositions whose RDBE was withheld because the formula
            is not defined for one of their elements. The default drops them and records
            how many; keeping them is the tool-facing behaviour, where the set is the
            answer rather than a plausibility filter.
        include_isotope_theory: compute the theoretical isotope pattern per candidate.
        bounds: per-element ``(min, max)`` counts, **overlaid** on
            :data:`chemistry.DEFAULT_BOUNDS` — an element left out keeps its default and
            ``(0, 0)`` excludes it. Not a whole replacement table: a forgotten element
            must get wider, not vanish, because a vanished element silently drops the
            true formula.
        stats: optional diagnostics filled in with the parameters of this enumeration
            (tolerance, bounds, adducts, RDBE window) and its counters (how many
            compositions were inside the window, how many each filter removed). This is
            what makes ``"19 candidates"`` interpretable — without it a filtered set
            reads as the whole window.

    Raises:
        GateError: ``PRECISION_REQUIRED`` when no accuracy is stated;
            ``BUDGET_EXCEEDED`` when the walk hit its visit budget (**nothing** was
            established — this is not "no composition exists"); ``NO_CANDIDATES`` when
            the window genuinely contains none; ``BAD_CONFIG`` for unusable bounds.
    """

    if precision_ppm is None:
        raise GateError(
            PRECISION_REQUIRED,
            "enumerating elemental compositions needs the acquisition's mass accuracy in "
            "ppm, and none is configured. A unit-resolution mass cannot constrain a "
            "composition, so this source refuses to run rather than offer a candidate set "
            "whose size means nothing. Set `precisionPpm` in the plugin configuration for "
            "accurate-mass data, or use a NIST hit table as the candidate source.",
        )

    labels = (
        list(adducts)
        if adducts is not None
        else list(chemistry.DEFAULT_ENUMERATION_ADDUCTS)
    )

    try:
        effective_bounds = chemistry.bounds_over_defaults(bounds)
    except ValueError as error:
        raise GateError(BAD_CONFIG, str(error)) from error

    try:
        enumerated = chemistry.enumerate_from_precursor(
            precursor_mz,
            precision_ppm,
            adducts=labels,
            bounds=effective_bounds,
            require_integer_rdbe=require_integer_rdbe,
            keep_undefined_rdbe=keep_undefined_rdbe,
            stats=stats,
        )
    except chemistry.EnumerationBudgetExceeded as error:
        # The walk stopped; **nothing** was established. Saying "no candidate" here would
        # turn "we could not finish" into "there is nothing there" — a wrong answer instead
        # of a missing one. So this is its own code, and the message names the one knob that
        # actually changes the cost: the element bounds, not the tolerance.
        raise GateError(
            BUDGET_EXCEEDED,
            f"enumerating within {error.tolerance_ppm} ppm of {error.neutral_mass} stopped after "
            f"visiting more than {error.max_combinations:,} partial compositions, before the "
            "search could finish. Nothing was established either way: this is not \"no "
            "composition exists\". The cost is driven by the element bounds, not by the "
            "tolerance - widening the tolerance does not help. Pass `bounds` to search a "
            f"narrower element space, e.g. {BUDGET_EXAMPLE_BOUNDS} - that map excludes F, Cl, "
            "Br, I, Si and Na, so keep every element the spectrum indicates. Current bounds: "
            f"{chemistry.bounds_text(effective_bounds)}. Alternatively supply a hit table as "
            "the candidate source.",
        ) from error
    except ValueError as error:
        raise GateError(PRECISION_REQUIRED, str(error)) from error

    candidates: list[Candidate] = []
    for item in enumerated:
        candidate = Candidate(
            candidate_id="",
            source=SOURCE_ENUMERATED,
            label=item.formula,
            formula=item.formula,
            neutral_mass=item.neutral_mass,
            rdbe=item.rdbe,
            mass_error_ppm_by_adduct=dict(item.mass_error_ppm_by_adduct),
            mass_error_ppm=(
                min(item.mass_error_ppm_by_adduct.values(), key=abs)
                if item.mass_error_ppm_by_adduct
                else None
            ),
            # Reader-facing only: `as_state` does not serialise `reader_notes`, so a chemistry
            # remark cannot become an argument the judgement rests on.
            reader_notes=plausibility_notes(item.rdbe),
        )
        if item.rdbe is None:
            # Reader-facing, like the plausibility notes: the state carries no RDBE key at
            # all, and this is the sentence that says the value was withheld by rule rather
            # than lost.
            candidate.reader_notes.append(
                "RDBE not computed: " + str(chemistry.rdbe_unavailable_reason(item.formula))
            )
        if include_isotope_theory:
            # Relative to the monoisotopic peak, the scale `isotope_observed` is in.
            candidate.isotope_theory = item.isotope.as_observed_ratios()
        candidates.append(candidate)

    if not candidates:
        raise GateError(
            NO_CANDIDATES,
            f"no elemental composition lies within {precision_ppm} ppm of the precursor "
            f"m/z {precursor_mz} under any adduct hypothesis. Widen `precisionPpm`, widen "
            "the element bounds, or supply a hit table as the candidate source.",
        )
    if stats is not None:
        # The parameters of the enumeration, next to the counters chemistry filled in. All
        # four reach the state, the snapshot and the report, which is what turns "19
        # candidates" into "19 of the 108 compositions inside the window".
        stats["tolerance_ppm"] = float(precision_ppm)
        stats["element_bounds"] = chemistry.bounds_text(effective_bounds)
        stats["require_integer_rdbe"] = bool(require_integer_rdbe)
        stats["keep_undefined_rdbe"] = bool(keep_undefined_rdbe)
        stats["candidates_from_source"] = len(candidates)
    return _assign_ids(candidates)


def derivation_record(
    stats: Mapping[str, object] | None,
    *,
    precursor: float | None,
    candidates: Sequence["Candidate"],
) -> dict[str, object] | None:
    """What the enumeration searched, and what it left out, in the shape the state takes.

    This is deliberately a **statement of the candidate set's provenance**, not an argument about
    any candidate: every number was computed by code before the model saw anything, and the note
    says only what the set is. It exists because the request asks ``candidate_set_covers``
    ("could the responsible compound be absent?") and the state previously carried nothing that
    could answer it — the only trace of the filter was a count of what survived.

    Lives here rather than in the bridge so the tests can build a state through the same function
    the worker uses: a fixture that hand-writes this block would drift from the producer, and a
    rule tested against a drifting fixture is tested against nothing.

    Returns ``None`` when the enumeration did not run (a hit-table run), in which case the state
    carries no derivation block at all.
    """

    if not stats:
        return None
    # The source's own count, not the surviving-set count: the enumeration produced these, and
    # `maxCandidatesTotal` may cut the set afterwards (that cut is declared separately, so the
    # two numbers add up). Falling back to counting the list keeps this usable for a caller that
    # passes stats without the field.
    counted = stats.get("candidates_from_source")
    listed = counted if isinstance(counted, int) else sum(
        1 for candidate in candidates if candidate.source == SOURCE_ENUMERATED
    )
    derivation: dict[str, object] = {
        "source": SOURCE_ENUMERATED,
        "precursor_mz": round(float(precursor), 4) if precursor is not None else None,
        "adducts": stats.get("adduct_hypotheses"),
        "tolerance_ppm": stats.get("tolerance_ppm"),
        "element_bounds": stats.get("element_bounds"),
        "rdbe_window": stats.get("rdbe_window"),
        "require_integer_rdbe": stats.get("require_integer_rdbe"),
        "keep_undefined_rdbe": stats.get("keep_undefined_rdbe"),
        # The cost of the walk, beside the ranges that drove it: a visit count with no
        # ranges is not comparable across versions, and "it finished" is only meaningful
        # next to how much of the budget it used.
        "combinations_visited": stats.get("combinations_visited"),
        "candidates_from_source": listed,
        "note": (
            "the candidate_set lists every composition inside the tolerance that passed the "
            "filters above; a composition outside the element bounds or the RDBE window is not "
            "in it. `candidates_from_source` counts what the enumeration produced before "
            "`maxCandidatesTotal` and before any per-request slicing"
        ),
    }
    inside = stats.get("compositions_in_window")
    dropped_rdbe = stats.get("dropped_by_rdbe_window")
    dropped_integer = stats.get("dropped_by_integer_rdbe")
    if isinstance(inside, int):
        derivation["compositions_within_window"] = inside
        excluded: dict[str, int] = {}
        if isinstance(dropped_rdbe, int) and dropped_rdbe:
            excluded["rdbe_outside_window"] = dropped_rdbe
        if isinstance(dropped_integer, int) and dropped_integer:
            excluded["rdbe_not_a_whole_number"] = dropped_integer
        dropped_undefined = stats.get("dropped_by_undefined_rdbe")
        if isinstance(dropped_undefined, int) and dropped_undefined:
            excluded["rdbe_not_defined"] = dropped_undefined
        derivation["excluded"] = excluded
    not_computed = stats.get("rdbe_not_computed")
    if isinstance(not_computed, int) and not_computed:
        derivation["rdbe_not_computed"] = not_computed
        derivation["rdbe_note"] = (
            "these candidates are inside the mass window but their composition contains an "
            "element the ring-and-double-bond formula is not defined for, so no RDBE was "
            "computed and the RDBE window did not remove them"
        )
    if isinstance(stats.get("counts_withheld"), str):
        derivation["counts_withheld"] = stats["counts_withheld"]
    return derivation


def merge_candidates(*groups: Iterable[Candidate], limit: int | None = None) -> tuple[list[Candidate], int]:
    """Merge candidate groups, keeping one entry per distinct formula.

    A composition reachable from both sources appears once, keeping the ``nist_hit``
    entry (it carries a library name and rank that the enumerated one cannot) and
    noting that it was also enumerated. The sources are recorded on the candidate, so
    a reader can see where it came from.

    Args:
        groups: candidate groups, highest-priority source first.
        limit: maximum candidates to keep. Anything beyond it is dropped and counted.

    Returns:
        ``(candidates, dropped)`` where ``dropped`` is how many were left out because
        of ``limit``. The count is reported rather than swallowed: a silently truncated
        candidate set is a judgement about a set the reader believes was complete.
    """

    merged: list[Candidate] = []
    seen: dict[tuple[str, str], Candidate] = {}
    for group in groups:
        for candidate in group:
            # De-duplication is by **(label, formula)** and never by formula alone.
            #
            # Two library hits that share a formula are structural isomers - C6H6 is both benzene
            # and 1,5-hexadiyne - separate compounds with separate spectra. Collapsing them on the
            # formula dropped a candidate silently, and because mass and isotope evidence cannot
            # tell isomers apart, the dropped one was unrecoverable from anything else downstream.
            #
            # The label is part of the key because that is what makes two rows *the same
            # candidate* rather than two candidates that happen to share a composition. A library
            # hit and an enumerated composition of the same formula therefore both survive: their
            # labels differ, and nothing here is entitled to declare them the same compound.
            key = (
                candidate.label.strip().lower(),
                (candidate.formula or "").strip().lower(),
            )
            existing = seen.get(key)
            if existing is None:
                seen[key] = candidate
                merged.append(candidate)
                continue
            if existing.source != candidate.source:
                existing.notes.append(
                    f"also produced by the {candidate.source} source"
                )

    dropped = 0
    if limit is not None and len(merged) > limit:
        # Order by the best available mass error, then by library rank, so the kept
        # subset is the most defensible one rather than an arbitrary prefix.
        merged.sort(key=_merge_order)
        dropped = len(merged) - limit
        merged = merged[:limit]

    return _assign_ids(merged), dropped


def _merge_order(candidate: Candidate) -> tuple[float, float, int]:
    """Sort key for truncation: closest mass error first, then best library rank."""

    error = abs(candidate.mass_error_ppm) if candidate.mass_error_ppm is not None else float("inf")
    rank = candidate.library_rank if candidate.library_rank is not None else 10_000
    return (error, float(rank), len(candidate.notes))


def summarize_sources(candidates: Sequence[Candidate]) -> dict[str, int]:
    """How many candidates came from each source, for the report and the snapshot."""

    counts: dict[str, int] = {}
    for candidate in candidates:
        counts[candidate.source] = counts.get(candidate.source, 0) + 1
    return counts


def observed_isotope_from_peaks(
    peaks: Sequence[tuple[float, float]],
    monoisotopic_mz: float | None,
    *,
    tolerance_da: float = 0.6,
) -> dict[str, float] | None:
    """Read M+1 and M+2 intensities off a peak list, relative to the M+0 peak.

    The observed counterpart of :meth:`chemistry.IsotopePattern.as_observed_ratios`,
    which divides the theoretical intensities by the same M+0 share. That is what makes
    the two numbers comparable: ``IsotopePattern.as_dict`` returns **absolute**
    probabilities, whose denominator is the whole envelope, and comparing those against
    a ratio inflates every apparent mismatch by ``1 / P(M+0)``.

    This is a **crude** reading and is labelled as such wherever it is used: it sums
    whatever peaks fall in a window one and two nominal daltons above
    ``monoisotopic_mz``, which at unit resolution mixes isotope peaks with fragments.
    It returns ``None`` when there is no monoisotopic peak to be relative to, rather
    than inventing one.

    Args:
        peaks: ``(mz, intensity)`` pairs.
        monoisotopic_mz: the m/z taken to be M+0, normally identified by the caller.
        tolerance_da: half-width of the window around each nominal mass.
    """

    if monoisotopic_mz is None or not peaks:
        return None
    base = None
    for mz, intensity in peaks:
        if abs(mz - monoisotopic_mz) <= tolerance_da and intensity > 0:
            base = intensity if base is None else max(base, intensity)
    if not base:
        return None

    def window(offset: int) -> float:
        target = monoisotopic_mz + offset
        total = 0.0
        for mz, intensity in peaks:
            if abs(mz - target) <= tolerance_da:
                total += intensity
        return total / base if base else 0.0

    return {"m_plus_1": window(1), "m_plus_2": window(2)}


def highest_mass_plausible_molecular_ion(
    peaks: Sequence[tuple[float, float]],
    *,
    relative_floor: float = 0.01,
) -> float | None:
    """Guess the molecular ion as the heaviest peak above a fraction of the base peak.

    Present for EI data, where the library hit is a neutral molecule and the only
    observable to compare its exact mass against is the molecular ion in the spectrum.

    This is a heuristic and is reported as one: it can pick a fragment, an impurity or
    an adduct. It returns ``None`` rather than a guess when nothing clears the floor.
    """

    if not peaks:
        return None
    base = max(intensity for _mz, intensity in peaks)
    if base <= 0:
        return None
    floor = base * relative_floor
    candidates = [mz for mz, intensity in peaks if intensity >= floor]
    return max(candidates) if candidates else None
