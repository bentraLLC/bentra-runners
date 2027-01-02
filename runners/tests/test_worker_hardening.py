"""Production-readiness behaviour of the worker: what reaches a step, what leaves the
runner, and how it copes with a broken control plane, hostile output and being stopped."""
import io
import json
import os
import signal
import subprocess
import sys
import tarfile
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import requests

import http_retry
import input_env
import log_publisher as lp
import masking
import snapshot_client
import worker
from control_plane_health import api_url_problem
from module_manager import PreparedModule
from test_worker_workflow_path import _build_job
from worker import WorkflowExecutor, WorkflowRunner

RUNNERS_DIR = Path(__file__).resolve().parents[1]


def _resp(status, body=None, text=""):
    resp = MagicMock(status_code=status, ok=200 <= status < 300, text=text)
    if isinstance(body, Exception):
        resp.json.side_effect = body
    else:
        resp.json.return_value = body if body is not None else {}
    return resp


@pytest.fixture(autouse=True)
def clean_state():
    worker._stopping.clear()
    masking.clear_active()
    yield
    worker._stopping.clear()
    masking.clear_active()


# -- transport ------------------------------------------------------------------------


@pytest.mark.parametrize("url, verify, refused", [
    ("https://app.bentralabs.com", True, False),
    ("http://app.bentralabs.com", True, True),     # token and secrets in clear text
    ("http://host.docker.internal:8000", False, False),  # explicit local-development opt-out
    ("ftp://bentra", True, True),
    ("app.bentralabs.com", True, True),
])
def test_plain_http_is_refused_unless_tls_checks_were_switched_off(url, verify, refused):
    assert bool(api_url_problem(url, verify)) is refused


def test_the_runner_authenticates_with_its_token_and_identifies_itself(monkeypatch):
    monkeypatch.setattr(worker, "BENTRA_RUNNER_TOKEN", "rnr_pool")
    monkeypatch.setattr(worker, "BENTRA_TLS_VERIFY", True)
    session = WorkflowRunner()._session
    assert session.headers["Authorization"] == "Bearer rnr_pool"
    assert session.headers["X-Runner-Instance-Id"] and session.headers["X-Runner-Version"]
    assert session.verify is True


def test_a_redirect_to_another_host_does_not_carry_the_job_credentials():
    session = http_retry.RunnerSession()
    session.headers.update({"X-Attempt-Token": "att_secret", "X-Runner-Name": "r1",
                            "Authorization": "Bearer rnr_pool"})
    first = requests.Request("GET", "https://bentra.example/api/x",
                             headers=dict(session.headers)).prepare()
    response = MagicMock(request=first)

    elsewhere = first.copy()
    elsewhere.url = "https://storage.example/blob"
    session.rebuild_auth(elsewhere, response)
    assert "X-Attempt-Token" not in elsewhere.headers
    assert "Authorization" not in elsewhere.headers
    assert "X-Runner-Name" not in elsewhere.headers

    same_host = first.copy()
    same_host.url = "https://bentra.example/api/y"
    session.rebuild_auth(same_host, response)
    assert same_host.headers["X-Attempt-Token"] == "att_secret"


# -- what reaches a step ---------------------------------------------------------------


@pytest.mark.parametrize("name", ["BASH_ENV", "ENV", "LD_PRELOAD", "LD_AUDIT", "PS4",
                                  "PROMPT_COMMAND", "SHELLOPTS", "BASH_FUNC_ls%%",
                                  "BENTRA_RUNNER_TOKEN", "bash_env", "A B", "1X", ""])
def test_variables_a_shell_or_loader_acts_on_are_not_exported(name):
    assert input_env.variable_env_name(name) is None


@pytest.mark.parametrize("name", ["PIP_INDEX_URL", "UV_INDEX_URL", "HTTPS_PROXY",
                                  "AWS_PROFILE", "GITHUB_TOKEN", "TF_VAR_region", "PATH"])
def test_tool_settings_operators_rely_on_stay_exported(name):
    assert input_env.variable_env_name(name) == name


def test_a_bash_env_variable_cannot_run_code_before_the_step(tmp_path):
    marker = tmp_path / "ran"
    hook = tmp_path / "hook.sh"
    hook.write_text(f"touch {marker}\n")
    executor = WorkflowExecutor(str(tmp_path), {})
    executor.openbao_secrets = {"BASH_ENV": str(hook), "API_KEY": "value-1234"}
    result = executor.execute_step("s", 'echo "key=$API_KEY bash_env=${BASH_ENV:-unset}"',
                                   step_index=1)
    assert result["status"] == "success"
    assert "key=value-1234 bash_env=unset" in result["stdout"]
    assert not marker.exists()


def test_refused_variables_are_named_in_the_setup_log_and_kept_in_the_file(tmp_path):
    runner = WorkflowRunner()
    publisher = MagicMock()
    executor = MagicMock(workspace_dir=tmp_path, workflow_config={})
    executor.setup_workflow_tools.return_value = {"errors": []}
    runner._declared_inputs = []
    with patch.object(runner.secrets_client, "fetch_run_secrets",
                      return_value={"LD_PRELOAD": "/x.so", "REGION": "eu"}), \
            patch("worker.image_tools.link_image_tools"):
        assert runner._finish_setup(executor, "job-1", publisher, {})
    notices = [c.args[2] for c in publisher.publish_line.call_args_list]
    assert any("LD_PRELOAD" in n and "REGION" not in n for n in notices)


# -- what leaves the runner ------------------------------------------------------------


def test_secrets_in_check_messages_are_masked_in_the_completion():
    values = masking.mask_values(["s3cr3t-value"])
    steps = masking.mask_steps([{
        "stdout": "", "checks": [{"name": "Health", "status": "failed",
                                  "message": "token s3cr3t-value rejected",
                                  "details": {"url": "https://x/?k=s3cr3t-value"}}]}], values)
    assert "s3cr3t-value" not in json.dumps(steps)
    assert steps[0]["checks"][0]["name"] == "Health"


def test_the_attempt_token_is_masked_in_the_runner_log_while_its_job_runs():
    seen = []
    runner = WorkflowRunner()
    runner.post_completion = MagicMock()
    runner._prepare_workspace = lambda *a, **k: seen.append(masking.active()) or None
    with patch("worker.LOG_STREAMING_ENABLED", False):
        runner.process_job(_build_job(top_level_extra={"attempt_token": "attempt-token-value"}))
    assert "attempt-token-value" in seen[0]
    assert masking.active() == ()
    assert "X-Attempt-Token" not in runner._session.headers


# -- hostile output --------------------------------------------------------------------


def test_endless_output_is_streamed_but_not_kept(tmp_path):
    published = []
    publisher = MagicMock()
    publisher.publish_line.side_effect = lambda _n, _s, line, **_k: published.append(line)
    executor = WorkflowExecutor(str(tmp_path), {}, log_publisher=publisher)
    result = executor.execute_step(
        "noisy", "head -c 3000000 /dev/zero | tr '\\0' 'a'; echo; seq 1 5000", step_index=1)
    assert result["status"] == "success"
    assert len(result["stdout"]) <= worker.KEPT_OUTPUT_CHARS
    # A 3 MB line arrives in bounded pieces; every later line still streams.
    assert max(len(line) for line in published) <= worker.MAX_LINE_CHARS
    assert published[-1] == "5000"


def test_a_secret_cut_in_two_by_a_long_line_is_still_masked(tmp_path):
    """Output is read in bounded pieces. A secret lying across the end of a piece used to
    be masked in neither half."""
    secret = "s3cr3t-token-0123456789abcdef"
    masking.set_active([secret])
    published = []
    publisher = MagicMock()
    publisher.publish_line.side_effect = lambda _n, _s, line, **_k: published.append(
        masking.mask(line, masking.active()))
    executor = WorkflowExecutor(str(tmp_path), {}, log_publisher=publisher)
    for offset in (0, 5, len(secret) - 1):  # the secret straddles the piece boundary
        published.clear()
        padding = worker.MAX_LINE_CHARS - offset - 1
        result = executor.execute_step(
            "s", f"head -c {padding} /dev/zero | tr '\\0' 'a'; printf '%s' \"$S\"; "
                 f"head -c 100 /dev/zero | tr '\\0' 'b'; echo; echo after",
            step_index=1)
        executor.openbao_secrets = {"S": secret}
        if offset == 0:
            continue  # first pass only set the variable up
        sent = "".join(published)
        assert result["status"] == "success"
        assert secret not in sent and secret[:8] not in sent and secret[-8:] not in sent
        assert "***" in sent and published[-1] == "after"
        assert "" not in published  # no stray empty line for the long line's end


@pytest.mark.parametrize("text", ["aaaaSECR", "aaSECRETbb", "aaaSECRET", "aSECRETSEC",
                                  "SECRETSECRET", "S", "", "aaaaaaaaaaaaaaaaaaaaaaaS"])
def test_text_is_never_split_inside_a_secret_or_before_a_possible_start(text):
    secret = "SECRET"
    values = masking.mask_values([secret])
    now, later = masking.split_for_masking(text, values)
    assert now + later == text
    # No whole secret lies across the split ...
    assert not any(start < len(now) < start + len(secret)
                   for start in range(len(text)) if text.startswith(secret, start))
    # ... and anything that could be the start of one is held back for the next piece.
    assert len(later) >= min(len(text), len(secret) - 1)
    # So whatever arrives next, masking the pieces one by one hides the secret.
    for following in ("", "ET", "CRET", "SECRET", "x"):
        text2 = later + following
        now2, later2 = masking.split_for_masking(text2, values)
        sent = masking.mask(now, values) + masking.mask(now2, values) + masking.mask(later2, values)
        assert secret not in sent


def test_without_secrets_nothing_is_held_back():
    assert masking.split_for_masking("abc", ()) == ("abc", "")


def test_log_lines_bentra_cannot_take_are_dropped_and_counted_not_kept(monkeypatch):
    monkeypatch.setattr(lp, "MAX_QUEUED_ITEMS", 3)
    posts = []
    with patch.object(lp.RunnerSession, "post",
                      side_effect=lambda _url, **kw: posts.append(kw["json"]) or _resp(200)):
        publisher = lp.LogPublisher("https://api", job_id="j", headers={})
        publisher._stop_event.set()
        publisher._flush_thread.join(timeout=2)
        for number in range(10):
            publisher.publish_line("s", "stdout", f"line {number}")
        assert publisher._queue.qsize() == 3
        publisher.close()
    sent = [line["content"] for post in posts if post["type"] == "log_batch"
            for line in post["lines"]]
    assert sent[:3] == ["line 0", "line 1", "line 2"]
    assert "7 log line(s) were dropped" in sent[-1]
    assert posts[-1]["type"] == "stream_end"


def test_log_stream_reuses_one_connection_and_honours_the_tls_setting():
    with patch.object(lp.RunnerSession, "post", return_value=_resp(200)):
        publisher = lp.LogPublisher("https://api", job_id="j", headers={}, verify=False)
        assert isinstance(publisher._session, http_retry.RunnerSession)
        assert publisher._session.verify is False
        publisher.close()


# -- archives and files ----------------------------------------------------------------


def _archive(files: dict) -> io.BytesIO:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    buffer.seek(0)
    return buffer


def test_an_archive_that_unpacks_too_large_is_refused_before_anything_is_written(
        tmp_path, monkeypatch):
    monkeypatch.setattr(snapshot_client, "MAX_EXTRACT_BYTES", 1000)
    bomb = _archive({"a.bin": b"\0" * 600, "b.bin": b"\0" * 600})
    with pytest.raises(snapshot_client.SnapshotError, match="more than 1000 bytes"):
        snapshot_client.extract(bomb, str(tmp_path))
    assert list(tmp_path.iterdir()) == []


def test_an_archive_with_too_many_entries_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(snapshot_client, "MAX_EXTRACT_ENTRIES", 3)
    many = _archive({f"f{n}": b"x" for n in range(5)})
    with pytest.raises(snapshot_client.SnapshotError, match="more than 3 entries"):
        snapshot_client.extract(many, str(tmp_path))
    assert list(tmp_path.iterdir()) == []


def test_an_ordinary_archive_still_extracts(tmp_path):
    snapshot_client.extract(_archive({"workflow.yml": b"steps: []\n"}), str(tmp_path))
    assert (tmp_path / "workflow.yml").read_text() == "steps: []\n"


@pytest.mark.parametrize("entrypoint", ["../../../../bin/sh", "/bin/sh"])
def test_a_module_entrypoint_outside_its_package_is_refused(tmp_path, entrypoint):
    module = PreparedModule("demo", "1.0.0", "0" * 64, str(tmp_path),
                            {"runtime": {"language": "bash"}}, ("bash",))
    with pytest.raises(OSError, match="outside the module's package"):
        module.entrypoint({"entrypoint": entrypoint})
    (tmp_path / "run.sh").write_text("echo ok\n")
    assert module.entrypoint({"entrypoint": "run.sh"}) == str(tmp_path / "run.sh")


@pytest.mark.parametrize("name", ["../../etc/passwd", "a/b", "", ".hidden", "x" * 80])
def test_a_dataset_name_that_is_not_a_plain_name_is_refused(name):
    import datasets
    _declared, error = datasets.declared_datasets(
        {"outputs": {"datasets": {name: {"columns": ["a"]}}}})
    assert "dataset name" in error


# -- the workflow file -----------------------------------------------------------------


@pytest.mark.parametrize("text", ["steps: [unclosed", "- just\n- a list\n", "", "\t\tbad: :"])
def test_a_workflow_file_that_is_not_a_yaml_mapping_fails_the_run_cleanly(tmp_path, text):
    (tmp_path / "workflow.yml").write_text(text)
    runner = WorkflowRunner()
    result = {}
    loaded = runner._load_and_plan(str(tmp_path), "workflow.yml", None, result)
    assert loaded is None and result["status"] == "failed"
    assert "workflow YAML" in result["error"]


def test_a_workflow_path_outside_the_workspace_is_not_read(tmp_path):
    outside = tmp_path / "outside.yml"
    outside.write_text("steps: []\n")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "link.yml").symlink_to(outside)
    runner = WorkflowRunner()
    assert runner.load_workflow(str(workspace), "../outside.yml") is None
    assert runner.load_workflow(str(workspace), "link.yml") is None


@pytest.mark.parametrize("step, problem", [
    ({"name": "a", "run": 123}, "run must be text"),
    ({"name": "a", "run": ["echo"]}, "run must be text"),
    ({"name": "a", "run": "true", "continue_on_error": "false"}, "must be true or false"),
])
def test_a_step_with_the_wrong_shape_is_refused_before_anything_runs(tmp_path, step, problem):
    (tmp_path / "workflow.yml").write_text(json.dumps({"steps": [step]}))
    result = {}
    assert WorkflowRunner()._load_and_plan(str(tmp_path), "workflow.yml", None, result) is None
    assert problem in result["error"]


# -- timeouts, stray processes, cleanup --------------------------------------------------


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def test_a_timed_out_step_takes_its_child_processes_with_it(tmp_path):
    executor = WorkflowExecutor(str(tmp_path), {})
    pid_file = tmp_path / "pid"
    result = executor.execute_step(
        "hang", f"(sleep 300 & echo $! > {pid_file}; wait) & wait", step_timeout=1,
        step_index=1)
    assert result["status"] == "timeout"
    pid = int(pid_file.read_text())
    deadline = time.monotonic() + 5
    while _alive(pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not _alive(pid), "the step's grandchild survived the timeout"


def test_a_step_never_gets_longer_than_what_is_left_of_the_job(monkeypatch):
    runner = WorkflowRunner()
    runner._outputs, runner._step_status = {}, {}
    executor = MagicMock(timeout=30, variables={})
    executor.execute_step.return_value = {"status": "success"}
    monkeypatch.setattr(worker, "STEP_TIMEOUT", 300)
    runner._run_workflow_steps(executor, [{"name": "a", "run": "true"}], 1, None,
                               {"steps": [], "status": "running"})
    assert 0 < executor.execute_step.call_args.kwargs["step_timeout"] <= 30


@pytest.mark.parametrize("sent, expected", [(120, 120), (0, 1800), (-5, 1800),
                                            ("soon", 1800), (None, 1800), (True, 1800)])
def test_a_job_timeout_bentra_sent_is_used_only_when_it_is_usable(monkeypatch, sent, expected):
    monkeypatch.setattr(worker, "EXECUTION_TIMEOUT", 1800)
    assert worker._job_timeout({"metadata": {"timeout_seconds": sent}}) == expected
    assert worker._job_timeout({"metadata": "broken"}) == 1800


def test_the_workspace_is_removed_and_the_failure_reported_when_a_job_blows_up(
        tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "WORKSPACE_ROOT", str(tmp_path))
    runner = WorkflowRunner()
    runner.post_completion = MagicMock()
    runner._prepare_workspace = MagicMock(side_effect=RuntimeError("disk on fire"))
    with patch("worker.LOG_STREAMING_ENABLED", False):
        runner.process_job(_build_job())
    assert list(tmp_path.iterdir()) == []
    result = runner.post_completion.call_args.args[1]
    assert result["status"] == "failed" and "disk on fire" in result["error"]
    assert runner.last_job_success is False


# -- the control plane misbehaving -------------------------------------------------------


class PollTests:
    @pytest.fixture(autouse=True)
    def runner(self, monkeypatch):
        self.runner = WorkflowRunner()
        self.runner._session = MagicMock()
        self.waits = []
        monkeypatch.setattr(worker, "_connectivity", worker.ConnectivityTracker())
        monkeypatch.setattr(worker._stopping, "wait", lambda s: self.waits.append(s))

    def test_a_job_is_returned_and_no_job_with_once_returns_none(self):
        self.runner._session.get.side_effect = [_resp(200, {"job_id": "j"}), _resp(204)]
        assert self.runner.claim_next() == {"job_id": "j"}
        assert self.runner.claim_next(once=True) is None

    def test_server_errors_and_malformed_bodies_are_retried_with_growing_waits(self):
        self.runner._session.get.side_effect = [
            _resp(204),  # connectivity proven
            _resp(503), requests.ConnectionError("down"), requests.Timeout("slow"),
            _resp(200, ValueError("not json")), _resp(200, ["not", "a", "job"]),
            _resp(200, {"job_id": "j"}),
        ]
        assert self.runner.claim_next() == {"job_id": "j"}
        assert len(self.waits) == 5
        assert all(later > earlier for earlier, later in zip(self.waits, self.waits[1:3]))
        assert max(self.waits) <= worker.POLL_RETRY_MAX_SECONDS
        assert self.waits[0] <= worker.POLL_RETRY_BASE_SECONDS

    def test_a_revoked_token_stops_the_runner_instead_of_retrying_forever(self):
        self.runner._session.get.side_effect = [_resp(204)] + [_resp(401, text="revoked")] * 5
        with pytest.raises(SystemExit) as stopped:
            self.runner.claim_next()
        assert stopped.value.code == worker.EXIT_INFRASTRUCTURE
        assert self.runner._session.get.call_count == 4  # 3 refusals, no more

    def test_a_runner_that_never_reaches_bentra_gives_up_at_start(self):
        self.runner._session.get.side_effect = requests.ConnectionError("no route")
        with pytest.raises(SystemExit):
            self.runner.claim_next()
        assert self.runner._session.get.call_count == 3


TestPolling = PollTests


def test_retry_waits_are_capped_and_jittered():
    delays = [worker._poll_retry_delay(n) for n in range(1, 12)]
    assert all(0 < d <= worker.POLL_RETRY_MAX_SECONDS for d in delays)
    assert 4 <= delays[0] <= 5 and delays[-1] >= worker.POLL_RETRY_MAX_SECONDS * 0.8
    assert len({worker._poll_retry_delay(3) for _ in range(20)}) > 1


@pytest.mark.parametrize("response, code", [
    (_resp(204), worker.EXIT_NO_MESSAGE),
    (_resp(500), worker.EXIT_INFRASTRUCTURE),
    (_resp(200, ValueError("bad")), worker.EXIT_INFRASTRUCTURE),
    (_resp(200, "a string"), worker.EXIT_INFRASTRUCTURE),
])
def test_one_job_mode_exits_cleanly_on_every_kind_of_poll_result(response, code):
    runner = WorkflowRunner()
    runner._session = MagicMock()
    runner._session.get.return_value = response
    runner.process_job = MagicMock()
    with patch("worker._report_health"):
        assert runner.process_single_job() == code
    runner.process_job.assert_not_called()


def test_the_heartbeat_keeps_beating_through_failures_and_stops_on_request(monkeypatch):
    monkeypatch.setattr(worker.ActiveHeartbeat, "INTERVAL", 0.01)
    session = MagicMock()
    session.put.side_effect = [requests.ConnectionError("blip"), _resp(200), _resp(500)] * 50
    beat = worker.ActiveHeartbeat(session, "https://api", "inst", "1.0", "job-1")
    beat.start()
    deadline = time.monotonic() + 3
    while session.put.call_count < 3 and time.monotonic() < deadline:
        time.sleep(0.01)
    beat.stop()
    count = session.put.call_count
    assert count >= 3
    assert session.put.call_args.kwargs["json"]["job_id"] == "job-1"
    time.sleep(0.05)
    assert session.put.call_count == count


# -- a job process that dies ----------------------------------------------------------------


def test_a_job_process_killed_by_the_kernel_is_reported_failed():
    job = {"job_id": "job-9", "run_id": "run-9", "attempt_token": "att_9"}
    with patch.object(WorkflowRunner, "post_completion") as post:
        code = worker.run_job_reporting_a_crash(job, run=lambda _job: -signal.SIGKILL)
    assert code == -signal.SIGKILL
    job_id, result = post.call_args.args
    assert job_id == "job-9" and result["status"] == "failed"
    assert "SIGKILL" in result["error"] and "memory" in result["error"]


@pytest.mark.parametrize("code", [0, 1, 2])
def test_a_job_process_that_exited_by_itself_is_not_reported_twice(code):
    with patch.object(WorkflowRunner, "post_completion") as post:
        assert worker.run_job_reporting_a_crash({"job_id": "j"}, run=lambda _job: code) == code
    post.assert_not_called()


# -- the Docker orchestrator's job file -------------------------------------------------------


def test_a_prefetched_job_file_is_read_then_deleted(tmp_path, monkeypatch):
    job_file = tmp_path / "job.json"
    job_file.write_text('{"job_id": "j"}')
    monkeypatch.setenv("BENTRA_PREFETCHED_JOB_FILE", str(job_file))
    assert json.loads(worker._prefetched_job_text()) == {"job_id": "j"}
    assert not job_file.exists()


def test_a_job_in_the_environment_is_not_read(monkeypatch):
    monkeypatch.delenv("BENTRA_PREFETCHED_JOB_FILE", raising=False)
    monkeypatch.setenv("BENTRA_PREFETCHED_JOB", '{"job_id": "j"}')
    assert worker._prefetched_job_text() == ""


def test_the_job_file_path_and_a_job_variable_never_reach_a_step(monkeypatch):
    monkeypatch.setenv("BENTRA_PREFETCHED_JOB_FILE", "/handoff/job.json")
    monkeypatch.setenv("BENTRA_PREFETCHED_JOB", '{"attempt_token": "x"}')
    monkeypatch.setenv("BENTRA_RUNNER_TOKEN", "rnr_x")
    env = worker.child_env_base()
    assert not {"BENTRA_PREFETCHED_JOB_FILE", "BENTRA_PREFETCHED_JOB",
                "BENTRA_RUNNER_TOKEN"} & set(env)


# -- tools --------------------------------------------------------------------------------------


def test_tool_versions_follow_a_selection_a_step_changed():
    """A step can run `tfenv use` itself: the next step's reported versions must be the
    tools' answer then, not a remembered one."""
    manager = worker.ToolVersionManager()
    answers = iter(['{"terraform_version": "1.5.5"}'] * 2 + ['{"terraform_version": "1.9.8"}'] * 2)
    with patch("worker.subprocess.run",
               side_effect=lambda *a, **k: MagicMock(returncode=0, stdout=next(answers))):
        assert manager.get_current_versions()["terraform"] == "1.5.5"
        assert manager.get_current_versions()["terraform"] == "1.9.8"


def test_a_missing_tool_is_not_an_error():
    manager = worker.ToolVersionManager()
    with patch("worker.subprocess.run", side_effect=FileNotFoundError("terraform")):
        assert manager.get_current_versions() == {}
        assert manager.set_terraform_version("1.5.5") is False


# -- a real stop signal --------------------------------------------------------------------------


def test_sigterm_during_a_job_lets_it_finish_and_report(tmp_path):
    """A real worker process, a real SIGTERM, a stand-in Bentra: the job in progress runs to
    its end and its completion is posted before the process exits."""
    from http.server import BaseHTTPRequestHandler, HTTPServer

    received = {"completions": [], "lines": []}
    job = {
        "job_id": "job-sig", "run_id": "run-sig", "attempt_token": "att_sig_0123",
        "source": {"files": [{"path": "workflow.yml", "content": json.dumps({"steps": [
            {"name": "slow", "run": f"touch {tmp_path}/started; sleep 2; echo finished"}]})}]},
    }

    class Bentra(BaseHTTPRequestHandler):
        def _send(self, body):
            data = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            self._send({"ok": True, "variables": []})

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])) or b"{}")
            if self.path.endswith("/complete/"):
                received["completions"].append((body, self.headers.get("X-Attempt-Token")))
            elif body.get("type") == "log_batch":
                received["lines"] += [line["content"] for line in body["lines"]]
            self._send({"ok": True, "proceed": True})

        do_PUT = do_POST

        def log_message(self, *_args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Bentra)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    job_file = tmp_path / "job.json"
    job_file.write_text(json.dumps(job))
    env = {
        "PATH": os.environ["PATH"], "HOME": str(tmp_path), "TMPDIR": str(tmp_path),
        "BENTRA_API_URL": f"http://127.0.0.1:{server.server_port}",
        "BENTRA_TLS_VERIFY": "false", "BENTRA_PREFETCHED_JOB_FILE": str(job_file),
        "BENTRA_SNAPSHOT_CACHE": str(tmp_path / "cache"),
    }
    # A Python installed outside the system paths (CI's setup-python) finds libpython here.
    if "LD_LIBRARY_PATH" in os.environ:
        env["LD_LIBRARY_PATH"] = os.environ["LD_LIBRARY_PATH"]
    process = subprocess.Popen([sys.executable, str(RUNNERS_DIR / "worker.py")], env=env,
                               stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    try:
        deadline = time.monotonic() + 20
        while (not (tmp_path / "started").exists() and process.poll() is None
               and time.monotonic() < deadline):
            time.sleep(0.05)
        if not (tmp_path / "started").exists():
            process.kill()
            pytest.fail("the step never started: " + process.communicate()[1][-2000:])
        process.send_signal(signal.SIGTERM)
        _out, err = process.communicate(timeout=30)
    finally:
        process.kill()
        server.shutdown()
    assert process.returncode == 0, err[-2000:]
    (completion, token), = received["completions"]
    assert completion["status"] == "success" and token == "att_sig_0123"
    assert "finished" in received["lines"]
    assert not job_file.exists()
    assert "att_sig_0123" not in err


def test_a_plan_key_file_is_read_into_the_runner_then_deleted(tmp_path, monkeypatch):
    key_file = tmp_path / "plan.key"
    key_file.write_text("a2V5\n")
    monkeypatch.setenv("RUNNER_PLAN_KEY_FILE", str(key_file))
    monkeypatch.setenv("BENTRA_PREFETCHED_JOB_FILE", str(tmp_path / "job.json"))
    monkeypatch.delenv("RUNNER_PLAN_KEY", raising=False)
    worker._load_plan_key_file()
    assert os.environ["RUNNER_PLAN_KEY"] == "a2V5"
    assert not key_file.exists()
    assert not {"RUNNER_PLAN_KEY", "RUNNER_PLAN_KEY_FILE"} & set(worker.child_env_base())


def test_a_plan_key_in_the_environment_wins_and_the_file_is_still_deleted(tmp_path,
                                                                         monkeypatch):
    key_file = tmp_path / "plan.key"
    key_file.write_text("ZmlsZQ==")
    monkeypatch.setenv("RUNNER_PLAN_KEY_FILE", str(key_file))
    monkeypatch.setenv("BENTRA_PREFETCHED_JOB_FILE", str(tmp_path / "job.json"))
    monkeypatch.setenv("RUNNER_PLAN_KEY", "ZW52")
    worker._load_plan_key_file()
    assert os.environ["RUNNER_PLAN_KEY"] == "ZW52"
    assert not key_file.exists()


def test_an_operators_own_plan_key_file_is_read_but_never_deleted(tmp_path, monkeypatch):
    secret_dir = tmp_path / "secret"
    secret_dir.mkdir()
    key_file = secret_dir / "plan.key"
    key_file.write_text("b3du")
    monkeypatch.setenv("RUNNER_PLAN_KEY_FILE", str(key_file))
    monkeypatch.delenv("BENTRA_PREFETCHED_JOB_FILE", raising=False)
    monkeypatch.delenv("RUNNER_PLAN_KEY", raising=False)
    worker._load_plan_key_file()
    assert os.environ["RUNNER_PLAN_KEY"] == "b3du"
    assert key_file.exists()
