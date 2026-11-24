"""Checking a state against the boundary discipline, from the artifacts alone.

This is the second half of a pair. The first half is the declaration the state now carries
(:data:`shaping.EVIDENCE_DEPENDENCIES_KEY`): for every measurable piece of evidence, the raw
item it was measured from and whether that item is among the peaks quoted. This module reads
that declaration and says whether it holds.

Three verdicts, and the middle one is the point:

``pass``
    the invariant was checked and holds.
``warn``
    **it could not be checked.** A state written before the declaration existed has nothing to
    verify, and reporting that as ``pass`` would turn "we do not know" into "it is fine" - the
    one substitution this plugin refuses everywhere else.
``fail``
    the invariant was violated: only one reading of the input is left.

What it does **not** do is equally load-bearing. It cannot prove the absence of an undeclared
emission, it does not check style, and it never repairs anything. What it verifies is that the
declaration and the artifact agree, not that the numbers are chemically right - that is the
evidence axes' job, and the verdicts' job after them.

The input is an artifact, so this runs on an archive and needs no spectrum, no network and no
API key. That is deliberate: the checks that matter most here are exactly the ones that would
otherwise only be exercised on real data.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import sys
from dataclasses import dataclass, field

from . import shaping

#: The three verdicts, ordered by severity so a report's overall verdict is the maximum.
VERDICT_PASS = "pass"
VERDICT_WARN = "warn"
VERDICT_FAIL = "fail"
_SEVERITY = {VERDICT_PASS: 0, VERDICT_WARN: 1, VERDICT_FAIL: 2}

#: The evidence statuses the plugin is allowed to write.
EVIDENCE_STATUSES = ("available", "not_available", "not_computed")

#: Question-id prefixes whose candidates a reader follows to a per-candidate field.
_PREFIX_TO_FIELD = {
    shaping.MASS_ERROR_PREFIX: "mass_error_ppm",
    shaping.ISOTOPE_PREFIX: "isotope_observed",
    shaping.REJECT_PREFIX: None,
}

#: Field names the question text may name, where each one has to exist, and **which evidence axis
#: gates it**. Matched as literal text: parsing English prose for identifiers would produce
#: findings nobody could reproduce.
#:
#: The gate is what keeps this rule honest. The rejection question reads "weigh only what the
#: state contains: the computed mass error, the computed isotope comparison when present, and the
#: spectrum itself" - so *every* rejection question names the mass error, including in a run
#: where no mass error exists. Requiring the field whenever the words appear would fail every
#: archive whose acquisition recorded no precursor m/z, which is most EI data. A field gated on
#: an axis the state does not support is therefore not a finding at all: there is nothing to
#: check.
QUESTION_FIELD_VOCABULARY: dict[str, tuple[tuple[str, ...], str | None]] = {
    "isotope_observed": (("candidate_set", "isotope_observed"), "isotope"),
    "isotope_theory": (("candidate_set", "isotope_theory"), "isotope"),
    "mass error": (("candidate_set", "mass_error_ppm"), "mass"),
    "candidate_set": (("candidate_set",), None),
    "spectrum": (("spectrum",), None),
}


@dataclass
class Finding:
    """One rule's result for one subject."""

    rule: str
    verdict: str
    subject: str
    detail: str

    def as_dict(self) -> dict[str, str]:
        return {
            "rule": self.rule,
            "verdict": self.verdict,
            "subject": self.subject,
            "detail": self.detail,
        }


@dataclass
class Report:
    """Every finding for one artifact, plus the verdict that summarises them."""

    subject: str
    findings: list[Finding] = field(default_factory=list)

    @property
    def verdict(self) -> str:
        worst = VERDICT_PASS
        for finding in self.findings:
            if _SEVERITY[finding.verdict] > _SEVERITY[worst]:
                worst = finding.verdict
        return worst

    def counted(self) -> dict[str, int]:
        counts = {VERDICT_PASS: 0, VERDICT_WARN: 0, VERDICT_FAIL: 0}
        for finding in self.findings:
            counts[finding.verdict] += 1
        return counts

    def as_dict(self) -> dict[str, object]:
        return {
            "subject": self.subject,
            "verdict": self.verdict,
            "counted": self.counted(),
            "findings": [finding.as_dict() for finding in self.findings],
        }


def _find(state: dict[str, object], path: tuple[str, ...]) -> object | None:
    """Follow a path through nested dicts, returning ``None`` when any step is missing."""

    cursor: object = state
    for key in path:
        if not isinstance(cursor, dict) or key not in cursor:
            return None
        cursor = cursor[key]
    return cursor


def _candidates(state: dict[str, object]) -> list[dict[str, object]]:
    value = state.get("candidate_set")
    if not isinstance(value, list):
        return []
    return [entry for entry in value if isinstance(entry, dict)]


def _any_candidate_has(state: dict[str, object], key: str) -> bool:
    return any(key in entry for entry in _candidates(state))


def check_question_fields(
    state: dict[str, object], questions: dict[str, object]
) -> list[Finding]:
    """R1: every field a question names must be somewhere in the state.

    A question that refers to ``isotope_observed`` while the state carries no such field asks
    the model to judge something it was never shown. That is not a formatting problem: the
    answer still arrives, and it is still mapped to a verdict.

    One finding per distinct field rather than per question. A forty-candidate run asks a hundred
    questions, and a checker that prints a hundred lines of the same sentence is a checker
    nobody reads.

    A field whose gating axis this state does not support is **skipped, silently**: the question
    names it conditionally ("the computed mass error, the computed isotope comparison when
    present"), and demanding the field anyway would fail every archive without a precursor -
    which is most EI data. Reporting that as ``warn`` would be worse than useless, because a
    checker that warns on the ordinary case is a checker that gets switched off.
    """

    spectrum = state.get("spectrum")
    evidence = spectrum.get("evidence_available") if isinstance(spectrum, dict) else {}
    statuses = {
        kind: entry.get("status") if isinstance(entry, dict) else entry
        for kind, entry in (evidence.items() if isinstance(evidence, dict) else [])
    }

    mentioned: dict[str, int] = {}
    for question in questions.values():
        instructions = question.get("instructions") if isinstance(question, dict) else None
        if not isinstance(instructions, str):
            continue
        lowered = instructions.lower()
        for term in QUESTION_FIELD_VOCABULARY:
            if term.lower() in lowered:
                mentioned[term] = mentioned.get(term, 0) + 1

    findings: list[Finding] = []
    for term, count in sorted(mentioned.items()):
        path, gated_on = QUESTION_FIELD_VOCABULARY[term]
        if gated_on is not None and statuses.get(gated_on) != "available":
            continue
        present = (
            _find(state, path) is not None
            if len(path) == 1
            else _any_candidate_has(state, path[1])
        )
        findings.append(
            Finding(
                rule="R1_question_fields_present",
                verdict=VERDICT_PASS if present else VERDICT_FAIL,
                subject=term,
                detail=(
                    f"named by {count} question(s) and resolves in the state"
                    if present
                    else (
                        f"'{term}' is named by {count} question(s), but the state carries no "
                        "such field"
                    )
                ),
            )
        )
    return findings


def check_reduction(state: dict[str, object]) -> list[Finding]:
    """R3: the quoted peaks must agree with the counts that describe them.

    Reported counts are how a reader sees how much was left out. If they disagree with the list
    they describe, the reader's only estimate of what is missing is wrong.

    A count that is **absent** is a different thing from a count that contradicts the list. Every
    state this plugin writes carries both, so an absent one means the file is older than the
    field; that is reported as unverifiable rather than as a violation, on the same principle R5
    follows.
    """

    spectrum = state.get("spectrum")
    if not isinstance(spectrum, dict):
        return [
            Finding(
                rule="R3_reduction_consistent",
                verdict=VERDICT_FAIL,
                subject="spectrum",
                detail="the state has no spectrum block, so no reduction can be read at all",
            )
        ]

    peaks = spectrum.get("peaks")
    if not isinstance(peaks, list):
        return [
            Finding(
                rule="R3_reduction_consistent",
                verdict=VERDICT_FAIL,
                subject="peaks",
                detail="the spectrum block carries no peak list",
            )
        ]

    shown = spectrum.get("peaks_shown")
    total = spectrum.get("peaks_total")
    findings: list[Finding] = []

    if not isinstance(shown, int):
        findings.append(
            Finding(
                rule="R3_reduction_consistent",
                verdict=VERDICT_WARN,
                subject="peaks_shown",
                detail=(
                    "the state does not say how many peaks it shows, so neither that count nor "
                    "the total can be checked"
                ),
            )
        )
        return findings

    consistent = shown == len(peaks)
    findings.append(
        Finding(
            rule="R3_reduction_consistent",
            verdict=VERDICT_PASS if consistent else VERDICT_FAIL,
            subject="peaks_shown",
            detail=(
                f"peaks_shown={shown} matches the {len(peaks)} peak(s) quoted"
                if consistent
                else f"peaks_shown={shown!r} does not match the {len(peaks)} peak(s) quoted"
            ),
        )
    )

    if not isinstance(total, int):
        findings.append(
            Finding(
                rule="R3_reduction_consistent",
                verdict=VERDICT_WARN,
                subject="peaks_total",
                detail="the state states no total, so the shown count cannot be placed in it",
            )
        )
    else:
        counted = total >= shown
        findings.append(
            Finding(
                rule="R3_reduction_consistent",
                verdict=VERDICT_PASS if counted else VERDICT_FAIL,
                subject="peaks_total",
                detail=(
                    f"peaks_total={total} covers the {shown} shown"
                    if counted
                    else f"peaks_total={total!r} does not cover peaks_shown={shown!r}"
                ),
            )
        )

    if spectrum.get("peaks_normalized_to_base_peak") and peaks:
        intensities = [
            peak.get("intensity_percent")
            for peak in peaks
            if isinstance(peak, dict) and isinstance(peak.get("intensity_percent"), (int, float))
        ]
        top = max(intensities, default=None)
        normalized = top is not None and abs(top - 100.0) <= 0.5
        findings.append(
            Finding(
                rule="R3_reduction_consistent",
                verdict=VERDICT_PASS if normalized else VERDICT_FAIL,
                subject="peaks_normalized_to_base_peak",
                detail=(
                    f"the tallest quoted peak is {top}% of the base peak"
                    if normalized
                    else f"the state claims normalisation but the tallest quoted peak is {top}%"
                ),
            )
        )

    return findings


def check_evidence_statuses(state: dict[str, object]) -> list[Finding]:
    """R6: the availability map must stay a closed vocabulary, with a reason when available.

    An absent map is unverifiable, not a violation: the map is how the state says which evidence
    was measurable at all, and a state written before it existed has nothing to check.
    """

    spectrum = state.get("spectrum")
    evidence = spectrum.get("evidence_available") if isinstance(spectrum, dict) else None
    if not isinstance(evidence, dict) or not evidence:
        return [
            Finding(
                rule="R6_evidence_status",
                verdict=VERDICT_WARN,
                subject="evidence_available",
                detail="the state records no evidence-availability map",
            )
        ]

    findings: list[Finding] = []
    for kind, entry in evidence.items():
        status = entry.get("status") if isinstance(entry, dict) else entry
        if status not in EVIDENCE_STATUSES:
            findings.append(
                Finding(
                    rule="R6_evidence_status",
                    verdict=VERDICT_FAIL,
                    subject=str(kind),
                    detail=f"status {status!r} is outside {EVIDENCE_STATUSES}",
                )
            )
            continue
        if status == "available":
            reason = entry.get("reason") if isinstance(entry, dict) else None
            has_reason = isinstance(reason, str) and reason.strip() != ""
            findings.append(
                Finding(
                    rule="R6_evidence_status",
                    verdict=VERDICT_PASS if has_reason else VERDICT_FAIL,
                    subject=str(kind),
                    detail=(
                        "available, with the measurement it was taken from stated"
                        if has_reason
                        else "available, but no reason names what it was measured from"
                    ),
                )
            )
        else:
            findings.append(
                Finding(
                    rule="R6_evidence_status",
                    verdict=VERDICT_PASS,
                    subject=str(kind),
                    detail=f"status {status}",
                )
            )
    return findings


def check_dependency_closure(state: dict[str, object]) -> list[Finding]:
    """R5: what an available axis rests on must be declared, and declared honestly.

    Three levels, and each is one finding: the axis is **available**; the item it was measured
    from is **declared**; that item is **shown** in the state, or the state says why not.

    A state with no declaration at all is ``warn``, not ``fail``. It was written before the
    declaration existed, and calling that a violation would mean inventing an intent the file
    does not carry. A state that carries the declaration and breaks it is a different thing: the
    producer knew the contract.

    A state whose declaration is intact but which has **no available axis at all** is ``warn``
    too, and that one is said out loud rather than left as no output: with nothing measured there
    is nothing to declare, so a run that computed no evidence would produce fewer findings than a
    run that computed some and declared it honestly - and a table read by "more passes is
    cleaner" would rank it the better run. The number of readings a judgement rests on is exactly
    what a reader has to be able to see.
    """

    spectrum = state.get("spectrum")
    evidence = spectrum.get("evidence_available") if isinstance(spectrum, dict) else None
    declarations = (
        spectrum.get(shaping.EVIDENCE_DEPENDENCIES_KEY) if isinstance(spectrum, dict) else None
    )

    if not isinstance(declarations, dict):
        return [
            Finding(
                rule="R5_dependency_closure",
                verdict=VERDICT_WARN,
                subject="evidence_dependencies",
                detail=(
                    "this state carries no evidence-dependency declaration, so what its readings "
                    "rest on cannot be verified; it was written before the declaration existed"
                ),
            )
        ]

    if not isinstance(evidence, dict) or not evidence:
        return [
            Finding(
                rule="R5_dependency_closure",
                verdict=VERDICT_WARN,
                subject="evidence_dependencies",
                detail="there is no availability map to check the declaration against",
            )
        ]

    if not any(
        isinstance(entry, dict) and entry.get("status") == "available"
        for entry in evidence.values()
    ):
        # Nothing was measurable in this run, so there is nothing the declaration could be
        # checked against. That is unverifiable, not clean: returning no finding at all would
        # make this run's table shorter (and so better looking) than a run that did compute
        # evidence and declared it, which is the comparison a reader must not be handed.
        return [
            Finding(
                rule="R5_dependency_closure",
                verdict=VERDICT_WARN,
                subject="evidence_dependencies",
                detail=(
                    "no evidence axis is available in this run, so there is no reading whose "
                    "dependency could be checked: the judgement this state describes does not "
                    "rest on any computed evidence"
                ),
            )
        ]

    findings: list[Finding] = []
    for kind, entry in evidence.items():
        if not isinstance(entry, dict) or entry.get("status") != "available":
            continue
        declared = declarations.get(kind)
        if not isinstance(declared, dict):
            findings.append(
                Finding(
                    rule="R5_dependency_closure",
                    verdict=VERDICT_FAIL,
                    subject=str(kind),
                    detail=(
                        f"'{kind}' is reported as available but no dependency is declared for it"
                    ),
                )
            )
            continue

        raw_ref = declared.get("raw_ref")
        named = isinstance(raw_ref, str) and raw_ref.strip() != ""
        findings.append(
            Finding(
                rule="R5_dependency_closure",
                verdict=VERDICT_PASS if named else VERDICT_FAIL,
                subject=str(kind),
                detail=(
                    f"declared as measured from '{raw_ref}'"
                    if named
                    else "declared, but the item it was measured from is not named"
                ),
            )
        )

        shown = declared.get("in_reduced_view")
        if not isinstance(shown, bool):
            findings.append(
                Finding(
                    rule="R5_dependency_closure",
                    verdict=VERDICT_FAIL,
                    subject=str(kind),
                    detail="the declaration does not say whether the item is in the quoted view",
                )
            )
            continue
        if shown:
            findings.append(
                Finding(
                    rule="R5_dependency_closure",
                    verdict=VERDICT_PASS,
                    subject=str(kind),
                    detail="the item this reading rests on is among the peaks quoted",
                )
            )
            continue

        caveat = declared.get("caveat")
        declared_gap = isinstance(caveat, str) and caveat.strip() != ""
        findings.append(
            Finding(
                rule="R5_dependency_closure",
                verdict=VERDICT_PASS if declared_gap else VERDICT_FAIL,
                subject=str(kind),
                detail=(
                    "the item is not in the quoted view, and the state says so"
                    if declared_gap
                    else (
                        "the item is not in the quoted view and the state does not say so: a "
                        "reader cannot tell this from a number nothing supports"
                    )
                ),
            )
        )
    return findings


def check_truncation(
    state: dict[str, object], snapshot: dict[str, object] | None
) -> list[Finding]:
    """R4: a candidate set that was cut down must say so.

    Only checkable when a snapshot records the size the set had before the limits applied. A
    hidden truncation makes a judgement about a set the reader believes was complete.

    The comparison is against ``min(candidate_count, max_candidates_per_request)`` and not against
    the raw count, because a run that exceeds the per-request ceiling is **split**, and each
    slice's state legitimately carries only its own share. Comparing against the raw count would
    report every multi-slice run as a violation - which is what this rule did before a sliced run
    was tried against it. That ceiling is an upper bound, not a fixed size: the **last** slice
    carries the remainder (``candidate_count mod max_candidates_per_request``, or a full slice when
    the division is exact), so either a full slice or that remainder is accepted. Without the
    ceiling in the snapshot the two are indistinguishable, and the answer is "unverifiable" rather
    than a guess.
    """

    if not isinstance(snapshot, dict):
        return [
            Finding(
                rule="R4_candidate_truncation_declared",
                verdict=VERDICT_WARN,
                subject="candidate_set",
                detail="no snapshot was supplied, so a truncation cannot be detected",
            )
        ]

    total = snapshot.get("candidate_count")
    per_request = snapshot.get("max_candidates_per_request")
    kept = len(_candidates(state))
    truncation = state.get("candidate_set_truncation")

    if not isinstance(total, int):
        return [
            Finding(
                rule="R4_candidate_truncation_declared",
                verdict=VERDICT_WARN,
                subject="candidate_set",
                detail="the snapshot records no candidate count to compare against",
            )
        ]

    if kept >= total:
        return [
            Finding(
                rule="R4_candidate_truncation_declared",
                verdict=VERDICT_PASS,
                subject="candidate_set",
                detail=f"the state carries all {kept} candidate(s) the snapshot counted",
            )
        ]

    if not isinstance(per_request, int):
        return [
            Finding(
                rule="R4_candidate_truncation_declared",
                verdict=VERDICT_WARN,
                subject="candidate_set",
                detail=(
                    f"the snapshot counted {total} candidate(s) and the state carries {kept}, but "
                    "the snapshot records no per-request ceiling: a request split and a truncated "
                    "set cannot be told apart"
                ),
            )
        ]

    # A slice carries at most ``per_request`` candidates; the last one carries only what is left
    # (``total mod per_request``, a full slice when the division is exact). Taking the ceiling as
    # the size every slice should have reports the last slice of every run whose total is not a
    # multiple of it as a hidden truncation.
    expected = min(total, per_request)
    last_slice = total % per_request or per_request
    if kept >= expected or kept == last_slice:
        return [
            Finding(
                rule="R4_candidate_truncation_declared",
                verdict=VERDICT_PASS,
                subject="candidate_set",
                detail=(
                    f"{total} candidate(s) counted at {per_request} per request: a state carrying "
                    f"{kept} is one slice of the run, not a set that was cut down"
                ),
            )
        ]

    declared = isinstance(truncation, dict)
    return [
        Finding(
            rule="R4_candidate_truncation_declared",
            verdict=VERDICT_PASS if declared else VERDICT_FAIL,
            subject="candidate_set",
            detail=(
                f"{total - kept} candidate(s) were dropped and the truncation is declared"
                if declared
                else (
                    f"the snapshot counted {total} candidate(s) at {per_request} per request, so "
                    f"a slice should carry {expected}, but the state carries {kept} and no "
                    "truncation is declared"
                )
            ),
        )
    ]


def check_candidate_provenance(state: dict[str, object]) -> list[Finding]:
    """R7: an enumerated candidate set must declare what the enumeration searched and left out.

    The candidate set is a **filtered** view of a mass window, never the window itself: the
    element bounds remove compositions the sample cannot contain and the RDBE window removes
    compositions no neutral molecule can have. A state that lists the survivors without naming
    the filters invites the reader — and the model — to take "19 candidates" for "19 possible
    formulas", which is a confident answer to a question nobody measured.

    A state with enumerated candidates and **no** declaration is ``warn``, not ``fail``: it was
    written before the declaration existed, and calling that a violation would invent an intent
    the file does not carry. A declaration that contradicts itself is a different thing — the
    producer knew the contract.

    A hit-table state has no enumeration to describe, so this rule says nothing about it. That is
    not a pass: there is no claim here to check.
    """

    enumerated = [
        entry for entry in _candidates(state) if entry.get("source") == "enumerated"
    ]
    if not enumerated:
        return []

    derivation = state.get("candidate_set_derivation")
    if not isinstance(derivation, dict):
        return [
            Finding(
                rule="R7_candidate_set_derivation",
                verdict=VERDICT_WARN,
                subject="candidate_set_derivation",
                detail=(
                    "this state lists enumerated candidates but declares nothing about the "
                    "enumeration that produced them, so a filtered set is indistinguishable "
                    "from the whole mass window; it predates the derivation block"
                ),
            )
        ]

    findings: list[Finding] = []
    listed = derivation.get("candidates_from_source")
    if not isinstance(listed, int):
        findings.append(
            Finding(
                rule="R7_candidate_set_derivation",
                verdict=VERDICT_FAIL,
                subject="candidates_from_source",
                detail="the derivation does not record how many candidates the enumeration produced",
            )
        )
    elif listed < len(enumerated):
        findings.append(
            Finding(
                rule="R7_candidate_set_derivation",
                verdict=VERDICT_FAIL,
                subject="candidates_from_source",
                detail=(
                    f"the enumeration is declared to have produced {listed} candidate(s), but this "
                    f"state lists {len(enumerated)} of them"
                ),
            )
        )
    else:
        findings.append(
            Finding(
                rule="R7_candidate_set_derivation",
                verdict=VERDICT_PASS,
                subject="candidates_from_source",
                detail=(
                    f"the enumeration produced {listed} candidate(s); this state lists "
                    f"{len(enumerated)} of them"
                ),
            )
        )

    inside = derivation.get("compositions_within_window")
    if inside is not None and not isinstance(inside, int):
        findings.append(
            Finding(
                rule="R7_candidate_set_derivation",
                verdict=VERDICT_FAIL,
                subject="compositions_within_window",
                detail="the declared count of compositions inside the window is not a number",
            )
        )
    elif isinstance(inside, int) and isinstance(listed, int) and inside < listed:
        findings.append(
            Finding(
                rule="R7_candidate_set_derivation",
                verdict=VERDICT_FAIL,
                subject="compositions_within_window",
                detail=(
                    f"the window is declared to hold {inside} composition(s) yet {listed} "
                    "candidate(s) were produced from it"
                ),
            )
        )

    bounds = derivation.get("element_bounds")
    findings.append(
        Finding(
            rule="R7_candidate_set_derivation",
            verdict=VERDICT_PASS if isinstance(bounds, str) and bounds.strip() else VERDICT_FAIL,
            subject="element_bounds",
            detail=(
                f"searched {bounds}" if isinstance(bounds, str) and bounds.strip() else
                "the derivation does not name the element bounds that were searched"
            ),
        )
    )

    window = derivation.get("rdbe_window")
    well_formed = isinstance(window, (list, tuple)) and len(window) == 2
    findings.append(
        Finding(
            rule="R7_candidate_set_derivation",
            verdict=VERDICT_PASS if well_formed else VERDICT_FAIL,
            subject="rdbe_window",
            detail=(
                f"compositions outside {list(window)} were excluded" if well_formed else
                "the derivation does not state the RDBE window that was applied"
            ),
        )
    )

    excluded = derivation.get("excluded")
    if isinstance(excluded, dict):
        bad = [
            key
            for key, value in excluded.items()
            if not isinstance(value, int) or isinstance(value, bool) or value < 0
        ]
        findings.append(
            Finding(
                rule="R7_candidate_set_derivation",
                verdict=VERDICT_FAIL if bad else VERDICT_PASS,
                subject="excluded",
                detail=(
                    f"exclusions are not counts: {bad}" if bad else
                    ", ".join(f"{key}={value}" for key, value in sorted(excluded.items())) or
                    "no composition was excluded by a filter"
                ),
            )
        )
    return findings


def check(
    state: dict[str, object],
    *,
    questions: dict[str, object] | None = None,
    snapshot: dict[str, object] | None = None,
    subject: str = "state",
) -> Report:
    """Run every rule this module knows against one state."""

    report = Report(subject=subject)
    report.findings.extend(check_reduction(state))
    report.findings.extend(check_evidence_statuses(state))
    report.findings.extend(check_dependency_closure(state))
    report.findings.extend(check_truncation(state, snapshot))
    report.findings.extend(check_candidate_provenance(state))
    if questions is None:
        report.findings.append(
            Finding(
                rule="R1_question_fields_present",
                verdict=VERDICT_WARN,
                subject="questions",
                detail="no question file was supplied, so the fields the questions name are unchecked",
            )
        )
    else:
        report.findings.extend(check_question_fields(state, questions))
    return report


def _read_json(path: pathlib.Path) -> dict[str, object]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"'{path}' does not hold a JSON object")
    return payload


def _pair_for(
    state_path: pathlib.Path, root: pathlib.Path | None
) -> tuple[pathlib.Path | None, pathlib.Path | None]:
    """The questions and snapshot files that belong to a state file, when they are there.

    A slice is named ``<run>-p1``, and only its state and questions are written per slice, so
    the questions file is looked up by the same stem - in the archive's own ``questions/``
    directory, which is a sibling of ``states/`` and not of the file itself. The snapshot belongs
    to the whole run, so a slice falls back to its run's snapshot.
    """

    stem = state_path.name[: -len(".state.json")]
    searched = [state_path.with_name(f"{stem}.questions.json")]
    if root is not None:
        searched.insert(0, root / "questions" / f"{stem}.questions.json")
    questions = next((path for path in searched if path.is_file()), None)

    if root is None:
        return questions, None
    run_id = stem.split("-p")[0] if "-p" in stem else stem
    snapshot = root / "logs" / f"{run_id}.snapshot.json"
    return questions, snapshot if snapshot.is_file() else None


def render(report: Report) -> str:
    """A one-screen table: one line per finding, worst first.

    ASCII only, including the separator. This is a command-line tool that may be run from a
    console whose code page cannot represent a middle dot, and a checker that dies on its own
    output is worse than one that prints plainer text.
    """

    order = {VERDICT_FAIL: 0, VERDICT_WARN: 1, VERDICT_PASS: 2}
    lines = [f"{report.subject}: {report.verdict}"]
    for finding in sorted(report.findings, key=lambda item: order[item.verdict]):
        lines.append(f"  [{finding.verdict}] {finding.rule} | {finding.subject} | {finding.detail}")
    counted = report.counted()
    lines.append(
        f"  {counted[VERDICT_PASS]} pass, {counted[VERDICT_WARN]} unable to verify, "
        f"{counted[VERDICT_FAIL]} violated"
    )
    return "\n".join(lines)


def unwrap(payload: dict[str, object]) -> dict[str, object]:
    """Reduce whatever the caller piped in to the payload holding the state.

    Three shapes reach this function and all three are legitimate: the payload a tool returns
    (``state`` and ``questions`` at the top level), the worker's own envelope
    (``{"id":…, "ok":…, "value": {…payload…}}``), and a bare state. Unwrapping the envelope
    narrows to objects that really have ``value`` and ``ok``, so a state that happens to carry a
    key called ``value`` is not mistaken for one.

    An envelope reporting failure is refused rather than judged: its keys are the error's, not a
    state's, and reporting "no spectrum block" for it would blame the wrong file.
    """

    if payload.get("ok") is False and "error" in payload:
        raise ValueError(f"the worker reported an error instead of a state: {payload['error']}")
    value = payload.get("value")
    if isinstance(value, dict) and "ok" in payload:
        return value
    return payload


def main(argv: list[str] | None = None) -> int:
    """Check state files, or every state in an archive root. Exit 1 when anything is violated."""

    parser = argparse.ArgumentParser(
        prog="python -m gate_core.boundary",
        description=(
            "Check the boundary discipline of a gate state: what each reading rests on, and "
            "whether the state says so. Reports 'unable to verify' separately from 'violated'."
        ),
    )
    parser.add_argument(
        "paths",
        nargs="*",
        help="state JSON files, or archive roots holding states/",
    )
    parser.add_argument(
        "--stdin",
        action="store_true",
        help=(
            "read one JSON object from stdin: either a tool payload (its state and questions are "
            "used) or a state on its own. This is how a `verdict_preview` preview is checked, since "
            "the preview deliberately writes no files."
        ),
    )
    parser.add_argument("--json", action="store_true", help="emit JSON instead of a table")
    parser.add_argument("--quiet", action="store_true", help="print only the summary line")
    args = parser.parse_args(argv)

    if not args.paths and not args.stdin:
        parser.error("give at least one path, or --stdin")

    reports: list[Report] = []

    if args.stdin:
        try:
            payload = json.load(sys.stdin)
        except json.JSONDecodeError as error:
            print(f"stdin: {error}", file=sys.stderr)
            return 2
        if not isinstance(payload, dict):
            print("stdin: the input is not a JSON object", file=sys.stderr)
            return 2
        try:
            payload = unwrap(payload)
        except ValueError as error:
            print(f"stdin: {error}", file=sys.stderr)
            return 2
        # A tool payload nests the two; a bare state does not. Both are accepted, because the
        # caller should not have to reshape what the tool just handed them.
        state = payload.get("state", payload)
        questions = payload.get("questions")
        reports.append(
            check(
                state if isinstance(state, dict) else {},
                questions=questions if isinstance(questions, dict) else None,
                subject="stdin",
            )
        )
    for raw in args.paths:
        path = pathlib.Path(raw)
        if not path.exists():
            # A typo must read as a typo, not as a traceback: the caller cannot tell a checker
            # that crashed from a state that is broken.
            print(f"'{path}' does not exist", file=sys.stderr)
            return 2
        try:
            if path.is_dir():
                root = path
                state_paths = sorted((root / "states").glob("*.state.json"))
                if not state_paths:
                    print(f"'{root}' holds no states/*.state.json", file=sys.stderr)
                    return 2
                for state_path in state_paths:
                    questions_path, snapshot_path = _pair_for(state_path, root)
                    reports.append(
                        check(
                            _read_json(state_path),
                            questions=_read_json(questions_path) if questions_path else None,
                            snapshot=_read_json(snapshot_path) if snapshot_path else None,
                            subject=state_path.name,
                        )
                    )
                continue
            archive_root = path.parent.parent if path.parent.name == "states" else None
            questions_path, snapshot_path = _pair_for(path, archive_root)
            reports.append(
                check(
                    _read_json(path),
                    questions=_read_json(questions_path) if questions_path else None,
                    snapshot=_read_json(snapshot_path) if snapshot_path else None,
                    subject=path.name,
                )
            )
        except (OSError, ValueError) as error:
            print(f"'{path}': {error}", file=sys.stderr)
            return 2

    if not reports:
        print("no state file was found", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps([report.as_dict() for report in reports], ensure_ascii=False, indent=2))
    else:
        if not args.quiet:
            for report in reports:
                print(render(report))
        worst = max((report.verdict for report in reports), key=lambda verdict: _SEVERITY[verdict])
        counted = {verdict: 0 for verdict in _SEVERITY}
        for report in reports:
            for verdict, number in report.counted().items():
                counted[verdict] += number
        print(
            f"{len(reports)} state(s): {worst}; {counted[VERDICT_PASS]} pass, "
            f"{counted[VERDICT_WARN]} unable to verify, {counted[VERDICT_FAIL]} violated"
        )

    return 1 if any(report.verdict == VERDICT_FAIL for report in reports) else 0


if __name__ == "__main__":
    raise SystemExit(main())
