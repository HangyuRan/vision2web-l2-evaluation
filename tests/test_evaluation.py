import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "actor/local_qwen38/level2/evaluation"))
import evaluate as ev


class EvaluationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def write(self, path, obj):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(obj))

    def test_missing_artifact_denominator_and_component_means(self):
        targets = {"a": (["one", "two"], ["workflow_0/test_case_0"]),
                   "b": (["absent"], ["workflow_0/test_case_0", "workflow_0/test_case_1"])}
        results = self.tmp / "a/test_results"
        for name, scores in (("one", [1, 0.5]), ("two", [0])):
            path = results / "prototypes" / (name + "_scores.json")
            self.write(path, [{"score": s} for s in scores])
            path.with_name(name + "_actual.png").write_bytes(b"png")
        self.write(results / "workflow_0/test_case_0/result.json", {"result": "Pass"})
        rows = [ev.project_row(self.tmp / name, targets[name], status, "timeout")
                for name, status in (("a", {"status": "success"}), ("b", {"status": "no_artifact"}))]
        report = ev.aggregate(rows)
        self.assertTrue(report["complete"])
        self.assertEqual(report["denominator_prototypes"], 3)
        self.assertEqual(report["denominator_functional_cases"], 3)
        scores = report["scores_0_to_100"]
        self.assertEqual(scores["visual_score"], 25)
        self.assertAlmostEqual(scores["functional_score"], 100/3)
        self.assertAlmostEqual(scores["level2_score"], (25 + 100/3)/2)

    def test_invalid_api_results_and_execution_gaps_block_final_score(self):
        workspace = self.tmp / "broken"
        results = workspace / "test_results"
        self.write(results / "prototypes/one_scores.json", [{"score": True}])
        (results / "prototypes/one_actual.png").write_bytes(b"png")
        row = ev.project_row(workspace, (["one", "two"], ["workflow_0/test_case_1"]),
                             {"status": "success", "workflow_errors": {"0": "functional_api_error"}}, "success")
        self.assertEqual(row["visual_judge_errors"], ["one"])
        self.assertEqual(row["screenshot_errors"], ["two"])
        self.assertEqual(row["functional_result_errors"], ["workflow_0/test_case_1"])
        self.assertEqual(row["workflow_errors"], {"0": "functional_api_error"})
        self.assertIsNone(ev.aggregate([row])["scores_0_to_100"])
        self.assertEqual(ev.retry_action(row), "project")

    def test_retry_valid_capture_without_reexecuting_functional_workflow(self):
        workspace = self.tmp / "visual"
        (workspace / "test_results/prototypes").mkdir(parents=True)
        (workspace / "test_results/prototypes/img_actual.png").write_bytes(b"png")
        row = ev.project_row(workspace, (["img"], []), {"status": "success"}, "success")
        self.assertEqual(ev.retry_action(row), "visual")
        self.write(workspace / "test_results/prototypes/img_scores.json", [{"score": 0}])
        row = ev.project_row(workspace, (["img"], []), {"status": "success"}, "success")
        self.assertIsNone(ev.retry_action(row))

    def test_failed_execution_is_retryable_and_failed_deployment_scores_zero(self):
        for status, complete in (("execution_error", False), ("deployment_failed", True)):
            row = ev.project_row(self.tmp / "x", (["p"], ["case"]),
                                 {"status": status}, "failed")
            self.assertEqual(ev.aggregate([row])["complete"], complete)
            self.assertEqual(ev.retry_action(row), None if complete else "project")

    def test_strict_full_set_denominator(self):
        with self.assertRaises(ValueError):
            ev.validate_totals({"one": (["image"], ["case"])})

    def test_functional_fail_and_blocked_are_valid_zeroes(self):
        workspace = self.tmp / "negative"
        for name, verdict in (("case1", "Fail"), ("case2", "Blocked")):
            self.write(workspace / "test_results" / name / "result.json", {"result": verdict})
        row = ev.project_row(workspace, ([], ["case1", "case2"]), {"status": "success"}, "success")
        self.assertEqual(row["functional_passes"], 0)
        self.assertFalse(row["functional_result_errors"])


class JudgeExecutionTests(unittest.TestCase):
    def test_functional_api_and_cli_errors_remain_distinct(self):
        from runtime import functional_error
        self.assertIsNone(functional_error(0, '{"is_error":false}', ''))
        self.assertEqual(functional_error(1, '{"is_error":true,"api_error_status":401}', ''), 'functional_api_error')
        self.assertEqual(functional_error(0, '{"is_error":true,"result":"API Error: 429"}', ''), 'functional_api_error')
        self.assertEqual(functional_error(127, '', 'executable not found'), 'functional_execution_error')
        self.assertEqual(functional_error(1, "API Error: 403", ""), "functional_api_error")


if __name__ == "__main__":
    unittest.main()
