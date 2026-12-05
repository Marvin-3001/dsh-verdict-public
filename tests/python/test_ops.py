"""Tests for a run's on-disk contract and its slice bookkeeping.

These properties were in code no test touched, and none of them could fail loudly. The report
listed a ``state``/``questions`` file that nothing had ever created; its reject-reason histogram
read a field the run's own archive writer never produced; and a truncated render cut off the very
paths it told the reader to follow. A wrong path, a missing histogram and a missing pointer all
leave a run that is ``ok`` and a report that renders; only a reader who follows the path, reads
§4, or needs the archive finds out.

The judgement itself is stubbed — this file is about the files and the bookkeeping, not the model.
"""

from __future__ import annotations

import json
import pathlib
import tempfile
import unittest
from unittest import mock

from gate_bridge import ops
from gate_core import candidates as candidates_module
from gate_core import jev, shaping
from gate_core.errors import GateError
from gate_core.jev import JevAnswer, JevResponse

PEAKS = "mz,intensity\n79.0548,100.0\n51.0,20.0\n39.0,5.0\n"

#: Long names on purpose: a real hit table carries library names of this shape, and the render
#: cap under test is measured in characters.
HIT_ROW = (
    "{rank},900,900,90.0,Chlorinated testane number {rank}  [M+H]+  HCD  35%  P=79,"
    "1234-56-7,C6H{rank}Cl2,78,mainlib,{rank},1000\n"
)


def hits_table(count: int) -> str:
    header = (
        "rank,match,reverse_match,probability,name,cas,formula,mw,library,library_id,"
        "retention_index\n"
    )
    return header + "".join(HIT_ROW.format(rank=rank) for rank in range(1, count + 1))


def answers_for(questions: dict) -> dict[str, JevAnswer]:
    """Answer whatever was asked, so a fixture cannot drift from the request shape."""

    answers: dict[str, JevAnswer] = {}
    for question_id, question in questions.items():
        if question.get("type") == "choice":
            answers[question_id] = JevAnswer(
                question_id=question_id,
                type="choice",
                choice="informative",
                confidence=0.9,
                probabilities={"informative": 0.9},
            )
            continue
        answers[question_id] = JevAnswer(
            question_id=question_id,
            type="noul",
            # A decided rejection, on the computed mass error: the reason the report has to be
            # able to count.
            noul=0.9 if question_id.startswith("should_reject__") else 0.05,
        )
    return answers


def answering_judge(state: object, questions: dict, config: object) -> JevResponse:
    return JevResponse(
        model="jev-test",
        answers=answers_for(questions),
        usage={"input_tokens": 1},
        delivery="http",
        raw={"model": "jev-test"},
    )


class WarningsAboutTheIon(unittest.TestCase):
    """The model-facing sentence must say which ion the mass errors were computed against.

    The state and the snapshot carry `assumed_adduct`, but the warning is what the archived
    report quotes, and "candidate(s) were enumerated within 5 ppm" does not say what the 5 ppm
    is relative to. A reader comparing it against a sodiated acquisition would be comparing two
    different numbers under one name.
    """

    def shape(self, **overrides) -> dict:
        with tempfile.TemporaryDirectory() as raw_directory:
            spectrum_path = pathlib.Path(raw_directory) / "peaks.csv"
            spectrum_path.write_text(PEAKS, encoding="utf-8")
            arguments = {
                "source": str(spectrum_path),
                "precursorMz": 195.0885,
                "precisionPpm": 5.0,
                **overrides,
            }
            return ops.op_shape(arguments)

    def test_an_enumeration_warning_names_the_adduct(self) -> None:
        result = self.shape(adduct="[M+Na]+")
        joined = " ".join(result["warnings"])
        self.assertIn("[M+Na]+", joined)
        self.assertIn("Mass errors are computed against", joined)

    def test_a_hit_table_warning_names_the_adduct(self) -> None:
        with tempfile.TemporaryDirectory() as raw_directory:
            spectrum_path = pathlib.Path(raw_directory) / "peaks.csv"
            spectrum_path.write_text(PEAKS, encoding="utf-8")
            hits_path = pathlib.Path(raw_directory) / "hits.csv"
            hits_path.write_text(hits_table(1), encoding="utf-8")
            result = ops.op_shape(
                {
                    "source": str(spectrum_path),
                    "hitTable": str(hits_path),
                    "precursorMz": 79.0548,
                    "adduct": "[M+K]+",
                    "precisionPpm": 3.0,
                }
            )
        joined = " ".join(result["warnings"])
        self.assertIn("came from the NIST hit table", joined)
        self.assertIn("[M+K]+", joined)


class EnumeratedArchive(unittest.TestCase):
    """An enumerated run must archive what it searched, not only what survived."""

    def run_gate(self, directory: pathlib.Path) -> dict:
        spectrum_path = directory / "peaks.csv"
        spectrum_path.write_text(PEAKS, encoding="utf-8")
        config = jev.JevConfig(model="jev-test")
        # The settings file beside the plugin is *not* read here: a unit test that inherited the
        # developer's `.env` (a different `MAX_CANDIDATES_PER_REQUEST`, say) would assert against
        # whatever that file happens to hold, and pass or fail for a reason unrelated to the code.
        with mock.patch.object(
            ops.jev, "load_env_file", return_value=({}, pathlib.Path("test.env"))
        ), mock.patch.object(ops.jev, "load_config", return_value=config), mock.patch.object(
            ops.jev, "judge", side_effect=answering_judge
        ):
            return ops.op_run_gate(
                {
                    "source": str(spectrum_path),
                    "precursorMz": 195.0885,
                    "precisionPpm": 5.0,
                    "outputDir": str(directory),
                }
            )

    def test_the_state_and_the_snapshot_both_record_the_derivation(self) -> None:
        with tempfile.TemporaryDirectory() as raw_directory:
            result = self.run_gate(pathlib.Path(raw_directory))
            state = json.loads(
                pathlib.Path(result["paths"]["state_p1"]).read_text(encoding="utf-8")
            )
            # 13 candidates, ten per request, so each state is a slice and the derivation must
            # describe the whole source rather than the slice in front of the reader.
            self.assertEqual(len(state["candidate_set"]), 10)
            derivation = state["candidate_set_derivation"]
            self.assertEqual(derivation["compositions_within_window"], 108)
            self.assertEqual(derivation["candidates_from_source"], 13)
            self.assertEqual(
                derivation["excluded"],
                {"rdbe_outside_window": 51, "rdbe_not_defined": 44},
            )
            self.assertIn("C1-60", derivation["element_bounds"])

            second = json.loads(
                pathlib.Path(result["paths"]["state_p2"]).read_text(encoding="utf-8")
            )
            self.assertEqual(len(second["candidate_set"]), 3)
            self.assertEqual(second["candidate_set_derivation"], derivation)

            snapshot = json.loads(
                pathlib.Path(result["paths"]["snapshot"]).read_text(encoding="utf-8")
            )
            self.assertEqual(snapshot["candidate_count"], 13)
            self.assertEqual(snapshot["enumeration"]["compositions_in_window"], 108)
            self.assertEqual(snapshot["enumeration"]["dropped_by_rdbe_window"], 51)
            self.assertEqual(snapshot["enumeration"]["candidates_from_source"], 13)
            self.assertIn("combinations_visited", snapshot["enumeration"])
            # A5: the visit count is a fact about the walk order, so the order is recorded
            # beside it — otherwise two archives of the same input cannot be compared.
            self.assertTrue(snapshot["enumeration"]["element_order"].startswith("I,"))

    def test_the_archived_warning_says_what_the_set_is(self) -> None:
        """`13 within 5 ppm` reads as `13 compositions exist`. The report must not say that."""

        with tempfile.TemporaryDirectory() as raw_directory:
            result = self.run_gate(pathlib.Path(raw_directory))
            markdown = pathlib.Path(result["paths"]["report"]).read_text(encoding="utf-8")
            self.assertIn("13 of 108 composition(s)", markdown)
            self.assertIn("RDBE", markdown)


class RunArtifacts(unittest.TestCase):
    def run_gate(
        self,
        directory: pathlib.Path,
        *,
        candidates: int = 1,
        per_request: int = 10,
        judge: object = answering_judge,
    ) -> dict:
        spectrum_path = directory / "peaks.csv"
        spectrum_path.write_text(PEAKS, encoding="utf-8")
        hits_path = directory / "hits.csv"
        hits_path.write_text(hits_table(candidates), encoding="utf-8")

        config = jev.JevConfig(model="jev-test")
        with mock.patch.object(ops.jev, "load_config", return_value=config), mock.patch.object(
            ops.jev, "judge", side_effect=judge
        ):
            return ops.op_run_gate(
                {
                    "source": str(spectrum_path),
                    "hitTable": str(hits_path),
                    "precursorMz": 79.0548,
                    "adduct": "[M+H]+",
                    "precisionPpm": 3.0,
                    "outputDir": str(directory),
                    "maxCandidatesPerRequest": per_request,
                }
            )

    def test_every_reported_path_is_a_file_that_exists(self) -> None:
        with tempfile.TemporaryDirectory() as raw_directory:
            result = self.run_gate(pathlib.Path(raw_directory))
            paths = result["paths"]
            self.assertTrue(paths, "a run with an output directory must report what it wrote")
            for name, value in paths.items():
                self.assertTrue(pathlib.Path(value).is_file(), f"{name} -> {value}")
            # `state` and `questions` are written once per slice, so they are named by slice.
            self.assertIn("state_p1", paths)
            self.assertIn("questions_p1", paths)
            for bare_name in ("state", "questions"):
                self.assertNotIn(bare_name, paths)

    def test_the_paths_in_the_report_are_the_paths_that_were_returned(self) -> None:
        with tempfile.TemporaryDirectory() as raw_directory:
            result = self.run_gate(pathlib.Path(raw_directory))
            markdown = pathlib.Path(result["paths"]["report"]).read_text(encoding="utf-8")
            for name, value in result["paths"].items():
                self.assertIn(value, markdown, f"§7 does not list {name}")

    def test_the_artifact_paths_survive_the_render_cap(self) -> None:
        """`paths` must be ordered early enough to survive `MAX_RENDER_CHARS` (7000).

        The tool layer truncates the payload's *tail* and then tells the reader to follow the
        paths inside it. At the default pack size of ten candidates this payload is well over the
        cap; with `paths` ordered after `result` it sat at character 10163 and was cut off, so the
        notice pointed at a field that was no longer there.
        """

        with tempfile.TemporaryDirectory() as raw_directory:
            result = self.run_gate(pathlib.Path(raw_directory), candidates=10)
            payload = json.dumps(result, ensure_ascii=False, indent=2)
            self.assertGreater(len(payload), 7000, "this fixture must exceed the render cap")
            self.assertLess(
                payload.index('"paths"'),
                7000,
                "the truncation would cut off the paths the notice points at",
            )

    def test_the_report_counts_the_rejections_it_recorded(self) -> None:
        with tempfile.TemporaryDirectory() as raw_directory:
            result = self.run_gate(pathlib.Path(raw_directory))
            distribution = result["result"]["reject_reason_distribution"]
            self.assertTrue(distribution, "the stub rejects every candidate on the mass error")
            markdown = pathlib.Path(result["paths"]["report"]).read_text(encoding="utf-8")
            self.assertNotIn("（本run没有拒绝项）", markdown)
            for reason in distribution:
                self.assertIn(reason, markdown)

    def test_the_isotope_warning_names_both_causes_and_the_anchor_counts(self) -> None:
        """The warning is what the archived report quotes, so it must not name one cause.

        A share of the base peak cannot say whether the anchor sat near the detector's ceiling;
        the raw counts are the fact a reader compares against the instrument's own range. Both
        causes are named because a peak list cannot choose between them, and choosing one was
        how a saturated MS1 scan came to be explained as a product-ion scan.
        """

        with tempfile.TemporaryDirectory() as raw_directory:
            result = self.run_gate(pathlib.Path(raw_directory))
            warning = next(
                item for item in result["warnings"] if "M+1 and M+2 intensities" in item
            )
            self.assertIn("fragment", warning)
            self.assertIn("saturation", warning)
            self.assertIn("counts", warning)

            state = json.loads(
                pathlib.Path(result["paths"]["state_p1"]).read_text(encoding="utf-8")
            )
            isotope = state["spectrum"][shaping.EVIDENCE_DEPENDENCIES_KEY]["isotope"]
            self.assertAlmostEqual(isotope["anchor_intensity_counts"], 100.0, places=3)

    def test_the_report_repeats_the_two_cause_warning(self) -> None:
        with tempfile.TemporaryDirectory() as raw_directory:
            result = self.run_gate(pathlib.Path(raw_directory))
            markdown = pathlib.Path(result["paths"]["report"]).read_text(encoding="utf-8")
            self.assertIn("saturation", markdown)
            self.assertIn("linear range", markdown)

    def test_one_failed_request_is_reported_as_unjudged_and_counted(self) -> None:
        """A failure to judge is a result, not an exception — and every failure is recorded."""

        def failing_judge(state: object, questions: dict, config: object) -> JevResponse:
            raise GateError("TIMEOUT", "the API did not answer")

        with tempfile.TemporaryDirectory() as raw_directory:
            result = self.run_gate(
                pathlib.Path(raw_directory), candidates=5, per_request=2, judge=failing_judge
            )
            self.assertTrue(result["ok"], "a run that could not judge is still a completed run")
            verdicts = result["result"]["verdicts"]
            self.assertEqual(len(verdicts), 5)
            for verdict in verdicts:
                self.assertEqual(verdict["status"], "unjudged")
                self.assertNotIn("verdict", verdict)

            joined = " | ".join(result["warnings"])
            self.assertIn("3 of 3 request(s) failed", joined)
            # Every failure, not just the one whose error was recorded.
            self.assertIn("request 2 also failed: TIMEOUT", joined)
            self.assertIn("request 3 also failed: TIMEOUT", joined)


class SlicePairing(unittest.TestCase):
    """A response is bound to the group it answered, never matched to one by position."""

    def test_a_gap_in_the_responses_cannot_shift_verdicts_onto_other_candidates(self) -> None:
        with tempfile.TemporaryDirectory() as raw_directory:
            directory = pathlib.Path(raw_directory)
            spectrum_path = directory / "peaks.csv"
            spectrum_path.write_text(PEAKS, encoding="utf-8")
            hits_path = directory / "hits.csv"
            hits_path.write_text(hits_table(5), encoding="utf-8")

            found = candidates_module.load_nist_hits(
                hits_path, precursor_mz=79.0548, adduct="[M+H]+"
            )
            slices = shaping.split_candidates(found, 2)
            self.assertEqual([len(group) for group in slices], [2, 2, 1])

            loaded = ops._load_spectrum({"source": str(spectrum_path)})
            evidence = loaded.evidence_availability(precision_ppm=3.0, precursor_mz=79.0548)

            # Slice 1 "failed": it simply has no entry, and the two survivors must still be
            # attributed to their own candidates.
            answered = []
            for group in slices[1:]:
                request = shaping.build_request(
                    peaks=loaded.peaks,
                    candidates=group,
                    spectrum_facts=loaded.facts(evidence),
                    precision_ppm=3.0,
                    adduct_hypotheses=[],
                    max_peaks=20,
                )
                response = JevResponse(
                    model="jev-test",
                    answers=answers_for(request.questions),
                    usage={"input_tokens": 1},
                    delivery="http",
                    raw={"model": "jev-test"},
                )
                answered.append((group, response))

            per_slice = ops._collect_per_slice(
                answered, loaded, 3.0, 20, evidence, shaping.EvidenceAnchor(precursor_mz=79.0548)
            )
            self.assertEqual(
                [[verdict.candidate_id for verdict in group] for group in per_slice],
                [[candidate.candidate_id for candidate in group] for group in slices[1:]],
            )
            collected = [verdict.candidate_id for group in per_slice for verdict in group]
            for candidate in slices[0]:
                self.assertNotIn(candidate.candidate_id, collected)


class ReadArchive(unittest.TestCase):
    def run_gate(self, directory: pathlib.Path) -> dict:
        spectrum_path = directory / "peaks.csv"
        spectrum_path.write_text(PEAKS, encoding="utf-8")
        hits_path = directory / "hits.csv"
        hits_path.write_text(hits_table(2), encoding="utf-8")
        config = jev.JevConfig(model="jev-test")
        with mock.patch.object(ops.jev, "load_config", return_value=config), mock.patch.object(
            ops.jev, "judge", side_effect=answering_judge
        ):
            return ops.op_run_gate(
                {
                    "source": str(spectrum_path),
                    "hitTable": str(hits_path),
                    "precursorMz": 79.0548,
                    "adduct": "[M+H]+",
                    "precisionPpm": 3.0,
                    "outputDir": str(directory),
                }
            )

    def test_a_re_rendered_report_lists_the_archives_own_artifacts(self) -> None:
        """§7 exists so a reader can follow a path; one fixed row told them five files were missing."""

        with tempfile.TemporaryDirectory() as raw_directory:
            written = self.run_gate(pathlib.Path(raw_directory))["paths"]
            # No runId: the run id comes from the archive's own file name, which is what the
            # sibling files are named after.
            re_read = ops.op_read_archive({"resultPath": written["result"]})
            markdown = re_read["report"]
            for name, value in written.items():
                self.assertIn(value, markdown, f"§7 does not list {name}")
            self.assertIn("state_p1", markdown)
            self.assertIn("questions_p1", markdown)

    def test_the_run_id_comes_from_the_archive_name_not_its_extension(self) -> None:
        """`.stem` leaves the `.result` on, and then no sibling file matches."""

        self.assertEqual(
            ops.run_id_from_archive(pathlib.Path("/out/results/g20260925-145447.result.json")),
            "g20260925-145447",
        )
        self.assertEqual(ops.run_id_from_archive(pathlib.Path("/out/odd-name.json")), "odd-name")

    def test_it_does_not_invent_artifacts_for_an_archive_that_sits_alone(self) -> None:
        with tempfile.TemporaryDirectory() as raw_directory:
            stray = pathlib.Path(raw_directory) / "copied.result.json"
            stray.write_text(json.dumps({"verdicts": [], "snapshot": {}}), encoding="utf-8")
            markdown = ops.op_read_archive({"resultPath": str(stray)})["report"]
            self.assertIn(str(stray), markdown)
            # Nothing was found beside it, so nothing else is claimed.
            self.assertNotIn("state_p1", markdown)


class ArtifactPaths(unittest.TestCase):
    def test_a_run_that_archived_no_response_lists_no_response_file(self) -> None:
        """An unjudged run still writes a result; naming a `raw` file would repeat the defect."""

        root = pathlib.Path("/tmp/out")
        written = ops.artifact_paths(root, "g1", slice_count=1, raw=False)
        self.assertNotIn("raw", written)
        self.assertIn("raw", ops.artifact_paths(root, "g1", slice_count=1, raw=True))

    def test_every_slice_is_named(self) -> None:
        written = ops.artifact_paths(pathlib.Path("/tmp/out"), "g1", slice_count=3, raw=True)
        for index in (1, 2, 3):
            self.assertEqual(
                written[f"state_p{index}"],
                str(pathlib.Path("/tmp/out/states/g1-p{}.state.json".format(index))),
            )
            self.assertEqual(
                written[f"questions_p{index}"],
                str(pathlib.Path("/tmp/out/questions/g1-p{}.questions.json".format(index))),
            )


class ProviderTruncationOnDisk(unittest.TestCase):
    """A backend's own truncation notice has to reach the snapshot, the report and the verdict.

    Nothing in the answers can be used to reconstruct it afterwards: the answers look exactly like
    answers computed from the whole prompt. Losing this field is therefore how "the model never saw
    the question" becomes "the model judged the candidate".
    """

    def test_the_notice_reaches_the_snapshot_the_report_and_the_verdicts(self) -> None:
        with tempfile.TemporaryDirectory() as raw_directory:
            directory = pathlib.Path(raw_directory)
            spectrum_path = directory / "peaks.csv"
            spectrum_path.write_text(PEAKS, encoding="utf-8")
            hits_path = directory / "hits.csv"
            hits_path.write_text(hits_table(1), encoding="utf-8")

            def truncated_judge(state: object, questions: dict, config: object) -> JevResponse:
                response = answering_judge(state, questions, config)
                response.provider_truncation = {
                    "truncated": True,
                    "state_tokens": 821,
                    "state_tokens_dropped": 422,
                    "truncated_questions": sorted(questions),
                }
                return response

            with mock.patch.object(
                ops.jev, "load_env_file", return_value=({}, pathlib.Path("test.env"))
            ), mock.patch.object(
                ops.jev, "load_config", return_value=jev.JevConfig(model="jev-test")
            ), mock.patch.object(ops.jev, "judge", side_effect=truncated_judge):
                result = ops.op_run_gate(
                    {
                        "source": str(spectrum_path),
                        "hitTable": str(hits_path),
                        "precursorMz": 79.0548,
                        "precisionPpm": 5.0,
                        "outputDir": str(directory),
                    }
                )

            snapshot = json.loads(
                pathlib.Path(result["paths"]["snapshot"]).read_text(encoding="utf-8")
            )
            self.assertTrue(snapshot["provider_truncation"]["request_1"]["truncated"])
            self.assertEqual(
                snapshot["provider_truncation"]["request_1"]["state_tokens_dropped"], 422
            )

            markdown = pathlib.Path(result["paths"]["report"]).read_text(encoding="utf-8")
            self.assertIn("provider_truncation", markdown)
            self.assertIn("截断了自己的输入", markdown)

            archived = json.loads(
                pathlib.Path(result["paths"]["result"]).read_text(encoding="utf-8")
            )
            for verdict in archived["verdicts"]:
                self.assertTrue(verdict.get("provider_truncated"))
                self.assertTrue(verdict.get("undetermined_verdict"))
            self.assertTrue(
                any("declared their own input truncated" in w for w in result["warnings"])
            )


if __name__ == "__main__":
    unittest.main()
