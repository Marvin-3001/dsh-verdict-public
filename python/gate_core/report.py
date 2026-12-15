"""Rendering the readable report.

The report is rendered **from the archived result file**, not re-derived from live
objects, so what a reader sees is exactly what was stored. That matters because a result
without the settings it ran under cannot be explained, and one that cannot be explained
cannot be reproduced — which is why every run writes a parameter snapshot.

The report opens with a fixed block that constrains its reader. The reader is normally
an agent, and an agent asked to "explain these results" will otherwise upgrade a
``reject`` into a softer phrase or a low confidence into a conclusion. The block names
the fields that must survive verbatim, and it is present in every report so its absence
is a detectable defect rather than a stylistic variation.
"""

from __future__ import annotations

import pathlib
from typing import Mapping, Sequence

from . import judging, shaping

#: The block that constrains how the report may be restated. Fixed wording, fixed
#: position, and asserted by the tests: it is a contract, not a preamble.
READER_CONTRACT = """> **This report's conclusions were produced by code and by the configured judgement
> backend's model, not by whoever reads this file.**
>
> When restating the results: keep `verdict`, `confidence` and `reject_reason` verbatim.
> Do not reword them, do not merge two candidates into one statement, and do not raise
> their certainty. Say `unjudged` as "was not judged" — never as a result. Always name a
> candidate's `source` (`nist_hit` or `enumerated`) when referring to it.
> No compound identity appears in this report that was not already in the candidate set;
> do not introduce one."""

#: Columns of the verdict table, in order.
TABLE_COLUMNS = ("#", "id", "source", "label", "formula", "err ppm", "RDBE", "verdict", "conf", "reason")


def _cell(value: object) -> str:
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:g}"
    text = str(value)
    return text.replace("|", "\\|") if "|" in text else text


def _verdict_row(index: int, verdict: Mapping[str, object]) -> str:
    """One table row. Takes the archived mapping, which is what the report renders from."""

    mass_error = verdict.get("mass_error_ppm")
    rdbe_value = verdict.get("rdbe")
    confidence = verdict.get("confidence")
    status = verdict.get("status")
    outcome = verdict.get("verdict") if status == judging.STATUS_JUDGED else judging.STATUS_UNJUDGED
    if verdict.get("undetermined_verdict"):
        outcome = f"{outcome} (undetermined)"
    cells = [
        str(index),
        verdict.get("candidate_id"),
        verdict.get("source"),
        verdict.get("label"),
        verdict.get("formula"),
        None if mass_error is None else round(float(mass_error), 2),
        None if rdbe_value is None else round(float(rdbe_value), 2),
        outcome,
        None if confidence is None else round(float(confidence), 3),
        verdict.get("reject_reason"),
    ]
    return "| " + " | ".join(_cell(cell) for cell in cells) + " |"


def _as_mapping(source: object) -> dict[str, object]:
    """Accept either an archived mapping or a live result object.

    One renderer serves both, so the report a reader sees after a run is byte-for-byte
    the report they get from the archive later. Two renderers would eventually disagree.
    """

    if isinstance(source, Mapping):
        return dict(source)
    as_dict = getattr(source, "as_dict", None)
    if callable(as_dict):
        return dict(as_dict())
    raise TypeError(
        f"render_report needs an archived mapping or an object with as_dict(); got "
        f"{type(source).__name__}"
    )


def render_report(source: object, *, run_id: str, paths: Mapping[str, str]) -> str:
    """Render the markdown report from an archived result mapping or a live result."""

    archive = _as_mapping(source)
    verdicts = list(archive.get("verdicts") or [])
    snapshot = dict(archive.get("snapshot") or {})
    warnings = [str(item) for item in (archive.get("warnings") or [])]
    unjudged = list(archive.get("unjudged") or [])

    lines: list[str] = []
    lines.append(f"# 命中可信度判定报告 / candidate judgement `{run_id}`")
    lines.append("")
    lines.append(READER_CONTRACT)
    lines.append("")

    # ------------------------------------------------------------------- baseline
    # Placed before the snapshot on purpose. A judgement that agrees with its input is
    # indistinguishable, in an output, from not having judged at all; the difference between the
    # source's own ordering and the gate's conclusion is the entire value of running the gate, so
    # it is stated first rather than left to be reconstructed by comparing two files.
    lines.append("## 0. 与候选源的差异 / what the judgement changed")
    lines.append("")
    baseline = archive.get("baseline")
    if isinstance(baseline, dict):
        lines.extend(judging.describe_baseline_delta(baseline, candidate_count=len(verdicts)))
    else:
        lines.append(
            "候选源未提供顺序（枚举候选源不对其输出排名），因此没有 baseline 可比较。"
            "此处不推断一个 baseline —— 那会是又一个猜测。"
        )
    lines.append("")
    lines.append("")

    # ---------------------------------------------------------------- snapshot
    lines.append("## 1. 参数快照 / parameter snapshot")
    lines.append("")
    lines.append("| 项 | 值 |")
    lines.append("|---|---|")
    lines.append(f"| model（响应回报的版本） | {_cell(archive.get('model'))} |")
    lines.append(f"| delivery（SDK 或 HTTP） | {_cell(archive.get('delivery'))} |")
    # Keys already printed above are skipped: the snapshot carries `delivery` as well, and a table
    # that states the same fact twice under two headings reads as two different facts.
    # `provider_truncation` is rendered in section 2, where a reader meeting "the backend dropped
    # part of the prompt" must find it next to the verdicts it undermines.
    already_shown = {"delivery", "provider_truncation"}
    for key in sorted(snapshot):
        if key in already_shown:
            continue
        value = snapshot[key]
        if isinstance(value, (list, tuple)):
            value = ", ".join(str(item) for item in value) or "—"
        elif isinstance(value, dict):
            value = ", ".join(f"{k}={v}" for k, v in sorted(value.items())) or "—"
        lines.append(f"| {key} | {_cell(value)} |")
    lines.append("")

    # ------------------------------------------------------------ data quality
    lines.append("## 2. 数据质量 / data quality")
    lines.append("")
    undetermined_quality = bool(archive.get("data_quality_undetermined"))
    quality_suffix = "（undetermined：无选项过半）" if undetermined_quality else ""
    lines.append(
        f"- `data_quality` = **{_cell(archive.get('data_quality'))}**{quality_suffix}"
        f"（confidence {_cell(archive.get('data_quality_confidence'))}）"
    )
    probabilities = archive.get("data_quality_probabilities")
    if isinstance(probabilities, dict) and probabilities:
        rendered = ", ".join(
            f"{key}={value}" for key, value in sorted(probabilities.items())
        )
        lines.append(f"- probabilities 分布：{rendered}")
    if undetermined_quality:
        lines.append("")
        lines.append(
            "> 数据质量题本身**没有过半选项**：上面这个标签是平坦分布里的最大值，不代表谱图"
            "被判为足以支撑定性。下表中任何判定都不构成身份认定。"
        )
    covers = archive.get("candidate_set_covers")
    lines.append(f"- `candidate_set_covers`（候选集可能不完整？）= {_cell(covers)}")
    provider = snapshot.get("provider_truncation")
    if isinstance(provider, dict) and provider:
        lines.append("")
        lines.append(
            "> **后端声明它截断了自己的输入。** 下列请求的答案是在残缺的提示词上算出来的；"
            "对应候选已标记 `provider_truncated`，其判定不算确定判定。原始字段见 "
            "`snapshot.provider_truncation`。"
        )
        for name in sorted(provider):
            entry = provider[name]
            if isinstance(entry, dict):
                detail = ", ".join(f"{key}={_cell(value)}" for key, value in sorted(entry.items()))
            else:
                detail = _cell(entry)
            lines.append(f"> - {name}: {detail}")
    if archive.get("data_quality") == "uninformative":
        lines.append("")
        lines.append(
            "> 该谱被判为 **不足以支撑定性**。下表中任何 `carry_forward` 都不构成身份认定。"
        )
    lines.append("")

    # ---------------------------------------------------------------- verdicts
    lines.append("## 3. 判定表 / verdicts")
    lines.append("")
    if not verdicts:
        lines.append("（无候选）")
    else:
        lines.append("| " + " | ".join(TABLE_COLUMNS) + " |")
        lines.append("|" + "---|" * len(TABLE_COLUMNS))
        for index, verdict in enumerate(verdicts, start=1):
            lines.append(_verdict_row(index, verdict))
        lines.append("")
        lines.append(
            "排序规则：按 `|mass_error_ppm|` 升序；**不是**按 confidence。confidence 只作并列时的次级依据，"
            "因为它是模型对自己判断的确定程度，不是候选为真的概率。"
        )
        lines.append("")
        lines.append("逐条证据（已算好的数字，非模型计算）：")
        lines.append("")
        for index, verdict in enumerate(verdicts, start=1):
            mass = verdict.get("mass_error_acceptable")
            isotope = verdict.get("isotope_consistent")
            notes = verdict.get("notes") or []
            error = verdict.get("error")
            lines.append(f"- **{index}. {_cell(verdict.get('candidate_id'))}** `{_cell(verdict.get('label'))}`")
            if mass is not None:
                lines.append(f"  - `mass_error_acceptable` = {_cell(mass)}")
            if isotope is not None:
                lines.append(f"  - `isotope_consistent` = {_cell(isotope)}")
            if error:
                lines.append(
                    f"  - 未判定原因：`{_cell(error.get('code'))}` — {_cell(error.get('message'))}"
                )
            for note in notes:
                lines.append(f"  - 备注：{note}")
        lines.append("")

    # ------------------------------------------------------- reason histogram
    distribution = archive.get("reject_reason_distribution")
    if not isinstance(distribution, dict) or not distribution:
        # An archive written before this field was stored still carries every reason in its
        # verdicts, so it is derived rather than defaulted to "no rejections". Reporting a run
        # in which every candidate was rejected as having none is the one reading of §4 that is
        # certainly wrong, and it is what an empty field used to mean.
        distribution = judging.reject_reason_distribution(verdicts)
    lines.append("## 4. 拒绝理由分布 / reject reasons")
    lines.append("")
    if isinstance(distribution, dict) and distribution:
        lines.append("| reject_reason | 数量 |")
        lines.append("|---|---|")
        for reason, count in sorted(distribution.items()):
            lines.append(f"| {_cell(reason)} | {_cell(count)} |")
        lines.append("")
        model_rejected = int(distribution.get(judging.REASON_MODEL_REJECTED, 0))
        numeric = int(distribution.get(judging.REASON_MASS_OUT_OF_TOLERANCE, 0)) + int(
            distribution.get(judging.REASON_ISOTOPE_PATTERN_MISMATCH, 0)
        )
        if model_rejected > numeric:
            lines.append(
                "> 注意：`model_rejected`（既非质量也非同位素理由）多于数字理由。这说明判定"
                "没有落在已算好的数字上，本插件的判定层在此数据上不值得采信：此时的 "
                "`confidence` 反映的是模型对自己的判断有多确定，不是化学证据。"
            )
            lines.append("")
    else:
        lines.append("（本run没有拒绝项）")
        lines.append("")

    # ----------------------------------------------------------------- unjudged
    lines.append("## 5. 未判定项 / unjudged")
    lines.append("")
    if unjudged:
        for item in unjudged:
            lines.append(f"- `{_cell(item.get('code'))}` — {_cell(item.get('message'))}")
        lines.append("")
        lines.append(
            "> 这些项**没有被判定**。它们不是「不通过」，也不构成任何结论；不要用其他信息替它们下结论。"
        )
    else:
        lines.append("（无）")
    lines.append("")

    # ----------------------------------------------------------------- warnings
    # The heading is emitted whether or not there is anything under it. Section numbers are the
    # most stable anchor a reader (usually an agent) has for a report that is always meant to have
    # these seven parts, and a number that depends on the data is not an anchor. §4 and §5 print
    # "（无）" for the same reason.
    lines.append("## 6. 警告 / warnings")
    lines.append("")
    if warnings:
        for warning in warnings:
            lines.append(f"- {warning}")
    else:
        lines.append("（无）")
    lines.append("")

    # ------------------------------------------------------------------- paths
    lines.append("## 7. 产物 / artifacts")
    lines.append("")
    lines.append("| 产物 | 路径 |")
    lines.append("|---|---|")
    for name in sorted(paths):
        lines.append(f"| {name} | `{paths[name]}` |")
    lines.append("")
    return "\n".join(lines)


def render_from_file(
    archive_path: pathlib.Path, *, run_id: str, paths: Mapping[str, str]
) -> str:
    """Render a report from a previously written archive file."""

    return render_report(judging.read_archive(archive_path), run_id=run_id, paths=paths)


def render_summary(result: judging.GateResult, *, limit: int = 5) -> str:
    """One line for the tool layer, plus the table head.

    Bounded on purpose: the complete table and the full evidence are on disk, and only a
    summary is rendered into the conversation.
    """

    lines: list[str] = []
    judged = result.judged
    if not judged:
        lines.append(
            f"verdict: no candidate was judged ({len(result.verdicts)} candidate(s) marked unjudged)"
        )
    else:
        carried = result.carried_forward
        lines.append(
            f"verdict: {len(judged)} candidate(s) judged, {len(carried)} carried forward"
            + (
                f"; top: {carried[0].label} ({carried[0].source})"
                if carried
                else "; nothing carried forward"
            )
        )
    if result.data_quality is not None:
        lines.append(
            f"data quality: {result.data_quality}"
            + (" (unusable for identification)" if not result.usable_for_identification else "")
        )
    if result.candidate_set_covers is not None and result.candidate_set_covers >= judging.NOUL_YES_THRESHOLD:
        lines.append("candidate set may be incomplete — no verdict here is an identification")

    baseline = result.baseline
    if isinstance(baseline, dict):
        lines.append("")
        lines.extend(judging.describe_baseline_delta(baseline, candidate_count=len(result.verdicts)))

    lines.append("")
    header = "| " + " | ".join(TABLE_COLUMNS[:8]) + " |"
    lines.append(header)
    lines.append("|" + "---|" * 8)
    for index, verdict in enumerate(result.verdicts[:limit], start=1):
        cells = [
            str(index),
            verdict.candidate_id,
            verdict.source,
            verdict.label,
            verdict.formula,
            None if verdict.mass_error_ppm is None else round(verdict.mass_error_ppm, 2),
            None if verdict.rdbe is None else round(verdict.rdbe, 2),
            verdict.verdict if verdict.status == judging.STATUS_JUDGED else judging.STATUS_UNJUDGED,
        ]
        lines.append("| " + " | ".join(_cell(cell) for cell in cells) + " |")
    if len(result.verdicts) > limit:
        lines.append(f"... {len(result.verdicts) - limit} more row(s) in the report")
    return "\n".join(lines)


def summarize_conclusions(result: judging.GateResult) -> Sequence[str]:
    """Short statements a reader may quote, with the fields they must keep verbatim."""

    statements: list[str] = []
    for verdict in result.verdicts:
        if verdict.status != judging.STATUS_JUDGED:
            statements.append(
                f"{verdict.candidate_id} ({verdict.source}) was not judged: "
                f"{(verdict.error or {}).get('code', 'unknown')}"
            )
            continue
        statements.append(
            f"{verdict.candidate_id} ({verdict.source}) verdict={verdict.verdict} "
            f"confidence={verdict.confidence} reject_reason={verdict.reject_reason}"
        )
    return statements
