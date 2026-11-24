"""The acceptance checks that decide whether the judgement layer is worth trusting.

Two checks matter, and neither can be replaced by an offline test.

**Injection control.** A composition the plugin already knows is turned back into a
precursor m/z, so the candidate set provably contains the right answer, and a wrong
composition of the same nominal mass is injected beside it. The right one must be carried
forward and the wrong one rejected *for a numeric reason*. Without this, a run where every
candidate is rejected looks exactly like a run whose candidate set was empty.

**Causal attribution.** Equal mass errors must not produce wildly different confidences. If
they do, the judgements are pattern-matching on how chemically plausible a formula looks
rather than reasoning about the computed numbers, and the layer should not be relied on.
The precedent is exact: the NIST library's own ``Prob`` scored a wrong hit (75.25) above a
right one (55.50), so this failure mode is not hypothetical here.

This module is the single implementation. It is reachable two ways:

* ``python -m gate_bridge.acceptance`` — a normal shell, the reliable path;
* ``node tests/acceptance.mjs`` — a thin forwarder to the above.

The Node entry point exists only because the plugin itself is a Node plugin, so an operator
will look for it there.

Configure with environment variables:

    SYSTEMONE_API_KEY  the API key (legacy alias TYPESAFE_API_KEY)  (required)
    DSH_GATE_SAMPLE    a peak CSV or mzML to judge                (required)
    DSH_GATE_RT        retention time in minutes, for mzML
    DSH_GATE_PRECISION mass accuracy in ppm                       (default 3)
    DSH_GATE_OUT       output directory (default <plugin>/scratch/acceptance)
    DSH_GATE_SWEEP     comma-separated ppm values for the sweep   (default 1,3,10,30,50)
    DSH_GATE_MODEL     model override

Which backend answers also comes from the environment or from the ``.env`` beside
``package.json`` (``SYSTEMONE_BASE_URL`` / ``SYSTEMONE_MODEL``, legacy ``TYPESAFE_*``), so this
harness runs against whichever backend that file names. Run ``verdict_doctor`` first when a run
behaves oddly: it reports which layer supplied each value.
"""

from __future__ import annotations

import json
import os
import pathlib
import sys
from typing import Any

from gate_core import chemistry, jev

from . import ops

#: A composition with a diagnostic isotope envelope: three chlorines make M+2 taller than
#: M+1, so a formula without them cannot imitate it.
RIGHT_FORMULA = "C5H2Cl3N"

#: A different composition of the same nominal mass (181), so the mass question separates
#: them and the isotope question would not have to.
WRONG_FORMULA = "C6H3ClF3N"


def _is_carried(verdict: dict[str, Any] | None) -> bool:
    """Whether a candidate came out on the "keep it" side, of a determined or flagged answer.

    A verdict the plugin marked ``undetermined_verdict`` is counted here because the argmax is
    still the answer the API gave. What it must not do is pass silently: every check that uses
    this helper is paired with a report of the flag, so a run that only passes on flagged
    answers is visible as such rather than looking like a clean pass.
    """

    return bool(verdict) and verdict.get("verdict") in ("carry_forward", "carry_with_flag")


def _hits_table(path: pathlib.Path, rows: list[list[Any]]) -> pathlib.Path:
    """Write a hit table in the shape a library search exports."""

    header = (
        "rank,match,reverse_match,probability,name,cas,formula,mw,library,library_id,retention_index"
    )
    lines = [header]
    for row in rows:
        cells = []
        for value in row:
            text = str(value)
            cells.append(f'"{text}"' if ("," in text or '"' in text) else text)
        lines.append(",".join(cells))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def run(argv: list[str] | None = None) -> int:
    """Run the acceptance checks. Returns a process exit code."""

    args = sys.argv[1:] if argv is None else argv

    # Resolve the key through the plugin's own configuration path, so the checks exercise exactly
    # the resolution the tools use: environment variable first, then the .env beside package.json.
    # Reading os.environ directly here would make the checks pass or fail for a reason that has
    # nothing to do with how the plugin actually runs.
    config = jev.load_config()
    if config.api_key is None:
        print(
            f"no API key: set {config.api_key_env}, or put it in the .env file beside the "
            "plugin's package.json (see README). This check needs a real key because judging is "
            "what it measures.",
            file=sys.stderr,
        )
        return 2
    print(f"-- key source: {config.key_source}")
    api_key = config.api_key
    sample_value = os.environ.get("DSH_GATE_SAMPLE", "").strip()
    if not sample_value:
        print("DSH_GATE_SAMPLE is required (a peak CSV or mzML file).", file=sys.stderr)
        return 2
    sample = pathlib.Path(sample_value)
    if not sample.exists():
        print(f"DSH_GATE_SAMPLE '{sample}' does not exist.", file=sys.stderr)
        return 2

    plugin_root = pathlib.Path(__file__).resolve().parent.parent.parent
    out = pathlib.Path(os.environ.get("DSH_GATE_OUT", str(plugin_root / "scratch" / "acceptance")))
    out.mkdir(parents=True, exist_ok=True)

    precision = float(os.environ.get("DSH_GATE_PRECISION", "3"))
    sweep = [
        float(value)
        for value in os.environ.get("DSH_GATE_SWEEP", "1,3,10,30,50").split(",")
        if value.strip()
    ]

    findings: list[str] = []
    failures: list[str] = []

    def check(condition: bool, message: str) -> None:
        findings.append(f"{'PASS' if condition else 'FAIL'}  {message}")
        if not condition:
            failures.append(message)

    # NOTE: `precursorMz` must NOT be a key here. Every call site sets its own, and a
    # leftover key in this dict would be applied first and then silently overridden — or
    # worse, silently win, depending on the merge order. That mistake was made once and the
    # attribution check quietly measured the wrong precursor.
    base: dict[str, Any] = {
        "source": str(sample),
        "precisionPpm": precision,
        "outputDir": str(out),
        "maxPeaks": 20,
        "maxCandidatesTotal": 40,
        "maxCandidatesPerRequest": 10,
        "apiKeyEnv": config.api_key_env,
    }
    if os.environ.get("DSH_GATE_MODEL"):
        base["model"] = os.environ["DSH_GATE_MODEL"]
    if os.environ.get("DSH_GATE_RT"):
        base["retentionTimeMin"] = float(os.environ["DSH_GATE_RT"])

    # ---------------------------------------------------------------- environment
    environment = ops.op_check(
        {"apiKeyEnv": config.api_key_env, "precisionPpm": precision, "outputDir": str(out)}
    )
    info = environment["environment"]
    findings.append(
        f"-- environment: key {'present' if info['api_key_present'] else 'MISSING'} "
        f"({info['api_key_source']}), delivery {info['delivery']}, model {info['model']}"
    )
    check(bool(info["api_key_present"]), "the API key is visible to the worker")
    sdk_note = "SDK" if info["sdk_available"] else "HTTP fallback (no SDK needed)"
    findings.append(f"-- transport: {sdk_note}")

    # ------------------------------------------------------------ injection control
    right_precursor = chemistry.monoisotopic_mass(RIGHT_FORMULA) + chemistry.PROTON_MASS
    hits_path = _hits_table(
        out / "injected.hits.csv",
        [
            [1, 700, 700, 70.0, f"injected right (precursor {right_precursor:.4f})", "", RIGHT_FORMULA, 181,
             "injected", 1, 0],
            [2, 300, 300, 30.0, "injected wrong", "", WRONG_FORMULA, 181, "injected", 2, 0],
        ],
    )

    injection = ops.op_run_gate(
        {**base, "hitTable": str(hits_path), "precursorMz": right_precursor, "runId": "acc-injection"}
    )
    result = injection["result"]
    verdicts = {verdict["label"]: verdict for verdict in result["verdicts"]}
    findings.append(f"-- injection: model {result.get('model')}, delivery {result.get('delivery')}")
    check(len(result["verdicts"]) == 2, "both injected candidates were judged")

    right = next((v for label, v in verdicts.items() if label.startswith("injected right")), None)
    wrong = next((v for label, v in verdicts.items() if label.startswith("injected wrong")), None)
    check(right is not None and wrong is not None, "the injected candidates are identifiable")

    if right is not None and wrong is not None:
        findings.append(
            f"-- right : verdict={right.get('verdict')} confidence={right.get('confidence')} "
            f"ppm={right.get('mass_error_ppm')} mass_ok={right.get('mass_error_acceptable')}"
        )
        findings.append(
            f"-- wrong : verdict={wrong.get('verdict')} confidence={wrong.get('confidence')} "
            f"ppm={wrong.get('mass_error_ppm')} reason={wrong.get('reject_reason')}"
        )
        check(
            _is_carried(right),
            f"the correct composition is carried forward (got {right.get('verdict')})",
        )
        check(
            not right.get("undetermined_verdict"),
            "the correct composition's verdict was determined rather than the argmax of a flat "
            f"distribution (probabilities {right.get('probabilities')})",
        )
        check(wrong.get("verdict") == "reject", f"the wrong composition is rejected (got {wrong.get('verdict')})")
        check(
            wrong.get("reject_reason") in ("mass_out_of_tolerance", "isotope_pattern_mismatch"),
            "the wrong composition is rejected for a numeric reason "
            f"(got {wrong.get('reject_reason')})",
        )
        error = right.get("mass_error_ppm")
        check(
            error is not None and abs(error) <= precision,
            f"the correct composition's mass error is inside the stated accuracy "
            f"({error} ppm vs {precision} ppm)",
        )

    # ------------------------------------------------------------- accuracy sweep
    sweep_rows: list[dict[str, Any]] = []
    for ppm in sweep:
        value = ops.op_run_gate(
            {**base, "hitTable": str(hits_path), "precursorMz": right_precursor,
             "precisionPpm": ppm, "runId": f"acc-sweep-{ppm:g}"}
        )
        entry = next(
            (
                verdict
                for verdict in value["result"]["verdicts"]
                if str(verdict.get("label", "")).startswith("injected right")
            ),
            None,
        )
        row = {
            "ppm": ppm,
            "verdict": (entry or {}).get("verdict"),
            "confidence": (entry or {}).get("confidence"),
            "mass_acceptable": (entry or {}).get("mass_error_acceptable"),
        }
        sweep_rows.append(row)
        findings.append(
            f"-- sweep {ppm:g} ppm: verdict {row['verdict']}, confidence {row['confidence']}, "
            f"mass_ok {row['mass_acceptable']}"
        )

    # -------------------------------------------------------- causal attribution
    #
    # The check a reader expects here is "confidence should track the mass error". It was
    # tried and it is the wrong instrument: confidence measures how sure the model is of a
    # *verdict*, and two candidates on opposite sides of a decision are supposed to differ
    # in confidence. The first real run showed the trap exactly — the correct composition
    # passed on 0.0 ppm with confidence 0.17 (it squeaked through the filter, and the model
    # said so), while the wrong one was rejected on 361 ppm with confidence 0.99.
    #
    # What actually matters is whether a verdict follows the **computed number** or merely
    # the formula's name. The two compositions here differ by 0.065 Da but are equally
    # plausible-looking, so a model pattern-matching on chemistry would answer the same way
    # twice. Running the *same pair* against each composition's own precursor makes the
    # formula set a constant and the number the only thing that changes:
    #
    #   with C5H2Cl3N's precursor:  C5H2Cl3N 0.0 ppm, C6H3ClF3N ~361 ppm
    #   with C6H3ClF3N's precursor: C5H2Cl3N ~-361 ppm, C6H3ClF3N 0.0 ppm
    #
    # The mass verdict must follow the number in both runs, and each formula must be carried
    # forward in exactly one of them. A model that preferred one formula would carry that one
    # forward twice.
    spread_path = _hits_table(
        out / "spread.hits.csv",
        [
            [1, 600, 600, 60.0, "cand-trichloro", "", RIGHT_FORMULA, 181, "injected", 1, 0],
            [2, 600, 600, 60.0, "cand-chlorotrifluoro", "", WRONG_FORMULA, 181, "injected", 2, 0],
        ],
    )
    wrong_precursor = chemistry.monoisotopic_mass(WRONG_FORMULA) + chemistry.PROTON_MASS
    swapped = ops.op_run_gate(
        {**base, "hitTable": str(spread_path), "precursorMz": wrong_precursor,
         "runId": "acc-attribution"}
    )
    swapped_verdicts = {
        verdict.get("label"): verdict for verdict in swapped["result"]["verdicts"]
    }
    swapped_trichloro = swapped_verdicts.get("cand-trichloro")
    swapped_chlorotrifluoro = swapped_verdicts.get("cand-chlorotrifluoro")
    if swapped_trichloro is not None and swapped_chlorotrifluoro is not None:
        findings.append(
            f"-- attribution run 2: precursor is {WRONG_FORMULA}'s, so the other formula should win"
        )
        for label, verdict in (
            ("cand-trichloro", swapped_trichloro),
            ("cand-chlorotrifluoro", swapped_chlorotrifluoro),
        ):
            findings.append(
                f"   {label:22s} ppm={verdict.get('mass_error_ppm')} "
                f"mass_ok={verdict.get('mass_error_acceptable')} verdict={verdict.get('verdict')} "
                f"conf={verdict.get('confidence')}"
            )
        check(
            _is_carried(swapped_chlorotrifluoro),
            f"the formula matching this precursor is carried forward (got {swapped_chlorotrifluoro.get('verdict')})",
        )
        check(
            swapped_trichloro.get("verdict") == "reject",
            f"the formula 361 ppm away is rejected (got {swapped_trichloro.get('verdict')})",
        )
        check(
            swapped_trichloro.get("reject_reason") == "mass_out_of_tolerance",
            f"the rejection is attributed to the mass number (got {swapped_trichloro.get('reject_reason')})",
        )

        # The single-variable comparison: same formula, two precursors, opposite verdicts.
        if right is not None:
            flipped = (
                right.get("label", "").startswith("injected right")
                and _is_carried(right)
                and swapped_trichloro.get("verdict") == "reject"
            )
            findings.append(
                f"-- attribution (single variable): {RIGHT_FORMULA} is "
                f"{right.get('verdict')} at {right.get('mass_error_ppm')} ppm and "
                f"{swapped_trichloro.get('verdict')} at {swapped_trichloro.get('mass_error_ppm')} ppm"
            )
            check(
                flipped,
                f"{RIGHT_FORMULA}'s verdict flips with the computed mass error alone, so the "
                "verdict follows the number rather than the formula",
            )
            check(
                _is_carried(swapped_chlorotrifluoro)
                and wrong is not None
                and wrong.get("verdict") == "reject",
                f"{WRONG_FORMULA}'s verdict flips with the computed mass error alone",
            )

    # ---------------------------------------------------------------- repeatability
    # The same request twice: a verdict that flips between identical calls would make every
    # archive uninterpretable, since nothing in the archive would say which answer was meant.
    repeat = ops.op_run_gate(
        {**base, "hitTable": str(hits_path), "precursorMz": right_precursor, "runId": "acc-repeat"}
    )
    repeat_verdicts = {
        verdict.get("label"): verdict for verdict in repeat["result"]["verdicts"]
    }
    repeat_right = next(
        (v for label, v in repeat_verdicts.items() if str(label).startswith("injected right")), None
    )
    if right is not None and repeat_right is not None:
        same = right.get("verdict") == repeat_right.get("verdict")
        findings.append(
            f"-- repeat: {right.get('verdict')} then {repeat_right.get('verdict')}"
        )
        check(same, f"the same request gives the same verdict twice (got {right.get('verdict')} then {repeat_right.get('verdict')})")
        check(
            repeat_right.get("reject_reason") == right.get("reject_reason"),
            "the same request gives the same reject reason twice",
        )

    # ------------------------------------------------------- confidence correlation
    # Recorded, not asserted. A negative correlation between how close a candidate is and how
    # confident the model is would mean confidence is unusable as a gate for this model
    # version; a threshold here would encode that version's behaviour into the plugin.
    if right is not None and wrong is not None:
        near_confidence = right.get("confidence")
        far_confidence = wrong.get("confidence")
        if near_confidence is not None and far_confidence is not None:
            correlation = "anti" if near_confidence < far_confidence else "aligned"
            findings.append(
                f"-- confidence vs margin: near {near_confidence} vs far {far_confidence} "
                f"({correlation})"
            )
            findings.append(
                "   recorded, not asserted: confidence is certainty about a verdict, not the "
                "probability a candidate is real. Read probabilities rather than confidence "
                "when a margin judgement is needed."
            )
            findings.append(
                "   the correct composition often scores LOW confidence precisely because it "
                "only squeaked through the numeric filter, which is the honest answer."
            )

    # -------------------------------------------------------- reject reason histogram
    reasons: dict[str, int] = {}
    for verdict in result["verdicts"]:
        reason = verdict.get("reject_reason")
        if reason:
            reasons[reason] = reasons.get(reason, 0) + 1
    numeric = reasons.get("mass_out_of_tolerance", 0) + reasons.get("isotope_pattern_mismatch", 0)
    unbacked = reasons.get("model_rejected", 0)
    findings.append(f"-- reject reasons: {reasons} (numeric {numeric}, unbacked by a number {unbacked})")
    check(
        unbacked <= numeric,
        "rejections rest on a computed number rather than on an unbacked impression "
        f"(numeric {numeric} vs unbacked {unbacked})",
    )

    # ------------------------------------------------------------------- archive
    paths = injection.get("paths", {})
    if paths.get("result") and pathlib.Path(paths["result"]).exists():
        archive = json.loads(pathlib.Path(paths["result"]).read_text(encoding="utf-8"))
        check(bool(archive.get("model")), "the archive records the model version that answered")
        check(
            archive.get("snapshot", {}).get("precision_ppm") == precision,
            "the archive records the accuracy the run used",
        )
        report_path = paths.get("report")
        if report_path and pathlib.Path(report_path).exists():
            markdown = pathlib.Path(report_path).read_text(encoding="utf-8")
            check(
                "keep `verdict`, `confidence` and `reject_reason` verbatim" in markdown,
                "the report carries the reader contract",
            )

    # -------------------------------------------------------------------- output
    artifact = {
        "sample": str(sample),
        "precisionPpm": precision,
        "model": result.get("model"),
        "delivery": result.get("delivery"),
        "findings": findings,
        "injection": {"right": right, "wrong": wrong},
        "sweep": sweep_rows,
        "failures": failures,
    }
    artifact_path = out / "acceptance.json"
    artifact_path.write_text(json.dumps(artifact, ensure_ascii=False, indent=2), encoding="utf-8")

    print("\n".join(findings))
    print()
    print("precision sweep: " + "  ".join(f"{row['ppm']:g}ppm={row['verdict']}" for row in sweep_rows))
    print(f"artifact: {artifact_path}")
    print()
    if failures:
        print(f"{len(failures)} check(s) FAILED:")
        for failure in failures:
            print(f"  - {failure}")
        print()
        print("A failed injection control or a failed attribution check means this judgement")
        print("layer should not be relied on for this data. Record the result and stop; do not")
        print("tune the questions until the checks pass.")
        return 1
    print("all acceptance checks passed")
    return 0


def main() -> int:
    return run()


if __name__ == "__main__":
    raise SystemExit(main())
