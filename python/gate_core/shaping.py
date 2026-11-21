"""Turning a spectrum and a candidate set into a ``state`` and a map of questions.

Two decisions in here are load-bearing.

**Every number is a stated fact, never a request to compute.** The instructions say
"the error in ppm is given; do not recalculate it", because a model asked to subtract
two masses produces a fluent wrong number, and that number then supports a wrong
verdict. The code computes; the question only asks whether the computed value is
acceptable in context.

**Every Choice offers an escape hatch.** ``insufficient_data`` appears in each one.
Without it a model whose data does not support a judgement is forced to pick a real
option, which converts "I cannot tell" into a false conclusion.

Question ids are generated from candidate ids (``verdict__cand_001``), never chosen by
a model, so every answer can be matched back to the candidate it is about.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Sequence

from . import candidates as candidates_module
from .candidates import Candidate
from .chemistry import CHEMISTRY_RULES, toolkit_version
from .errors import GateError, BAD_CONFIG
from .rounding import rounded

#: Rough characters per token used by the budget guard. Deliberately pessimistic for
#: English prose and for instrument data, where one token covers about four
#: characters. The guard exists to refuse a request the API would reject anyway, so
#: under-estimating the token count is the only safe direction to be wrong in.
CHARS_PER_TOKEN = 4

#: Jev accepts 64k per request, of which ``state`` plus the longest single question may
#: occupy 32k (see the TypeSafe model reference). The guard stays under that, because
#: the documented limits are the *upper* bound and the deployment may change them.
STATE_BUDGET_TOKENS = 30_000

#: Question ids that are asked once per request rather than once per candidate.
DATA_QUALITY_ID = "data_quality"
CANDIDATE_SET_COVERS_ID = "candidate_set_covers"

#: Question id prefixes, suffixed with the candidate id.
MASS_ERROR_PREFIX = "mass_error_acceptable__"
ISOTOPE_PREFIX = "isotope_consistent__"
REJECT_PREFIX = "should_reject__"
#: Kept so an archive written before the change can still be read.
VERDICT_PREFIX = "verdict__"

#: The verdict a candidate can reach. Computed by code from the answers, not asked for.
VERDICT_CARRY_FORWARD = "carry_forward"
VERDICT_CARRY_WITH_FLAG = "carry_with_flag"
VERDICT_REJECT = "reject"
VERDICT_INSUFFICIENT = "insufficient_data"

#: Probability at or above which the rejection question counts as "reject".
REJECT_THRESHOLD = 0.5

VERDICT_CRITERIA = {
    VERDICT_CARRY_FORWARD: "Consistent with the mass and isotope evidence shown",
    VERDICT_CARRY_WITH_FLAG: "Consistent, but with an ambiguity that manual review should resolve",
    VERDICT_REJECT: "Inconsistent with the mass or the isotope evidence shown",
    VERDICT_INSUFFICIENT: "Cannot be assessed from the evidence shown",
}


#: Criteria for the per-candidate rejection question, which is a Noul rather than a Choice.
#:
#: This is a measured design decision, not a preference. The verdict used to be a four-way
#: Choice - carry forward / carry with a flag / reject / insufficient data - and the first real
#: runs came back with a *flat* distribution: 0.39 / 0.30 / 0.30 / 0.01, confidence 0.17, and
#: the argmax flipped between two identical calls. Four options crowded one semantic axis, so the
#: model had no basis on which to separate them and spread its probability instead.
#:
#: A controlled comparison, same state, four repetitions each:
#:
#:     four-way Choice                       top probability 0.41-0.44   argmax unstable
#:     three-way, no funnel option           top probability 0.56-0.59   stable
#:     binary Noul "is it consistent"        top probability 0.67-0.70   stable
#:     binary Noul "should it be rejected"   top probability 0.93        decisive
#:
#: So the question is now one yes/no with a single meaning, and the mapping from that answer to a
#: verdict happens in code. What is given up is the in-band "insufficient data" option; what
#: replaces it is better, because insufficiency is reported by the dedicated questions
#: (DATA_QUALITY_ID and CANDIDATE_SET_COVERS_ID) and by a confidence floor, rather than by one
#: buried option competing for probability mass.
REJECT_CRITERIA = {
    "true": "The evidence contradicts this candidate",
    "false": "The evidence does not contradict this candidate",
}

DATA_QUALITY_CRITERIA = {
    "informative": "Enough peaks and signal for a candidate to be judged against this spectrum",
    "marginal": "Usable, but the spectrum has limited power to separate candidates",
    "uninformative": "Too few peaks, too noisy, or blank-like to support any judgement",
    VERDICT_INSUFFICIENT: "Cannot be assessed from what is shown",
}

#: Verdicts that mean the candidate is carried forward for manual review.
CARRIED_FORWARD = (VERDICT_CARRY_FORWARD, VERDICT_CARRY_WITH_FLAG)


@dataclass
class ShapedRequest:
    """A request ready to send: the state, the questions, and the budget it used."""

    state: dict[str, object]
    questions: dict[str, dict[str, object]]
    #: Question id to the candidate it is about. The two global ids are absent.
    question_candidates: dict[str, str] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    def budget(self) -> dict[str, int]:
        """Estimated tokens for the state and for the longest single question."""

        state_tokens = estimate_tokens(_serialized(self.state))
        longest = 0
        for question in self.questions.values():
            longest = max(longest, estimate_tokens(_serialized(question)))
        return {"state_tokens": state_tokens, "longest_question_tokens": longest}


def _serialized(value: object) -> str:
    """A stable textual form used only for estimating size."""

    import json

    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def estimate_tokens(text: str) -> int:
    """Estimate the token count of a string from its length."""

    return (len(text) + CHARS_PER_TOKEN - 1) // CHARS_PER_TOKEN


#: The state key that declares what each measurable piece of evidence rests on.
#:
#: It records three levels, and the third is the one that is easy to miss: which kinds of
#: evidence this spectrum supports (**available**), what raw item each one was measured from
#: (**declared**), and whether that item is among the peaks quoted in the state (**shown**).
#:
#: Without the third level a state can cite a reading whose anchor the strongest-N reduction
#: dropped. The reading is still correct - it was measured from the whole peak list - but a
#: reader cannot re-derive it from what they were given, and cannot tell that from a number
#: that was invented. §8 of the design notes is where the two rules meet.
EVIDENCE_DEPENDENCIES_KEY = "evidence_dependencies"

#: Whether a mass error was computed against the m/z the state records. Facts round to four
#: places, so the comparison rounds too.
_MZ_COMPARISON_DECIMALS = 4


@dataclass
class EvidenceAnchor:
    """What the evidence was actually measured from, as the caller measured it.

    Passed in rather than re-derived: the peak at the precursor m/z, and the m/z the mass error
    was computed against, are decided once in the bridge - where the call's ``precursorMz`` may
    override what the file records. Recomputing either here would be a second copy of that
    decision, and the two copies would eventually disagree.
    """

    #: The m/z the mass error and the isotope window were anchored on.
    precursor_mz: float | None = None
    #: The peak itself, ``(mz, intensity)``, as an element of the peak list.
    isotope_peak: tuple[float, float] | None = None


def evidence_dependencies(
    *,
    evidence: dict[str, dict[str, object]],
    ordered: Sequence[tuple[float, float]],
    base: float,
    spectrum_facts: dict[str, object],
    anchor: EvidenceAnchor | None,
) -> dict[str, dict[str, object]]:
    """Declare what each measurable piece of evidence rests on, and whether it is shown.

    One entry per axis in ``evidence``, mirroring its status. An ``available`` axis must name
    the raw item it was computed from (``raw_ref``) and say whether that item is among the
    peaks quoted in the state (``in_reduced_view``); when it is not, a ``caveat`` says so **in
    the state**, not only in the prose of a warning.

    An available axis whose raw item cannot be named keeps an entry with ``raw_ref: None``
    rather than being omitted: a missing entry and an axis that was never measurable would
    otherwise look the same to a reader and to the boundary checker.
    """

    dependencies: dict[str, dict[str, object]] = {}
    recorded_precursor = spectrum_facts.get("precursor_mz")

    for kind, entry in evidence.items():
        status = entry.get("status")
        if status != "available":
            dependencies[kind] = {"status": status}
            continue

        if kind == "mass":
            used = anchor.precursor_mz if anchor is not None else None
            # The mass error rests on two scalars, not on a peak: the m/z it was computed against
            # (named in ``raw_ref``) and the stated accuracy (in ``state.instrument``). Neither is
            # subject to the peak reduction, so the item is in the view whenever it is named.
            #
            # The one thing worth saying is a *contradiction*: the state records a precursor m/z
            # and the mass error was computed against a different one, which happens when the
            # call's `precursorMz` overrides what the file records. A state that records no
            # precursor at all is not a contradiction - that is the ordinary peak-CSV case - and
            # warning there would put a caveat on most runs, which is how a warning stops being
            # read.
            declared: dict[str, object] = {
                "raw_ref": f"precursor m/z {used:.4f}" if used is not None else "precursor m/z",
                "in_reduced_view": True,
            }
            contradicts = (
                used is not None
                and isinstance(recorded_precursor, float)
                and round(used, _MZ_COMPARISON_DECIMALS) != recorded_precursor
            )
            if contradicts:
                declared["in_reduced_view"] = False
                declared["caveat"] = (
                    f"the mass error was computed against m/z {used:.4f}, which is not the "
                    f"precursor_mz recorded in this state ({recorded_precursor}); the number is "
                    "right for the m/z named here, not for the recorded one"
                )
            dependencies[kind] = declared
            continue

        if kind == "isotope" and anchor is not None and anchor.isotope_peak is not None:
            anchor_mz, anchor_intensity = anchor.isotope_peak
            shown = any(peak == anchor.isotope_peak for peak in ordered)
            declared = {
                "raw_ref": f"peak at m/z {anchor_mz:.4f}",
                "anchor_intensity_percent": (
                    round(anchor_intensity / base * 100, 3) if base > 0 else None
                ),
                # Percent alone cannot say whether the anchor was near the detector's ceiling;
                # the raw counts are what a reader compares against the instrument's own range.
                "anchor_intensity_counts": round(anchor_intensity, 1),
                "in_reduced_view": shown,
            }
            if not shown:
                declared["caveat"] = (
                    f"the peak this reading is anchored on (m/z {anchor_mz:.4f}) is not among "
                    f"the {len(ordered)} peak(s) shown above: the reading was measured from the "
                    "whole peak list, so it cannot be re-derived from this state alone"
                )
            dependencies[kind] = declared
            continue

        dependencies[kind] = {
            "raw_ref": None,
            "in_reduced_view": False,
            "caveat": (
                "this axis is reported as available, but the item it was measured from was not "
                "given to the state builder, so it cannot be named here"
            ),
        }

    return dependencies


def build_state(
    *,
    peaks: Sequence[tuple[float, float]],
    max_peaks: int,
    spectrum_facts: dict[str, object],
    precision_ppm: float | None,
    adduct_hypotheses: Sequence[str],
    candidate_list: Sequence[Candidate],
    truncation: dict[str, object] | None = None,
    derivation: dict[str, object] | None = None,
    notes: Sequence[str] = (),
    anchor: EvidenceAnchor | None = None,
) -> dict[str, object]:
    """Assemble the ``state`` object.

    Peaks are quoted strongest-first and normalised to the base peak, so the numbers in
    the state are intensities in percent rather than raw counts. Only ``max_peaks`` of
    them are sent; the total is always stated, so a reader can see how much was left
    out. The full peak list never goes into a state — a 6000-peak spectrum is orders of
    magnitude past the request budget, and the whole table is written to disk instead.

    What the reduction leaves out is declared alongside it: ``evidence_dependencies`` names,
    for every measurable piece of evidence, the raw item it was measured from and whether that
    item survived the reduction. A cited reading whose anchor was dropped is therefore visible
    as such instead of looking like a number nothing supports.

    ``derivation`` states where the candidate set came from — the parameters the enumeration
    searched and how many compositions each filter removed. It is part of the state rather
    than only the snapshot because the request asks the model whether the responsible compound
    could be **absent** from the list; without this block the only available evidence is the
    size of the list, and a filtered set then reads as a complete one.

    ``chemistry_rules`` records which version of the parsing and RDBE rules produced the
    numbers. Two archives of the same input can differ legitimately across a rule change;
    without the marker a reader cannot tell that from a computation that went wrong.
    """

    ordered = sorted(peaks, key=lambda peak: peak[1], reverse=True)[:max_peaks]
    base = max((intensity for _mz, intensity in ordered), default=0.0)
    quoted = [
        {"mz": round(mz, 4), "intensity_percent": round(intensity / base * 100, 1) if base else 0.0}
        for mz, intensity in ordered
    ]

    availability = spectrum_facts.get("evidence_available")
    state: dict[str, object] = {
        "spectrum": {
            **spectrum_facts,
            "peaks_total": len(peaks),
            "peaks_shown": len(quoted),
            "peaks_normalized_to_base_peak": True,
            "peaks": quoted,
            EVIDENCE_DEPENDENCIES_KEY: evidence_dependencies(
                evidence=availability if isinstance(availability, dict) else {},
                ordered=ordered,
                base=base,
                spectrum_facts=spectrum_facts,
                anchor=anchor,
            ),
        },
        "candidate_set": [candidate.as_state() for candidate in candidate_list],
        #: Which chemistry rules produced the numbers above. It is part of the state rather
        #: than only the snapshot because a reader comparing two archives has no other way
        #: to tell a mass computed under the old single-component parser from one computed
        #: under the current one, and a RDBE withheld by rule from one that went missing.
        "chemistry_rules": CHEMISTRY_RULES,
        #: Which toolkit computed the masses and isotope patterns (e.g. ``rdkit 2026.03.6``).
        #: The table is data, so its version belongs beside the rules: a reader reproducing a
        #: mass needs both, and neither is inferable from the number itself.
        "chemistry_toolkit": toolkit_version(),
    }
    if precision_ppm is not None:
        state["instrument"] = {
            "precision_ppm": precision_ppm,
            "note": "Mass errors below were computed by the calling code, not by you.",
        }
    if adduct_hypotheses:
        state["adduct_hypotheses"] = list(adduct_hypotheses)
    if truncation is not None:
        state["candidate_set_truncation"] = truncation
    if derivation is not None:
        state["candidate_set_derivation"] = derivation
    if notes:
        state["notes"] = list(notes)
    return state


def build_questions(
    candidate_list: Sequence[Candidate],
    *,
    precision_ppm: float | None,
    ask_isotope: bool,
) -> tuple[dict[str, dict[str, object]], dict[str, str]]:
    """Build the question map and the question-id to candidate-id mapping.

    A question is included only when the facts it refers to exist, so the model is
    never asked to judge a number that was not computed.
    """

    questions: dict[str, dict[str, object]] = {}
    mapping: dict[str, str] = {}

    for candidate in candidate_list:
        if precision_ppm is not None and candidate.mass_error_ppm is not None:
            question_id = f"{MASS_ERROR_PREFIX}{candidate.candidate_id}"
            questions[question_id] = {
                "type": "noul",
                "instructions": (
                    f"Candidate {candidate.candidate_id} has a mass error of "
                    f"{rounded(candidate.mass_error_ppm, 2)} ppm, and the acquisition's stated "
                    f"mass accuracy is {precision_ppm} ppm. Is that error within what this "
                    "measurement context can support? The error is already computed; do not "
                    "recalculate it."
                ),
            }
            mapping[question_id] = candidate.candidate_id

        if ask_isotope and candidate.isotope_theory and candidate.isotope_observed:
            question_id = f"{ISOTOPE_PREFIX}{candidate.candidate_id}"
            questions[question_id] = {
                "type": "noul",
                "instructions": (
                    f"For candidate {candidate.candidate_id}, the observed M+1 and M+2 "
                    "intensities are given in the state as isotope_observed, and the "
                    "values computed for this candidate's formula are given as "
                    "isotope_theory. Both are expressed relative to the monoisotopic "
                    "peak, so they are directly comparable. Do they agree closely enough "
                    "for this candidate to remain plausible? The values are already "
                    "computed; do not recalculate them."
                ),
            }
            mapping[question_id] = candidate.candidate_id

        # One yes/no per candidate, with a single meaning. The answer is mapped to a verdict in
        # code rather than asked for as a verdict, because a four-way choice on this axis came
        # back flat enough that its argmax was not reproducible. See REJECT_CRITERIA.
        question_id = f"{REJECT_PREFIX}{candidate.candidate_id}"
        questions[question_id] = {
            "type": "noul",
            "instructions": (
                f"Should candidate {candidate.candidate_id} be rejected as contradicting the "
                "evidence shown? Weigh only what the state contains: the computed mass error, "
                "the computed isotope comparison when present, and the spectrum itself. A "
                "candidate whose computed values are consistent with the stated accuracy should "
                "not be rejected merely for being unremarkable. Do not introduce a composition "
                "that is not in candidate_set."
            ),
            "criteria": REJECT_CRITERIA,
        }
        mapping[question_id] = candidate.candidate_id

    questions[DATA_QUALITY_ID] = {
        "type": "choice",
        "instructions": (
            "Is this spectrum informative enough for a candidate to be judged against it? "
            "Consider how many peaks were detected, how they are distributed, and whether "
            "the signal looks like a real spectrum rather than noise or a blank."
        ),
        "criteria": DATA_QUALITY_CRITERIA,
    }
    # 'marginal' is here so the three outcomes are informative / marginal /
    # uninformative rather than a binary that cannot express "usable but weak" — the
    # case where a verdict should be read with caution rather than either trusted or
    # discarded.
    questions[CANDIDATE_SET_COVERS_ID] = {
        "type": "noul",
        "instructions": (
            "Given the spectrum shown and the candidate_set listed, could the compound "
            "actually responsible for this spectrum plausibly be absent from that list? "
            "This asks about the completeness of the candidate set, not about which "
            "candidate is best."
        ),
    }
    return questions, mapping


def build_request(
    *,
    peaks: Sequence[tuple[float, float]],
    candidates: Sequence[Candidate],
    spectrum_facts: dict[str, object],
    precision_ppm: float | None = None,
    adduct_hypotheses: Sequence[str] = (),
    max_peaks: int = 20,
    truncation: dict[str, object] | None = None,
    notes: Sequence[str] = (),
    enforce_budget: bool = True,
    anchor: EvidenceAnchor | None = None,
    derivation: dict[str, object] | None = None,
) -> ShapedRequest:
    """Build one request from a spectrum and a candidate set.

    Raises:
        GateError: with ``BAD_CONFIG`` if the estimated request would exceed the
            documented per-request budget, or if there is no candidate to judge. Both
            are refused rather than trimmed silently: a request that had to be reshaped
            to fit is a different request, and the caller has to decide which candidates
            to drop.
    """

    if not candidates:
        raise GateError(
            BAD_CONFIG,
            "there is no candidate to judge; a gate with an empty candidate set would "
            "produce a confident answer about nothing",
        )
    if max_peaks < 1:
        raise GateError(BAD_CONFIG, f"max_peaks must be at least 1, got {max_peaks}")

    ask_isotope = any(candidate.isotope_theory and candidate.isotope_observed for candidate in candidates)

    state = build_state(
        peaks=peaks,
        max_peaks=max_peaks,
        spectrum_facts=spectrum_facts,
        precision_ppm=precision_ppm,
        adduct_hypotheses=adduct_hypotheses,
        candidate_list=candidates,
        truncation=truncation,
        notes=notes,
        anchor=anchor,
        derivation=derivation,
    )
    questions, mapping = build_questions(
        candidates, precision_ppm=precision_ppm, ask_isotope=ask_isotope
    )

    request = ShapedRequest(state=state, questions=questions, question_candidates=mapping)
    budget = request.budget()

    if enforce_budget:
        total = budget["state_tokens"] + budget["longest_question_tokens"]
        if total > STATE_BUDGET_TOKENS:
            raise GateError(
                BAD_CONFIG,
                f"the request would need about {total} tokens for state plus the longest "
                f"question, over the {STATE_BUDGET_TOKENS}-token budget. Lower "
                f"`maxCandidatesPerRequest` (currently {len(candidates)} candidates) or "
                f"`maxPeaks` (currently {max_peaks}) and retry.",
            )

    if len(candidates) == 1:
        request.warnings.append(
            "the candidate set holds a single candidate, so the judgement is about that "
            "one possibility and not about a choice between possibilities; the candidate "
            "source and the completeness question should be read together with it"
        )
    request.warnings.extend(_fact_warnings(candidates, precision_ppm=precision_ppm))
    return request


def _fact_warnings(
    candidates: Sequence[Candidate], *, precision_ppm: float | None
) -> list[str]:
    """Notes about the candidate set that a reader needs in order to read the verdicts."""

    warnings: list[str] = []
    without_formula = [c for c in candidates if c.formula is None]
    if without_formula:
        warnings.append(
            f"{len(without_formula)} of {len(candidates)} candidates carry no formula, so "
            "no mass error, RDBE or theoretical isotope pattern exists for them; their "
            "verdict rests on the library evidence alone"
        )
    if precision_ppm is None:
        warnings.append(
            "no mass accuracy is configured, so no mass error was computed and no mass "
            "question was asked; the judgement rests on the isotope comparison and the "
            "spectrum"
        )
    elif all(c.mass_error_ppm is None for c in candidates):
        warnings.append(
            "a mass accuracy is configured but no candidate has a mass error, which "
            "happens when the acquisition records no precursor m/z; check the input"
        )
    return warnings


def split_candidates(
    candidate_list: Sequence[Candidate], per_request: int
) -> list[list[Candidate]]:
    """Split a candidate set into request-sized slices.

    Every question in a request sees the same state and is evaluated independently, so
    candidates can be spread over several requests without changing any verdict. The
    split is reported (the caller records the slice count in the snapshot) rather than
    hidden, because "the top ten of forty candidates" is a different statement from
    "these forty candidates".
    """

    if per_request < 1:
        raise GateError(BAD_CONFIG, f"maxCandidatesPerRequest must be at least 1, got {per_request}")
    return [
        list(candidate_list[index : index + per_request])
        for index in range(0, len(candidate_list), per_request)
    ]


def sources_summary(candidate_list: Sequence[Candidate]) -> dict[str, int]:
    """Re-exported so callers do not need to import the candidates module directly."""

    return candidates_module.summarize_sources(candidate_list)
