"""Tests for a run's on-disk contract: the paths it reports and the archive it writes.

Both properties here were in code no test touched, and neither could fail loudly. The report
listed a ``state``/``questions`` file that nothing had ever created, and its reject-reason
histogram read a field the run's own archive writer never produced. A wrong path and a
missing histogram both leave a run that is ``ok`` and a report that renders; only a reader
who follows the path, or reads §4, finds out.

The judgement itself is stubbed — this file is about the files, not about the model.
"""

from __future__ import annotations

import pathlib
import tempfile
import types
import unittest
from unittest import mock

from gate_bridge import ops
from gate_core.jev import JevAnswer, JevResponse

HIT_TABLE = (
    "rank,match,reverse_match,probability,name,cas,formula,mw,library,library_id,"
    "retention_index\n"
    "1,900,900,90.0,Testane,1234-56-7,C6H6,78,mainlib,1,1000\n"
)

PEAKS = "mz,intensity\n79.0548,100.0\n51.0,20.0\n39.0,5.0\n"


def answering_judge(state: object, questions: dict, config: object) -> JevResponse:
    """Answer whatever the run actually asked, so this fixture cannot drift from it."""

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
    return JevResponse(
        model="jev-test",
        answers=answers,
        usage={"input_tokens": 1},
        delivery="http",
        raw={"model": "jev-test"},
    )


class RunArtifacts(unittest.TestCase):
    def run_gate(self, directory: pathlib.Path) -> dict:
        spectrum_path = directory / "peaks.csv"
        spectrum_path.write_text(PEAKS, encoding="utf-8")
        hits_path = directory / "hits.csv"
        hits_path.write_text(HIT_TABLE, encoding="utf-8")

        config = types.SimpleNamespace(model="jev-test")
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

    def test_the_report_counts_the_rejections_it_recorded(self) -> None:
        with tempfile.TemporaryDirectory() as raw_directory:
            result = self.run_gate(pathlib.Path(raw_directory))
            distribution = result["result"]["reject_reason_distribution"]
            self.assertTrue(distribution, "the stub rejects every candidate on the mass error")
            markdown = pathlib.Path(result["paths"]["report"]).read_text(encoding="utf-8")
            self.assertNotIn("（本run没有拒绝项）", markdown)
            for reason in distribution:
                self.assertIn(reason, markdown)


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
                str(pathlib.Path("/tmp/out/gate/states/g1-p{}.state.json".format(index))),
            )
            self.assertEqual(
                written[f"questions_p{index}"],
                str(pathlib.Path("/tmp/out/gate/questions/g1-p{}.questions.json".format(index))),
            )


if __name__ == "__main__":
    unittest.main()
