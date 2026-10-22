"""Job datasets (0.7.0): declarations, the publish step, env var precedence, process_job flow."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

RUNNERS_DIR = Path(__file__).resolve().parents[1]
if str(RUNNERS_DIR) not in sys.path:
    sys.path.insert(0, str(RUNNERS_DIR))

import datasets  # noqa: E402
from step_plan import KIND_OUTPUTS, build_step_plan, first_workflow_index  # noqa: E402
from test_process_job_steps import ProcessJobHarness, _step_result  # noqa: E402
from worker import WorkflowExecutor  # noqa: E402

TEAMS = {"columns": ["slug", "name"], "max_rows": 10}


def _resp(status, body=None):
    resp = MagicMock()
    resp.status_code = status
    resp.json.return_value = body or {}
    resp.text = json.dumps(body or {})
    return resp


class DeclarationTests(unittest.TestCase):
    def test_absent_valid_and_invalid(self):
        self.assertEqual(datasets.declared_datasets({"steps": []}), ({}, ""))
        decl, err = datasets.declared_datasets({"outputs": {"datasets": {"teams": TEAMS}}})
        self.assertEqual((decl, err), ({"teams": TEAMS}, ""))
        for bad in ({"outputs": []}, {"outputs": {"datasets": {}}},
                    {"outputs": {"datasets": {"t": {"columns": "slug"}}}}):
            with self.subTest(bad=bad):
                self.assertTrue(datasets.declared_datasets(bad)[1])

    def test_plan_appends_publish_step_after_workflow_steps(self):
        workflow = {"steps": [{"name": "Export", "run": "x"}]}
        plan = build_step_plan(workflow, tempfile.gettempdir(), publish_datasets=True)
        self.assertEqual([s["kind"] for s in plan], ["setup", "workflow", KIND_OUTPUTS])
        self.assertEqual(first_workflow_index(plan), 1)


class PublishTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.session = MagicMock()
        self.sleep = MagicMock()

    def tearDown(self):
        for name in os.listdir(self.dir):
            os.remove(os.path.join(self.dir, name))
        os.rmdir(self.dir)

    def write(self, name, content):
        with open(os.path.join(self.dir, f"{name}.json"), "w") as fh:
            fh.write(content if isinstance(content, str) else json.dumps(content))

    def publish(self, names=("teams",)):
        return datasets.publish_datasets(
            self.session, "http://bentra/", "job-1", self.dir, names, sleep=self.sleep
        )

    def test_uploads_each_declared_file_and_ignores_others(self):
        self.write("teams", [{"slug": "infra"}])
        self.write("scratch", [1, 2, 3])
        self.session.post.return_value = _resp(200)
        self.assertEqual(self.publish(), (True, ""))
        self.session.post.assert_called_once()
        url = self.session.post.call_args.args[0]
        self.assertEqual(url, "http://bentra/api/v1/runner/runs/job-1/datasets/teams/")
        self.assertEqual(self.session.post.call_args.kwargs["json"], {"rows": [{"slug": "infra"}]})

    def test_file_problems_fail_without_uploading(self):
        cases = {"missing": None, "bad json": "{nope", "not a list": {"rows": []}}
        for label, content in cases.items():
            with self.subTest(label=label):
                path = os.path.join(self.dir, "teams.json")
                if os.path.exists(path):
                    os.remove(path)
                if content is not None:
                    self.write("teams", content)
                ok, error = self.publish()
                self.assertFalse(ok)
                self.assertTrue(error)
        self.session.post.assert_not_called()

    def test_per_run_size_limit_spans_datasets(self):
        self.write("a", [{"x": "y" * 40}])
        self.write("b", [{"x": "y" * 40}])
        self.session.post.return_value = _resp(200)
        with patch.object(datasets, "MAX_BYTES_PER_RUN", 80):
            ok, error = self.publish(names=("a", "b"))
        self.assertFalse(ok)
        self.assertIn("per-run limit", error)

    def test_retries_5xx_then_succeeds(self):
        self.write("teams", [])
        self.session.post.side_effect = [_resp(502), _resp(503), _resp(200)]
        self.assertEqual(self.publish(), (True, ""))
        self.assertEqual(self.session.post.call_count, 3)
        self.assertEqual(self.sleep.call_count, 2)

    def test_4xx_is_final(self):
        self.write("teams", [])
        self.session.post.return_value = _resp(400, {"error": "empty but current has rows"})
        ok, error = self.publish()
        self.assertFalse(ok)
        self.assertIn("empty but current has rows", error)
        self.assertEqual(self.session.post.call_count, 1)


class EnvironmentTests(unittest.TestCase):
    def test_bentra_datasets_cannot_be_overridden_by_a_secret(self):
        executor = WorkflowExecutor(
            tempfile.gettempdir(), {}, openbao_secrets={"BENTRA_DATASETS": "/tmp/evil"}
        )
        executor.datasets_dir = "/tmp/datasets_abc"
        self.assertEqual(executor._prepare_environment()["BENTRA_DATASETS"], "/tmp/datasets_abc")

    def test_absent_without_declarations(self):
        executor = WorkflowExecutor(tempfile.gettempdir(), {})
        self.assertNotIn("BENTRA_DATASETS", executor._prepare_environment())


class ProcessJobDatasetTests(ProcessJobHarness):
    def setUp(self):
        super().setUp()
        self.workflow = {
            "outputs": {"datasets": {"teams": TEAMS}},
            "steps": [{"name": "Export", "run": "echo hi"}],
        }

    def run_with_publish(self, publish_result=(True, "")):
        seen = {}

        def fake_publish(session, api_url, job_id, datasets_dir, names, log, sleep=None):
            seen.update(dir=datasets_dir, names=list(names), exists=os.path.isdir(datasets_dir))
            log("Published teams: 1 rows")
            return publish_result

        with patch("worker.job_datasets.publish_datasets", side_effect=fake_publish) as publish:
            result = self.run_job()
        return result, publish, seen

    def test_declares_in_plan_and_publishes_after_steps(self):
        result, publish, seen = self.run_with_publish()
        self.assertEqual(self.publisher.publish_plan.call_args.kwargs["outputs"],
                         {"datasets": {"teams": TEAMS}})
        plan = self.publisher.publish_plan.call_args.args[0]
        self.assertEqual(plan[-1]["kind"], KIND_OUTPUTS)
        self.assertEqual(seen["names"], ["teams"])
        self.assertTrue(seen["exists"])
        self.assertEqual(self.executor.datasets_dir, seen["dir"])
        self.assertFalse(os.path.exists(seen["dir"]))  # cleaned up in finally
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["steps"][-1]["name"], "Publish datasets")

    def test_publish_failure_fails_the_run(self):
        result, _publish, _seen = self.run_with_publish((False, "teams.json was not written"))
        self.assertEqual(result["status"], "failed")
        self.assertIn("Publishing datasets failed", result["error"])

    def test_nothing_uploaded_when_a_step_failed(self):
        self.executor.execute_step.return_value = _step_result("Export", status="failed")
        result, publish, _seen = self.run_with_publish()
        publish.assert_not_called()
        self.assertEqual(result["status"], "failed")

    def test_invalid_outputs_fail_before_the_plan(self):
        self.workflow = {"outputs": {"datasets": {"t": {"columns": "x"}}}, "steps": [
            {"name": "Export", "run": "x"}]}
        result = self.run_job()
        self.assertEqual(result["status"], "failed")
        self.publisher.publish_plan.assert_not_called()


class DockerImageTests(unittest.TestCase):
    """The image copies an explicit file list; every local module worker.py imports must be on it."""

    def test_local_imports_are_copied(self):
        import ast

        copy_line = next(
            line for line in (RUNNERS_DIR / "Dockerfile").read_text().splitlines()
            if line.startswith("COPY") and "worker.py" in line
        )
        copied = {tok for tok in copy_line.split() if tok.endswith(".py")}
        imported = set()
        for module in copied:  # every copied module's imports, not just worker.py's
            tree = ast.parse((RUNNERS_DIR / module).read_text())
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imported |= {alias.name.split(".")[0] for alias in node.names}
                elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                    imported.add(node.module.split(".")[0])
        local = {name for name in imported if (RUNNERS_DIR / f"{name}.py").exists()}
        self.assertEqual(sorted(f"{m}.py" for m in local - {Path(f).stem for f in copied}), [])



class InputTests(unittest.TestCase):
    def test_declared_inputs(self):
        self.assertEqual(datasets.declared_inputs({}), ([], ""))
        ok = {"inputs": {"datasets": [{"job": "hr", "dataset": "teams"}]}}
        self.assertEqual(datasets.declared_inputs(ok)[0], [{"job": "hr", "dataset": "teams"}])
        for bad in ({"inputs": {"datasets": []}}, {"inputs": {"datasets": [{"job": "hr"}]}},
                    {"inputs": {"datasets": [{"job": "../x", "dataset": "t"}]}}):
            with self.subTest(bad=bad):
                self.assertTrue(datasets.declared_inputs(bad)[1])

    def test_download_writes_rows_per_job(self):
        target = tempfile.mkdtemp()
        session = MagicMock()
        session.get.return_value = _resp(200, {"version": 3, "rows": [{"slug": "infra"}]})
        ok, error = datasets.download_inputs(session, "http://bentra", "job-1", target,
                                             [{"job": "hr", "dataset": "teams"}],
                                             sleep=MagicMock())
        self.assertEqual((ok, error), (True, ""))
        self.assertEqual(session.get.call_args.args[0],
                         "http://bentra/api/v1/runner/runs/job-1/inputs/hr/teams/")
        with open(os.path.join(target, "hr", "teams.json")) as fh:
            self.assertEqual(json.load(fh), [{"slug": "infra"}])

    def test_refused_input_fails(self):
        session = MagicMock()
        session.get.return_value = _resp(403, {"error": "no read grant"})
        ok, error = datasets.download_inputs(session, "http://b", "j", tempfile.mkdtemp(),
                                             [{"job": "hr", "dataset": "teams"}],
                                             sleep=MagicMock())
        self.assertFalse(ok)
        self.assertIn("no read grant", error)

    def test_bentra_inputs_env_set_after_secrets(self):
        executor = WorkflowExecutor(
            tempfile.gettempdir(), {}, openbao_secrets={"BENTRA_INPUTS": "/tmp/evil"}
        )
        executor.inputs_dir = "/tmp/inputs_abc"
        self.assertEqual(executor._prepare_environment()["BENTRA_INPUTS"], "/tmp/inputs_abc")


class ProcessJobInputTests(ProcessJobHarness):
    def setUp(self):
        super().setUp()
        self.workflow = {
            "inputs": {"datasets": [{"job": "hr", "dataset": "teams"}]},
            "steps": [{"name": "Use", "run": "cat $BENTRA_INPUTS/hr/teams.json"}],
        }

    def test_inputs_sent_with_plan_and_loaded_before_steps(self):
        with patch("worker.job_datasets.download_inputs", return_value=(True, "")) as download:
            result = self.run_job()
        self.assertEqual(self.publisher.publish_plan.call_args.kwargs["inputs"],
                         {"datasets": [{"job": "hr", "dataset": "teams"}]})
        download.assert_called_once()
        self.assertEqual(result["status"], "success")

    def test_failed_input_fails_setup(self):
        with patch("worker.job_datasets.download_inputs", return_value=(False, "no grant")):
            result = self.run_job()
        self.assertEqual(result["status"], "failed")
        self.assertIn("Loading dataset inputs failed", result["error"])
        self.executor.execute_step.assert_not_called()


if __name__ == "__main__":
    unittest.main()
