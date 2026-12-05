"""Turning answers into an ordered, archivable result.

Two rules are enforced here, and both exist because the alternative looks reasonable
and is wrong.

**Ordering is by computed mass error, not by confidence.** ``confidence`` is the model's
certainty about its own judgement; it is not the probability that a candidate is real.
Using it as a quality score would repeat, in a new place, the mistake the POC already
demonstrated with the NIST library's own ``Prob`` field — there, the wrong answer scored
higher than the right one. Confidence is recorded for audit and used only to break a tie.

**A missing answer is a result, not an error.** When the judgement source is
unavailable — no key, a timeout, a malformed response — the outcome is
:data:`STATUS_UNJUDGED`, which is displayed like any other outcome. It is never
converted into a verdict, and no default is substituted.
"""

from __future__ import annotations

import json
import pathlib
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Sequence

from . import shaping
from .candidates import Candidate
from .jev import JevAnswer, JevResponse, declares_truncation, describe_truncation
from .rounding import rounded

#: Per-candidate status values. These reach the archive and the report.
STATUS_JUDGED = "judged"
STATUS_UNJUDGED = "unjudged"

#: Reject reasons, closed set. Free text would make the distribution unaccountable,
#: which is exactly the check that distinguishes reasoning about numbers from pattern
#: matching dressed up as one.
REASON_MASS_OUT_OF_TOLERANCE = "mass_out_of_tolerance"
REASON_ISOTOPE_PATTERN_MISMATCH = "isotope_pattern_mismatch"
REASON_UNSTATED_EVIDENCE = "reject_on_evidence_not_computed"
REASON_INSUFFICIENT_DATA = "insufficient_data"
REASON_UNJUDGED = "unjudged"

REJECT_REASONS = (
    REASON_MASS_OUT_OF_TOLERANCE,
    REASON_ISOTOPE_PATTERN_MISMATCH,
    REASON_UNSTATED_EVIDENCE,
    REASON_INSUFFICIENT_DATA,
    REASON_UNJUDGED,
)

#: Backwards-compatible alias for the old name of :data:`REASON_UNSTATED_EVIDENCE`, kept so a
#: reader of an older archive still finds the code they expect.
REASON_MODEL_REJECTED = REASON_UNSTATED_EVIDENCE

#: A Noul answer counts as "yes" at or above this probability.
NOUL_YES_THRESHOLD = 0.5

#: Probability a Choice answer's winning option must **exceed** for the answer to count as
#: determined. At or below this value no option has a majority, and the answer is a coin-flip.
#:
#: This exists because of a measured property of the first real runs, not a theory. Asked in
#: isolation whether a candidate should be carried forward, the model returned a nearly flat
#: distribution — ``carry_forward`` 0.41, ``carry_with_flag`` 0.30, ``reject`` 0.28 — and
#: reported ``confidence`` 0.14. A single candidate with no alternative to compare against is
#: an underdetermined question, and the model said so honestly. The argmax of that
#: distribution is still a *valid* answer to a forced-choice question, but calling it a
#: verdict in a report invites a reader to treat a 41 % preference as a decision.
#:
#: So the verdict is kept exactly as returned, the way the reader contract promises, and this
#: flag is attached alongside it. Code that gates on the verdict must treat a flagged answer
#: as "ask for the comparison" rather than as a pass or a fail.
MARGINAL_CHOICE_PROBABILITY = 0.5

#: Probability a candidate's derived two-way outcome must **exceed** for the verdict to be
#: reported as determined. It is deliberately higher than :data:`NOUL_YES_THRESHOLD`: that
#: constant decides *which* verdict an answer maps to, while this one decides whether the answer
#: is worth calling a verdict at all.
#:
#: ``0.6`` is chosen against measured behaviour, not taste. A backend whose answers carry no
#: signal returns 0.49–0.60 for every question; at a 0.5 boundary each of those becomes a
#: "determined" reject with confidence 0.59, which is a coin-flip wearing the label of a
#: decision. A binary answer of 55/45 cannot support a rejection, and saying so is the whole
#: point of the flag. This is a threshold on the *answer*, not on the candidate: a flagged
#: verdict is still archived verbatim, it is only refused the word "determined".
UNDETERMINED_MAX_PROBABILITY = 0.6


@dataclass
class CandidateVerdict:
    """The outcome for one candidate: what was asked, what came back, and why."""

    candidate_id: str
    source: str
    label: str
    formula: str | None
    neutral_mass: float | None
    mass_error_ppm: float | None
    rdbe: float | None
    status: str
    verdict: str | None = None
    confidence: float | None = None
    probabilities: dict[str, float] = field(default_factory=dict)
    reject_reason: str | None = None
    mass_error_acceptable: float | None = None
    isotope_consistent: float | None = None
    #: True when the winning option's probability is below
    #: :data:`UNDETERMINED_MAX_PROBABILITY`, meaning the question was underdetermined.
    undetermined_verdict: bool = False
    #: True when the backend declared that it truncated its own input for this answer. The
    #: verdict is kept as it arrived, but it cannot be called determined when the answer was
    #: computed without the whole prompt.
    provider_truncated: bool = False
    notes: list[str] = field(default_factory=list)
    error: dict[str, str] | None = None

    def as_dict(self) -> dict[str, object]:
        value: dict[str, object] = {
            "candidate_id": self.candidate_id,
            "source": self.source,
            "label": self.label,
            "status": self.status,
        }
        for key, item in (
            ("formula", self.formula),
            ("neutral_mass", _round(self.neutral_mass, 6)),
            ("mass_error_ppm", _round(self.mass_error_ppm, 2)),
            ("rdbe", _round(self.rdbe, 2)),
            ("verdict", self.verdict),
            ("confidence", _round(self.confidence, 4)),
            ("reject_reason", self.reject_reason),
            ("mass_error_acceptable", _round(self.mass_error_acceptable, 4)),
            ("isotope_consistent", _round(self.isotope_consistent, 4)),
        ):
            if item is not None:
                value[key] = item
        if self.undetermined_verdict:
            value["undetermined_verdict"] = True
            value["undetermined_note"] = (
                "the winning option's probability was at or below "
                f"{UNDETERMINED_MAX_PROBABILITY}, so no option dominated. The verdict above is "
                "the argmax of a near-tie and is reported for completeness, not as a "
                "determined outcome. Score this candidate against an alternative rather than "
                "relying on this answer."
            )
        if self.provider_truncated:
            value["provider_truncated"] = True
            value["provider_truncated_note"] = (
                "the backend declared that it truncated its own input for this answer (see the "
                "snapshot's provider_truncation), so the answer may have been produced without "
                "the whole state or question. It is archived as it arrived; it is not a "
                "determined outcome."
            )
        if self.probabilities:
            value["probabilities"] = {
                key: round(number, 4) for key, number in self.probabilities.items()
            }
        if self.notes:
            value["notes"] = list(self.notes)
        if self.error is not None:
            value["error"] = dict(self.error)
        return value


@dataclass
class GateResult:
    """A whole run: the ordered verdicts plus the facts needed to read them."""

    verdicts: list[CandidateVerdict]
    data_quality: str | None = None
    data_quality_confidence: float | None = None
    data_quality_probabilities: dict[str, float] = field(default_factory=dict)
    #: True when the data-quality Choice answer was itself a near-tie: no option exceeded
    #: :data:`MARGINAL_CHOICE_PROBABILITY`. The chosen label is kept, but a reader must not treat
    #: "informative" on a 0.31/0.26 split as the spectrum having been judged informative.
    data_quality_undetermined: bool = False
    candidate_set_covers: float | None = None
    model: str | None = None
    delivery: str = ""
    #: Held by reference, never copied: the run writes the keys it learns after judging
    #: (`delivery`, `model_reported`) onto this mapping, and both archives must see them.
    snapshot: dict[str, object] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    unjudged: list[dict[str, str]] = field(default_factory=list)
    #: How this judgement differs from what the candidate source alone proposed. Computed by
    #: `baseline_delta`; absent when the source carried no order (an enumeration does not rank).
    baseline: dict[str, object] | None = None

    @property
    def carried_forward(self) -> list[CandidateVerdict]:
        return [v for v in self.verdicts if v.verdict in shaping.CARRIED_FORWARD]

    @property
    def judged(self) -> list[CandidateVerdict]:
        return [v for v in self.verdicts if v.status == STATUS_JUDGED]

    @property
    def usable_for_identification(self) -> bool:
        """False when the spectrum itself was judged unable to support a judgement.

        This outranks the per-candidate verdicts: a candidate carried forward against a
        spectrum the model called uninformative is not an identification, and the report
        has to say so in one place rather than leave it to the reader to notice.
        """

        return self.data_quality != "uninformative"

    def as_dict(self) -> dict[str, object]:
        value: dict[str, object] = {
            "verdicts": [verdict.as_dict() for verdict in self.verdicts],
            # The report draws its reject-reason histogram from this field. It is produced by
            # this one serialiser because a second writer that omitted it made the report print
            # "no rejections" for a run in which every candidate had been rejected.
            "reject_reason_distribution": reject_reason_distribution(self.verdicts),
            "snapshot": self.snapshot,
        }
        if self.data_quality is not None:
            value["data_quality"] = self.data_quality
        if self.data_quality_confidence is not None:
            value["data_quality_confidence"] = round(self.data_quality_confidence, 4)
        if self.data_quality_probabilities:
            value["data_quality_probabilities"] = {
                key: round(number, 4) for key, number in self.data_quality_probabilities.items()
            }
        if self.data_quality_undetermined:
            value["data_quality_undetermined"] = True
            value["data_quality_undetermined_note"] = (
                "no option for the data-quality question exceeded "
                f"{MARGINAL_CHOICE_PROBABILITY}, so the label above is the argmax of a flat "
                "distribution rather than a judgement about the spectrum."
            )
        if self.candidate_set_covers is not None:
            value["candidate_set_covers"] = round(self.candidate_set_covers, 4)
        if self.model is not None:
            value["model"] = self.model
        if self.delivery:
            value["delivery"] = self.delivery
        if self.warnings:
            value["warnings"] = list(self.warnings)
        if self.unjudged:
            value["unjudged"] = self.unjudged
        if self.baseline is not None:
            value["baseline"] = self.baseline
        return value


def _round(value: float | None, places: int) -> float | None:
    return None if value is None else rounded(value, places)


def unjudged_result(
    candidates: Sequence[Candidate],
    error: object,
    *,
    snapshot: dict[str, object] | None = None,
    warnings: Sequence[str] = (),
) -> GateResult:
    """Build the result for a run whose judgement never happened.

    Every candidate is present, marked ``unjudged``, with the failure recorded. The
    alternative — returning an empty list — would let a caller mistake "was not judged"
    for "nothing to judge".
    """

    code = getattr(error, "code", "INTERNAL")
    message = getattr(error, "message", None) or f"{type(error).__name__}: {error}"
    verdicts = [
        CandidateVerdict(
            candidate_id=candidate.candidate_id,
            source=candidate.source,
            label=candidate.label,
            formula=candidate.formula,
            neutral_mass=candidate.neutral_mass,
            mass_error_ppm=candidate.mass_error_ppm,
            rdbe=candidate.rdbe,
            status=STATUS_UNJUDGED,
            reject_reason=REASON_UNJUDGED,
            notes=list(candidate.notes) + list(candidate.reader_notes),
            error={"code": str(code), "message": str(message)},
        )
        for candidate in candidates
    ]
    return GateResult(
        verdicts=verdicts,
        # Held by reference, not copied: `ops` writes `delivery` and `model_reported` onto this
        # same mapping after this call, and the result archive has to carry them too. The copy
        # that used to be here made a failed run's two archives disagree on their key set.
        snapshot=snapshot if snapshot is not None else {},
        warnings=list(warnings)
        + [
            "the judgement did not run, so no candidate has a verdict; this is a result, "
            "not a failure to report, and no substitute conclusion is offered"
        ],
        unjudged=[{"code": str(code), "message": str(message)}],
    )


def collect(
    response: JevResponse,
    candidates: Sequence[Candidate],
    question_candidates: dict[str, str],
    *,
    snapshot: dict[str, object] | None = None,
    warnings: Sequence[str] = (),
) -> GateResult:
    """Assemble the ordered result from a response and the candidates it was asked about.

    Raises:
        GateError: with ``SCHEMA_VIOLATION`` if the response is missing an answer for a
            candidate that was in the request. A partial response is not partially
            usable: the missing candidate's status would be indistinguishable from a
            verdict, which is the one confusion this module exists to prevent.
    """

    by_candidate: dict[str, dict[str, JevAnswer]] = {}
    for question_id, candidate_id in question_candidates.items():
        answer = response.answers.get(question_id)
        if answer is None:
            raise _missing(candidate_id, question_id)
        by_candidate.setdefault(candidate_id, {})[question_id] = answer

    verdicts: list[CandidateVerdict] = []
    for candidate in candidates:
        answers = by_candidate.get(candidate.candidate_id, {})
        if not answers:
            raise _missing(candidate.candidate_id, "(any question)")

        reject_answer = answers.get(f"{shaping.REJECT_PREFIX}{candidate.candidate_id}")
        if reject_answer is None:
            raise _missing(candidate.candidate_id, f"{shaping.REJECT_PREFIX}{candidate.candidate_id}")

        mass_answer = answers.get(f"{shaping.MASS_ERROR_PREFIX}{candidate.candidate_id}")
        isotope_answer = answers.get(f"{shaping.ISOTOPE_PREFIX}{candidate.candidate_id}")

        # The verdict is derived here rather than asked for. The question is a single yes/no —
        # "should this be rejected?" — because a four-way choice on this axis returned a flat
        # distribution whose argmax was not reproducible; see shaping.REJECT_CRITERIA.
        rejection = reject_answer.noul
        if rejection is None:
            raise _missing(candidate.candidate_id, f"{shaping.REJECT_PREFIX}{candidate.candidate_id}")
        rejected = rejection >= shaping.REJECT_THRESHOLD
        confidence = rejection if rejected else 1.0 - rejection
        probabilities = {
            shaping.VERDICT_REJECT: rejection,
            shaping.VERDICT_CARRY_FORWARD: 1.0 - rejection,
        }

        verdict = CandidateVerdict(
            candidate_id=candidate.candidate_id,
            source=candidate.source,
            label=candidate.label,
            formula=candidate.formula,
            neutral_mass=candidate.neutral_mass,
            mass_error_ppm=candidate.mass_error_ppm,
            rdbe=candidate.rdbe,
            status=STATUS_JUDGED,
            verdict=shaping.VERDICT_REJECT if rejected else shaping.VERDICT_CARRY_FORWARD,
            confidence=confidence,
            probabilities=probabilities,
            mass_error_acceptable=mass_answer.noul if mass_answer else None,
            isotope_consistent=isotope_answer.noul if isotope_answer else None,
            # Both channels: `notes` was shown to the model, `reader_notes` was not. The verdict
            # is the archive's record and the report's source, so it carries both — and it is not
            # an input to anything, which is what keeps the distinction meaningful.
            notes=list(candidate.notes) + list(candidate.reader_notes),
        )
        # A split answer — no option reaching the majority mark — is a coin-flip. It is derived as
        # not-rejected, because "not rejected" is what the answer literally says, and it is flagged
        # so no reader mistakes it for an endorsement. The flag is the only thing that marks it:
        # re-labelling the verdict itself would make the archive disagree with the answer it came
        # from, and the reader contract promises the verdict is what arrived.
        verdict.undetermined_verdict = (
            max(probabilities.values()) <= UNDETERMINED_MAX_PROBABILITY
        )
        if declares_truncation(response):
            # The backend says it did not read everything it was sent. The answer still arrived,
            # and it is archived verbatim — but it cannot be called a determined verdict when the
            # question it answers may have been cut off before the model saw it.
            verdict.provider_truncated = True
            verdict.undetermined_verdict = True
        verdict.reject_reason = _reject_reason(verdict)
        verdicts.append(verdict)

    quality = response.answers.get(shaping.DATA_QUALITY_ID)
    covers = response.answers.get(shaping.CANDIDATE_SET_COVERS_ID)

    quality_probabilities = quality.probabilities if quality else {}
    # The same rule the candidate verdicts use, applied to the only Choice answer in the request.
    # A flat four-way answer is not a judgement about the spectrum, and reporting "informative"
    # without saying so is how a coin-flip becomes a premise for every verdict below it.
    quality_undetermined = bool(
        quality_probabilities
        and max(quality_probabilities.values()) <= MARGINAL_CHOICE_PROBABILITY
    )

    result = GateResult(
        verdicts=order_verdicts(verdicts),
        data_quality=quality.choice if quality else None,
        data_quality_confidence=quality.confidence if quality else None,
        data_quality_probabilities=quality_probabilities,
        data_quality_undetermined=quality_undetermined,
        candidate_set_covers=covers.noul if covers else None,
        model=response.model,
        delivery=response.delivery,
        # Same rule as `unjudged_result`: one mapping per run, held by reference. The snapshot
        # a caller learns more about after this call is still this run's snapshot.
        snapshot=snapshot if snapshot is not None else {},
        warnings=list(warnings),
    )
    if quality_undetermined:
        result.warnings.append(
            "the data-quality question was underdetermined: no option exceeded "
            f"{MARGINAL_CHOICE_PROBABILITY}, so '{result.data_quality}' is the argmax of a flat "
            "distribution and says nothing about the spectrum. Treat every verdict below it as "
            "carrying no identification weight."
        )
    if result.candidate_set_covers is not None and result.candidate_set_covers >= NOUL_YES_THRESHOLD:
        result.warnings.append(
            "the completeness question answered that the responsible compound could "
            "plausibly be absent from the candidate set, so no verdict here is an "
            "identification; widen the candidate source and run again"
        )
    undetermined = [v for v in result.verdicts if v.undetermined_verdict]
    if undetermined:
        result.warnings.append(
            f"{len(undetermined)} of {len(result.verdicts)} verdict(s) were underdetermined: no "
            "option dominated the distribution, so the reported verdict is the argmax of a flat "
            "answer and carries no weight either way. A candidate judged on its own, with nothing "
            "to compare it against, is underdetermined by construction — scoring candidates "
            "against one another is what makes the answer informative."
        )
    if declares_truncation(response):
        result.warnings.append(
            "the backend declared that it truncated its own input for this request "
            f"({describe_truncation(response) or 'it did not say what it dropped'}); the answers "
            "are archived as they arrived, and every verdict from this request is marked "
            "provider_truncated and undetermined."
        )
    if not result.usable_for_identification and result.carried_forward:
        result.warnings.append(
            "candidates were carried forward even though the spectrum was judged unable "
            "to support a judgement; treat the verdicts as carrying no identification "
            "weight"
        )
    result.baseline = baseline_delta(candidates, result)
    return result


def _missing(candidate_id: str, question_id: str) -> Exception:
    from .errors import GateError, SCHEMA_VIOLATION  # noqa: PLC0415

    return GateError(
        SCHEMA_VIOLATION,
        f"the response has no answer for question '{question_id}' of candidate "
        f"'{candidate_id}'. A partial response is not partially usable: the missing "
        "candidate would be indistinguishable from one that was judged.",
    )


def _reject_reason(verdict: CandidateVerdict) -> str | None:
    """Derive a reject reason from the answers behind a rejection.

    Only produced for a rejection, and the numeric explanations take precedence: if the model
    rejected a candidate whose mass error it had already called unacceptable, the reason is the
    mass number rather than "the model said so".

    When both computed questions pass and the candidate is rejected anyway, the reason is
    :data:`REASON_UNSTATED_EVIDENCE` rather than a claim about the model's motives. The model may
    well be right — it sees the whole spectrum, and a library hit can be excluded by something
    this plugin never computes, such as a fragmentation pattern the candidate cannot produce. But
    the plugin cannot name that evidence, so it must not pretend to. What matters operationally
    is that the count is visible: a run whose rejections are mostly of this kind is a run where
    the judgements are not resting on the numbers this plugin supplied, and the report says so.
    """

    if verdict.verdict not in (shaping.VERDICT_REJECT, shaping.VERDICT_CARRY_WITH_FLAG):
        return None
    if verdict.verdict == shaping.VERDICT_CARRY_WITH_FLAG:
        # Kept forward on a split answer: not a rejection, but flagged, and the reason records
        # which computed evidence is thin.
        if verdict.mass_error_acceptable is not None and verdict.mass_error_acceptable < NOUL_YES_THRESHOLD:
            return REASON_MASS_OUT_OF_TOLERANCE
        if verdict.isotope_consistent is not None and verdict.isotope_consistent < NOUL_YES_THRESHOLD:
            return REASON_ISOTOPE_PATTERN_MISMATCH
        return REASON_UNSTATED_EVIDENCE
    if verdict.mass_error_acceptable is not None and verdict.mass_error_acceptable < NOUL_YES_THRESHOLD:
        return REASON_MASS_OUT_OF_TOLERANCE
    if verdict.isotope_consistent is not None and verdict.isotope_consistent < NOUL_YES_THRESHOLD:
        return REASON_ISOTOPE_PATTERN_MISMATCH
    return REASON_UNSTATED_EVIDENCE


def baseline_delta(
    candidates: Sequence[Candidate], result: "GateResult"
) -> dict[str, object] | None:
    """What the gate changed relative to the candidate source's own ordering.

    This exists because a judgement that agrees with its input is indistinguishable, in the
    output, from having run no judgement at all. The value of the gate is exactly the difference,
    so the difference is stated rather than left for a reader to reconstruct by comparing two
    files.

    Returns ``None`` when no candidate carries a source order. An enumeration does not rank its
    output, so there is no baseline to compare against and inventing one would be worse than
    saying nothing.
    """

    ordered = [c for c in candidates if c.source_order is not None]
    if not ordered:
        return None
    ordered.sort(key=lambda c: c.source_order or 0)

    baseline_top = ordered[0]
    by_id = {verdict.candidate_id: verdict for verdict in result.verdicts}

    baseline_ranked_ids = [c.candidate_id for c in ordered]
    gate_order = [verdict.candidate_id for verdict in result.verdicts]
    # The gate's order restricted to candidates the source also ranked, so the comparison is
    # between two orderings of the same set rather than between sets of different sizes.
    gate_restricted = [cid for cid in gate_order if cid in set(baseline_ranked_ids)]

    baseline_top_verdict = by_id.get(baseline_top.candidate_id)
    overridden = bool(
        baseline_top_verdict is not None
        and baseline_top_verdict.status == STATUS_JUDGED
        and baseline_top_verdict.verdict not in shaping.CARRIED_FORWARD
    )
    reordered = gate_restricted != baseline_ranked_ids

    delta: dict[str, object] = {
        "baseline_source": ordered[0].source,
        "baseline_top": {
            "candidate_id": baseline_top.candidate_id,
            "label": baseline_top.label,
            "library_rank": baseline_top.library_rank,
            "library_match": baseline_top.library_match,
            "library_probability": baseline_top.library_probability,
        },
        "gate_top": None,
        "overridden_baseline_top": overridden,
        "gate_changed_order": reordered,
        "baseline_top_verdict": (
            None
            if baseline_top_verdict is None
            else {
                "status": baseline_top_verdict.status,
                "verdict": baseline_top_verdict.verdict,
                "reject_reason": baseline_top_verdict.reject_reason,
                "confidence": _round(baseline_top_verdict.confidence, 4),
            }
        ),
    }

    carried = result.carried_forward
    if carried:
        delta["gate_top"] = {
            "candidate_id": carried[0].candidate_id,
            "label": carried[0].label,
            "mass_error_ppm": _round(carried[0].mass_error_ppm, 2),
        }
    elif result.judged:
        delta["gate_top"] = None
    else:
        delta["gate_top"] = "unjudged"
    return delta


def describe_baseline_delta(delta: dict[str, object] | None, *, candidate_count: int) -> list[str]:
    """Render the comparison as statements a reader can quote.

    Facts only: who the source put first, what the gate did with it, and whether the order moved.
    No explanation of motive - the report cannot know why the gate disagreed, and guessing would
    be the same error as guessing a molecular ion.
    """

    if delta is None:
        return []

    lines: list[str] = []
    top = delta.get("baseline_top") or {}
    verdict = delta.get("baseline_top_verdict") or {}
    lines.append(
        f"候选源的第一名：`{top.get('label')}`"
        + (
            f"（rank {top.get('library_rank')}, match {top.get('library_match')}）"
            if top.get("library_rank") is not None
            else ""
        )
    )
    if top.get("library_probability") is not None:
        lines.append(f"库自报的匹配度：`Prob {top.get('library_probability')}`")

    if verdict.get("status") == STATUS_UNJUDGED:
        lines.append("门控对该候选：**未判定**（判定未运行）")
    elif verdict:
        lines.append(
            f"门控对该候选：`{verdict.get('verdict')}`"
            + (f"，理由 `{verdict.get('reject_reason')}`" if verdict.get("reject_reason") else "")
            + (f"，confidence `{verdict.get('confidence')}`" if verdict.get("confidence") is not None else "")
        )

    if delta.get("overridden_baseline_top"):
        lines.append(
            "**差异：门控推翻了候选源的第一名。** 这是不使用门控时不会出现的结论。"
        )
    elif delta.get("gate_changed_order"):
        lines.append("**差异：门控改变了候选源的顺序。**")
    else:
        lines.append("差异：门控未改变候选源的顺序，判定与其一致。")

    if candidate_count == 1:
        lines.append(
            "候选源只给出 1 个候选。门控拒绝它不等于「没有化合物」，而是「该候选不被现有证据支持」；"
            "两者在输出上必须区分。"
        )
    return lines


def order_verdicts(verdicts: Sequence[CandidateVerdict]) -> list[CandidateVerdict]:
    """Order by computed mass error, then by confidence, then by candidate id.

    Mass error first because it is the one number in the set that is a measurement
    rather than a judgement. Confidence is only a tie-breaker; see the module docstring
    for why it must not be the primary key.
    """

    def key(verdict: CandidateVerdict) -> tuple[int, float, float, str]:
        has_error = 0 if verdict.mass_error_ppm is not None else 1
        error = abs(verdict.mass_error_ppm) if verdict.mass_error_ppm is not None else float("inf")
        confidence = -(verdict.confidence if verdict.confidence is not None else 0.0)
        return (has_error, error, confidence, verdict.candidate_id)

    return sorted(verdicts, key=key)


def reject_reason_distribution(verdicts: Sequence[object]) -> dict[str, int]:
    """Count reject reasons, for the report and for the causal-attribution check.

    Accepts verdict objects and the archived mappings of them alike, so the report can derive
    the histogram from an archive written before the field was stored. One counting rule with
    two inputs, rather than a second implementation in the report that could disagree with
    this one about what a rejection reason is.
    """

    counts: dict[str, int] = {}
    for verdict in verdicts:
        reason = getattr(verdict, "reject_reason", None)
        if reason is None and isinstance(verdict, Mapping):
            reason = verdict.get("reject_reason")
        if reason is None:
            continue
        counts[str(reason)] = counts.get(str(reason), 0) + 1
    return counts


def write_archive(result: GateResult, path: pathlib.Path) -> pathlib.Path:
    """Write the structured result. The report is rendered from this file, not re-derived.

    Serialisation goes through :meth:`GateResult.as_dict`, so the archive, the mapping the
    report is rendered from and the value the tool layer returns are one object written
    once. A second serialiser here is how the archive came to be missing
    ``reject_reason_distribution``: the report read the field, the writer of the run's own
    result file did not produce it, and a run whose every candidate was rejected was
    reported as having no rejections at all.
    """

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(result.as_dict(), ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return path


def read_archive(path: pathlib.Path) -> dict[str, object]:
    """Read a result file back, for the re-render tool that never calls the API."""

    return json.loads(path.read_text(encoding="utf-8"))
