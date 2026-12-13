import asyncio
import json
import os
import runpy
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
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

    def test_launcher_uses_l2_cpu_limits_and_engine_specific_names(self):
        import shards
        self.write(self.tmp / "runs/h1/inference/report.json", [])
        site = ev.read_json(ROOT / "configs/site.example.json")
        site["storage_root"] = str(self.tmp)
        site["paths"]["litellm_python"] = "venvs/proxy/bin/python"
        for engine in ("docker", "podman"):
            site["container"]["engine"] = engine
            self.write(self.tmp / "site.json", site)
            with (self.subTest(engine=engine), patch.object(shards, "SITE", self.tmp / "site.json"),
                  patch.object(sys, "argv", ["l2", "evaluate", "h1", "--project", "en_wuzhen"]),
                  patch.object(os, "sched_getaffinity", return_value=set(range(4, 12))),
                  patch.object(os, "sched_setaffinity") as affinity, patch.object(os, "execve") as execute):
                runpy.run_path(str(ROOT / "l2"))["main"]()
                affinity.assert_called_once_with(0, [4, 5, 6, 7])
                python, argv, env = execute.call_args.args
                self.assertEqual(python, Path(site["paths"]["benchmark_python"]))
                self.assertEqual(argv[1], ROOT / "actor/local_qwen38/level2/evaluation/evaluate.py")
                self.assertIn(shards.TASKS, argv)
                self.assertIn(self.tmp / "runs/h1/verification/en_wuzhen", argv)
                self.assertEqual(env["V2W_EVAL_CPU_LIST"], "4,5,6,7")
                self.assertEqual(env["V2W_LITELLM_PYTHON"], str(self.tmp / "venvs/proxy/bin/python"))
                suffix = f"-{os.getpid()}" if engine == "docker" else ""
                self.assertRegex(env["V2W_CONTAINER_SUFFIX"], r"^eval-[0-9a-f]{12}" + suffix + "$")
                self.assertEqual(env["V2W_H0_DIR"], "")

    def test_workspace_preserves_site_symlinks_and_excludes_prior_results(self):
        source = self.tmp / "source"
        self.write(source / "app/script", {})
        (source / "app/bin").symlink_to("script")
        self.write(source / "test_results/workflow_0/result.json", {"result": "Pass"})
        self.write(source / "evaluation_result.json", {})
        self.write(source / "app/test_results/sample", {})
        workspace = self.tmp / "work"
        ev.copy_workspace(source, workspace)
        self.assertEqual((workspace / "app/bin").readlink(), Path("script"))
        self.assertTrue((workspace / "app/test_results/sample").is_file())
        self.assertEqual(set(workspace.iterdir()), {workspace / "app"})

    def test_legacy_deployment_and_success_records_rerun_once_on_fresh_inputs(self):
        source, output = self.tmp / "inference", self.tmp / "evaluation"
        projects = [SimpleNamespace(name=name) for name in ("old-deploy", "old-success")]
        targets = {p.name: ([], []) for p in projects}
        state = {p.name: {"status": "success"} for p in projects}
        for project, old in zip(projects, ("deployment_failed", "success")):
            artifact = source / ev.RELATIVE / project.name
            (artifact / "prototypes").mkdir(parents=True)
            (artifact / "start.sh").touch()
            self.write(output / "_control/projects" / (project.name + ".json"), {"status": old})
            self.write(output / ev.RELATIVE / project.name / "evaluation_result.json", {"status": old})

        async def check(inputs, project):
            self.assertEqual(inputs["workspace"], source / ev.RELATIVE / project.name)
            self.assertEqual(inputs["output_workspace"], output / ev.RELATIVE / project.name)
            self.assertEqual(list(inputs["output_workspace"].iterdir()), [])
            return {"status": "success"}

        engine = Mock()
        engine.evaluate_single_project = AsyncMock(side_effect=check)
        engine.functional_tester.errors = {}
        engine.visual_scorer.client.close = AsyncMock()
        with patch("runtime.make_engine", return_value=engine):
            for _ in range(2):
                rows = asyncio.run(ev.run_worker(source, output, iter(projects), targets, state, {},
                                                 {"container": {"image": "test"}}, None, False, None))
                self.assertEqual([r["evaluation_status"] for r in rows], ["success", "success"])
        self.assertEqual(engine.evaluate_single_project.await_count, 2)
        self.assertEqual(len(list((output / "_control/prior-attempts").iterdir())), 2)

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
    def test_sandbox_leaf_reports_denials_even_with_unlimited_local_pids(self):
        from runtime import pid_denials
        leaf = "/sys/fs/cgroup/user.slice/user-42.slice/container"
        files = {
            "/proc/123/cgroup": "0::/user.slice/user-42.slice/container",
            leaf + "/pids.events": "max 23",
            leaf + "/pids.max": "max",
        }
        with (patch.object(Path, "read_text", lambda p: files[str(p)]),
              patch.object(Path, "is_file", lambda p: str(p) in files)):
            self.assertEqual(pid_denials(123), {leaf: 23})

    def test_evaluation_affinity_is_applied_to_the_command_inside_the_sandbox(self):
        from vision2web.core.utils import evaluation_command
        with patch.dict(os.environ, {"V2W_EVAL_CPU_LIST": "4,5,6,7"}):
            self.assertEqual(evaluation_command("bash", "-c", "bash start.sh"),
                             ["taskset", "-c", "4,5,6,7", "bash", "-c", "bash start.sh"])
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(evaluation_command("claude", "--print"), ["claude", "--print"])

    def test_functional_api_and_cli_errors_remain_distinct(self):
        from runtime import functional_error
        self.assertIsNone(functional_error(0, '{"is_error":false}', ''))
        self.assertEqual(functional_error(1, '{"is_error":true,"api_error_status":401}', ''), 'functional_api_error')
        self.assertEqual(functional_error(0, '{"is_error":true,"result":"API Error: 429"}', ''), 'functional_api_error')
        self.assertEqual(functional_error(0, "", ""), "functional_execution_error")
        self.assertEqual(functional_error(0, "API Error: 403", ""), "functional_api_error")
        self.assertEqual(functional_error(127, '', 'executable not found'), 'functional_execution_error')
        self.assertEqual(functional_error(1, "API Error: 403", ""), "functional_api_error")


class ResponsesJudgeTests(unittest.TestCase):
    def setUp(self):
        self.site = ev.read_json(ROOT / "configs/site.example.json")

    def test_actor_and_judge_ignore_ambient_model_overrides(self):
        from shards import clean_env
        ambient = {name: "unwanted" for name in ("ANTHROPIC_BASE_URL", "CLAUDE_CODE_EFFORT_LEVEL",
                                                  "V2W_H0_DIR", "OPENAI_BASE_URL", "HF_TOKEN")}
        with patch.dict(os.environ, dict(ambient, OPENAI_API_KEY="fixture", PATH="/bin"), clear=True):
            self.assertEqual(clean_env(), {"PATH": "/bin"})
            self.assertEqual(clean_env(scoring=True), {"PATH": "/bin", "OPENAI_API_KEY": "fixture"})

    def test_proxy_binds_only_the_reachable_interface(self):
        from proxy import proxy_address
        with patch.dict(os.environ, V2W_CONTAINER_ENGINE="podman"), patch("proxy.subprocess.check_output") as inspect:
            self.assertEqual(proxy_address(), "127.0.0.1")
            inspect.assert_not_called()
            os.environ["V2W_CONTAINER_ENGINE"] = "docker"
            inspect.return_value = json.dumps([{"IPAM": {"Config": [{"Gateway": "172.17.0.1"}]}}])
            self.assertEqual(proxy_address(), "172.17.0.1")
            self.assertEqual(inspect.call_args.args[0], ["docker", "network", "inspect", "bridge"])

    def test_single_key_aliases_and_actor_isolation(self):
        from proxy import openai_key
        from shards import clean_env

        for name in ("OPENAI_API_KEY", "V2W_OPENAI_API_KEY"):
            with self.subTest(name=name), patch.dict(os.environ, {name: "fixture-secret"}, clear=True):
                self.assertNotIn(name, clean_env())
                self.assertEqual(clean_env(scoring=True)[name], openai_key())
                self.assertNotIn("fixture-secret", json.dumps(ev.judge_settings(self.site, True)))
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(ValueError, "OPENAI_API_KEY"):
                ev.judge_settings(self.site, True)
            ev.judge_settings(self.site, False)

    def test_visual_responses_payload_and_incomplete_response(self):
        from openai_adapter import ResponsesAdapter
        visual = self.site["judge"]["visual"]
        client = AsyncMock()
        adapter = ResponsesAdapter(client, visual)
        completed = SimpleNamespace(status="completed", output_text='[{"score":1}]')
        client.responses.create.return_value = completed
        parts = [{"type": "text", "text": "compare"},
                 {"type": "image_url", "image_url": {"url": "data:image/png;base64,/9j/fixture"}},
                 {"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORfixture"}}]
        kwargs = dict(model=visual["model"], messages=[{"role": "user", "content": parts}], max_tokens=64000)
        result = asyncio.run(adapter.create(**kwargs))
        self.assertEqual(result.choices[0].message.content, completed.output_text)
        client.responses.create.assert_awaited_once_with(
            model="gpt-6-luna", input=[{"role": "user", "content": [
                {"type": "input_text", "text": "compare"},
                {"type": "input_image", "image_url": "data:image/jpeg;base64,/9j/fixture", "detail": "auto"},
                {"type": "input_image", "image_url": "data:image/png;base64,iVBORfixture", "detail": "auto"}]}],
            max_output_tokens=16384, reasoning={"effort": "low"}, store=False)
        completed.status = "incomplete"
        with self.assertRaisesRegex(ValueError, "incomplete"):
            asyncio.run(adapter.create(**kwargs))

    def test_proxy_credentials_and_cleanup_on_evaluation_error(self):
        from proxy import managed_proxy
        functional = self.site["judge"]["functional"]
        process = Mock()
        process.poll.return_value = None
        with (patch.dict(os.environ, {"OPENAI_API_KEY": "provider-fixture"}, clear=True),
              patch("proxy.subprocess.Popen", return_value=process) as start,
              patch("proxy.build_opener") as opener):
            response = opener.return_value.open.return_value.__enter__.return_value
            response.read.return_value = b'{"data":[{"id":"gpt-6.1-terra"}]}'
            with self.assertRaisesRegex(RuntimeError, "evaluation failed"):
                with managed_proxy("python", functional, "10.0.2.2") as (url, token):
                    self.assertTrue(url.startswith("http://10.0.2.2:"))
                    self.assertNotEqual(token, "provider-fixture")
                    env = start.call_args.kwargs["env"]
                    self.assertEqual(env["LITELLM_MASTER_KEY"], token)
                    config = Path(env["CONFIG_FILE_PATH"])
                    for secret in ("provider-fixture", token):
                        self.assertNotIn(secret, config.read_text())
                        self.assertNotIn(secret, str(start.call_args.args))
                    params = json.loads(config.read_text())["model_list"][0]["litellm_params"]
                    self.assertEqual(params["model"], "openai/responses/gpt-6.1-terra")
                    self.assertEqual(params["extra_body"], {"reasoning": {"effort": "low"}, "max_output_tokens": 16384})
                    raise RuntimeError("evaluation failed")
            self.assertFalse(config.exists())
            process.terminate.assert_called_once()
            process.wait.assert_called_once()

    def test_workers_bound_concurrency_and_preserve_report_order(self):
        self.site["judge"]["workers"] = 4
        projects = [SimpleNamespace(name=str(i)) for i in range(7)]
        active = peak = 0

        async def worker(source, output, pending, *args):
            nonlocal active, peak
            rows = []
            for project in pending:
                active += 1
                peak = max(active, peak)
                await asyncio.sleep(0)
                rows.append({"project": project.name})
                active -= 1
            return rows

        with patch.object(ev, "run_worker", side_effect=worker):
            rows = asyncio.run(ev.run_projects(None, None, projects, {}, {}, {}, self.site, None, False, None))
        self.assertEqual(peak, 4)
        self.assertEqual([row["project"] for row in rows], [project.name for project in projects])


if __name__ == "__main__":
    unittest.main()
