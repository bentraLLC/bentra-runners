"""The Docker orchestrator: how a job's container is confined, how the job reaches it, and
that a claimed job is never lost without Bentra hearing about it."""
import io
import json
import tarfile
import threading
import types

import docker  # the stand-in from conftest.py
import pytest

import orchestrator
from orchestrator import Orchestrator

JOB = {"job_id": "job-1", "run_id": "run-1", "attempt_token": "att_secret",
       "form_data": {"db_password": "hunter2-password"}}


class FakeContainer:
    def __init__(self, name, options):
        self.name, self.options = name, options
        self.status = "created"
        self.attrs = {"State": {"ExitCode": 0, "OOMKilled": False}}
        self.archives, self.removed, self.started = [], None, False

    def put_archive(self, path, data):
        self.archives.append((path, data))
        return True

    def start(self):
        self.started, self.status = True, "running"

    def reload(self):
        pass

    def remove(self, **kwargs):
        self.removed = kwargs

    def exit(self, code=0, oom=False):
        self.status = "exited"
        self.attrs = {"State": {"ExitCode": code, "OOMKilled": oom}}


class FakeDocker:
    def __init__(self):
        self.created, self.leftovers, self.create_error = [], [], None
        self.containers = self
        self.images, self.image_env = types.SimpleNamespace(get=self._image), None

    def _image(self, _name):
        if self.image_env is None:
            raise docker.errors.ImageNotFound()
        return types.SimpleNamespace(attrs={"Config": {"Env": self.image_env}})

    def create(self, **options):
        if self.create_error:
            raise self.create_error
        container = FakeContainer(options["name"], options)
        self.created.append(container)
        return container

    def list(self, **_kwargs):
        return list(self.leftovers)


class FakeResponse:
    def __init__(self, status_code=200):
        self.status_code, self.ok, self.text = status_code, status_code < 300, ""


class FakeSession:
    def __init__(self):
        self.posts, self.puts, self.statuses, self.polls = [], [], [], []

    def post(self, url, **kwargs):
        self.posts.append((url, kwargs))
        return FakeResponse(self.statuses.pop(0) if self.statuses else 200)

    def get(self, url, **kwargs):
        self.polls.append(kwargs)
        return FakeResponse(204)

    def put(self, url, **kwargs):
        self.puts.append((url, kwargs))
        return FakeResponse()

    def completions(self):
        return [(url, kw) for url, kw in self.posts if url.endswith("/complete/")]


@pytest.fixture
def orch(monkeypatch):
    monkeypatch.setattr(orchestrator, "BENTRA_API_URL", "https://bentra.example")
    monkeypatch.setattr(orchestrator, "BENTRA_RUNNER_TOKEN", "rnr_pool_token")
    monkeypatch.setattr(orchestrator, "MAX_REPLICAS", 2)
    o = Orchestrator.__new__(Orchestrator)
    o._session, o._docker = FakeSession(), FakeDocker()
    o._active, o._jobs = {}, {}
    o._lock = threading.Lock()
    o._job_queue = orchestrator.queue.Queue(maxsize=2)
    o._shutdown, o._monitor_stop = threading.Event(), threading.Event()
    o._reports = []
    o._connectivity = orchestrator.ConnectivityTracker()
    monkeypatch.setattr(orchestrator.time, "sleep", lambda _seconds: None)  # no backoff waits
    return o


def spawn(orch, job=JOB):
    orch._enqueue_or_spawn(job)
    return orch._docker.created[-1]


# -- confinement --------------------------------------------------------------------


def test_a_job_container_has_no_capabilities_or_way_to_gain_privileges(orch):
    options = spawn(orch).options
    assert options["cap_drop"] == ["ALL"]
    assert "no-new-privileges" in options["security_opt"]
    assert options["privileged"] is False
    assert options["user"] == "1000:1000"
    assert not {"cap_add", "pid_mode", "ipc_mode", "network_mode", "devices",
                "volumes", "volumes_from"} & set(options)


def test_a_job_container_has_memory_cpu_and_process_limits(orch, monkeypatch):
    monkeypatch.setattr(orchestrator, "WORKER_MEMORY", "512m")
    monkeypatch.setattr(orchestrator, "WORKER_CPUS", 1.5)
    monkeypatch.setattr(orchestrator, "WORKER_PIDS", 256)
    options = spawn(orch).options
    assert options["mem_limit"] == options["memswap_limit"] == "512m"
    assert options["nano_cpus"] == 1_500_000_000
    assert options["pids_limit"] == 256


def test_the_root_filesystem_is_read_only_and_only_its_own_volumes_are_writable(orch):
    options = spawn(orch).options
    assert options["read_only"] is True
    assert set(options["tmpfs"]) == {"/tmp"}
    mounts = options["mounts"]
    assert {m["Target"] for m in mounts} == {"/workspace", "/home/appuser", "/handoff"}
    # Anonymous volumes only: nothing from the host, and never the Docker socket.
    assert all(m["Type"] == "volume" and m["Source"] is None for m in mounts)


# -- the job reaches the worker as a file, not through the environment -----------------


def test_nothing_about_the_job_or_the_pool_token_is_in_the_container_configuration(orch):
    container = spawn(orch)
    configuration = json.dumps({k: v for k, v in container.options.items() if k != "mounts"})
    for secret in ("att_secret", "hunter2-password", "rnr_pool_token"):
        assert secret not in configuration
    environment = container.options["environment"]
    assert "BENTRA_PREFETCHED_JOB" not in environment
    assert "BENTRA_RUNNER_TOKEN" not in environment
    assert environment["BENTRA_PREFETCHED_JOB_FILE"] == "/handoff/job.json"


def test_the_job_is_copied_in_as_a_file_only_the_worker_user_can_read(orch):
    container = spawn(orch)
    (path, data), = container.archives
    assert path == "/handoff"
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        member, = tar.getmembers()
        assert (member.name, member.mode, member.uid) == ("job.json", 0o400, 1000)
        assert json.load(tar.extractfile(member)) == JOB
    assert container.started


# -- a claimed job is never lost silently ---------------------------------------------


def failed_reports(orch):
    for report in orch._reports:  # a dead container is reported off the monitor thread
        report.join(timeout=5)
    return [(kw["json"], kw["headers"]) for _url, kw in orch._session.completions()]


def test_a_job_whose_container_cannot_be_created_is_reported_failed(orch):
    orch._docker.create_error = docker.errors.ImageNotFound("no such image")
    orch._enqueue_or_spawn(JOB)
    (payload, headers), = failed_reports(orch)
    assert payload["status"] == "failed" and payload["run_id"] == "run-1"
    assert headers == {"X-Attempt-Token": "att_secret"}
    assert orch._active == {}


def test_a_container_that_fails_to_start_is_removed_and_the_job_reported(orch):
    def refuse(self):
        raise docker.errors.APIError("cannot start")
    orch._docker.create = lambda **options: type(
        "Broken", (FakeContainer,), {"start": refuse})(options["name"], options)
    removed = []
    orch._remove = removed.append
    orch._enqueue_or_spawn(JOB)
    assert len(removed) == 1 and len(failed_reports(orch)) == 1


def test_a_job_beyond_the_queue_is_reported_failed_not_dropped(orch):
    for number in range(4):  # 2 slots + 2 queued
        orch._enqueue_or_spawn({**JOB, "job_id": f"job-{number}"})
    assert failed_reports(orch) == []
    orch._enqueue_or_spawn({**JOB, "job_id": "job-overflow"})
    urls = [url for url, _kw in orch._session.completions()]
    assert urls == ["https://bentra.example/api/v1/runner/runs/job-overflow/complete/"]


def test_at_most_max_replicas_containers_run_and_queued_jobs_start_as_slots_free(orch):
    for number in range(4):
        orch._enqueue_or_spawn({**JOB, "job_id": f"job-{number}"})
    assert len(orch._active) == 2 and orch._job_queue.qsize() == 2
    orch._docker.created[0].exit(0)
    orch._prune_finished()
    orch._dispatch_queued_jobs()
    assert len(orch._active) == 2 and orch._job_queue.qsize() == 1
    assert [c.options["labels"]["bentra.job_id"] for c in orch._docker.created] == [
        "job-0", "job-1", "job-2"]


@pytest.mark.parametrize("code, oom, expected", [
    (137, True, "ran out of memory"),
    (137, False, "stopped unexpectedly (exit code 137)"),
    (2, False, "stopped unexpectedly (exit code 2)"),
])
def test_a_container_that_died_without_reporting_is_reported_failed(orch, code, oom, expected):
    container = spawn(orch)
    container.exit(code, oom)
    orch._prune_finished()
    (payload, _headers), = failed_reports(orch)
    assert expected in payload["error"]
    assert container.removed == {"v": True, "force": True}
    assert orch._active == {} and orch._jobs == {}


@pytest.mark.parametrize("code, oom", [(0, False), (1, False), (1, True)])
def test_a_worker_that_reported_its_own_result_is_not_reported_again(orch, code, oom):
    """Also when only a step ran out of memory: Docker flags the container, but the worker
    lived to report that step itself."""
    container = spawn(orch)
    container.exit(code, oom)
    orch._prune_finished()
    assert failed_reports(orch) == []
    assert container.removed == {"v": True, "force": True}


def test_reporting_retries_a_server_error_and_stops_on_a_refusal(orch):
    orch._session.statuses = [503, 200]
    orch._report_failed(JOB, "x")
    assert len(orch._session.completions()) == 2
    orch._session.posts.clear()
    orch._session.statuses = [409, 200]
    orch._report_failed(JOB, "x")
    assert len(orch._session.completions()) == 1


def test_leftover_exited_containers_are_removed_but_tracked_ones_are_kept(orch):
    tracked = spawn(orch)
    stale = FakeContainer("bentra-worker-stale", {})
    stale.attrs = {"State": {"FinishedAt": "2026-01-01T00:00:00.123456789Z"}}
    just_stopped = FakeContainer("bentra-worker-other-orchestrators", {})
    just_stopped.attrs = {"State": {"FinishedAt": orchestrator.datetime.now(
        orchestrator.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f000Z")}}
    never_started = FakeContainer("bentra-worker-created", {})
    never_started.attrs = {"State": {"FinishedAt": "0001-01-01T00:00:00Z"},
                           "Created": "2026-01-01T00:00:00.5Z"}
    orch._docker.leftovers = [tracked, stale, just_stopped, never_started]
    orch._sweep_exited()
    assert stale.removed == {"v": True, "force": True}
    assert never_started.removed == {"v": True, "force": True}
    # Its own orchestrator may still be about to read its exit code.
    assert just_stopped.removed is None and tracked.removed is None


# -- shutdown and leases ---------------------------------------------------------------


def test_running_jobs_are_heartbeaten_with_their_own_attempt_token(orch):
    container = spawn(orch)
    orch._heartbeat_active()
    (url, kwargs), = orch._session.puts
    assert url.endswith("/api/v1/runner/heartbeat/")
    assert kwargs["json"]["job_id"] == "job-1"
    assert kwargs["json"]["instance_id"] == container.name
    assert kwargs["headers"] == {"X-Attempt-Token": "att_secret"}


def test_drain_finishes_with_the_real_monitor_thread_after_a_shutdown_signal(orch, monkeypatch):
    """The monitor used to stop with the shutdown signal, so drain never saw its workers
    finish and hung until the container was killed."""
    monkeypatch.undo()  # this test needs real, short sleeps
    monkeypatch.setattr(orchestrator, "DRAIN_CHECK_SECONDS", 0.01)
    monkeypatch.setattr(orchestrator, "MAX_REPLICAS", 2)
    pause = threading.Event()
    orch._monitor_stop.wait = lambda _seconds=None: pause.wait(0.01)
    container = spawn(orch)
    orch._shutdown.set()
    monitor = threading.Thread(target=orch._monitor_containers, daemon=True)
    monitor.start()
    threading.Timer(0.05, container.exit).start()
    drained = threading.Thread(target=orch._drain, daemon=True)
    drained.start()
    drained.join(timeout=5)
    orch._monitor_stop.set()
    assert not drained.is_alive(), "drain did not return after its worker finished"
    assert orch._active == {}


def test_reporting_a_dead_container_does_not_hold_up_the_monitor(orch):
    """A slow Bentra used to delay every other job's heartbeat behind one report."""
    release, entered = threading.Event(), threading.Event()

    def slow_post(url, **kwargs):
        entered.set()
        release.wait(5)
        return FakeResponse(200)
    orch._session.post = slow_post
    spawn(orch).exit(137)
    orch._prune_finished()          # returns while the report is still in flight
    assert entered.wait(2) and orch._active == {}
    release.set()
    for report in orch._reports:
        report.join(timeout=5)
    assert not any(report.is_alive() for report in orch._reports)


def test_engine_mirror_settings_reach_the_worker_but_never_the_plan_key(orch, monkeypatch):
    monkeypatch.setenv("RUNNER_IAC_MIRROR_OPENTOFU", "https://mirror.internal/tofu")
    monkeypatch.setenv("RUNNER_PLAN_KEY", "c2VjcmV0")
    monkeypatch.delenv("RUNNER_IAC_MIRROR_TERRAFORM", raising=False)
    environment = spawn(orch).options["environment"]
    assert environment["RUNNER_IAC_MIRROR_OPENTOFU"] == "https://mirror.internal/tofu"
    assert "RUNNER_IAC_MIRROR_TERRAFORM" not in environment
    assert "RUNNER_PLAN_KEY" not in environment


PLAN_KEY = "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY="  # base64 of 32 bytes  gitleaks:allow


def archive_members(container):
    (_path, data), = container.archives
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        return {m.name: (m.mode, m.uid, tar.extractfile(m).read().decode())
                for m in tar.getmembers()}


def test_the_plan_key_is_copied_in_as_a_file_never_the_environment(orch, monkeypatch):
    monkeypatch.setenv("RUNNER_PLAN_KEY", PLAN_KEY)
    container = spawn(orch)
    members = archive_members(container)
    assert members["plan.key"] == (0o400, 1000, PLAN_KEY)
    environment = container.options["environment"]
    assert environment["RUNNER_PLAN_KEY_FILE"] == "/handoff/plan.key"
    configuration = json.dumps({k: v for k, v in container.options.items() if k != "mounts"})
    assert PLAN_KEY not in configuration


def test_a_plan_key_file_on_the_orchestrator_is_read(orch, monkeypatch, tmp_path):
    key_file = tmp_path / "plan.key"
    key_file.write_text(PLAN_KEY + "\n")
    monkeypatch.delenv("RUNNER_PLAN_KEY", raising=False)
    monkeypatch.setenv("RUNNER_PLAN_KEY_FILE", str(key_file))
    container = spawn(orch)
    assert archive_members(container)["plan.key"][2] == PLAN_KEY


def test_without_a_plan_key_no_key_file_is_sent(orch, monkeypatch):
    monkeypatch.delenv("RUNNER_PLAN_KEY", raising=False)
    monkeypatch.delenv("RUNNER_PLAN_KEY_FILE", raising=False)
    container = spawn(orch)
    assert set(archive_members(container)) == {"job.json"}
    assert "RUNNER_PLAN_KEY_FILE" not in container.options["environment"]


@pytest.mark.parametrize("image_env, told", [
    (["PATH=/usr/bin", "RUNNER_VERSION=1.0.1"], "1.0.1"),
    (["RUNNER_VERSION=dev"], "1.0.0"), ([], "1.0.0"), (None, "1.0.0"),
])
def test_bentra_hears_the_version_of_the_workers(orch, monkeypatch, image_env, told):
    monkeypatch.setattr(orchestrator, "RUNNER_VERSION", "1.0.0")
    monkeypatch.setattr(Orchestrator, "_version", "1.0.0")
    orch._docker.image_env = image_env
    orch._poll_once()
    assert orch._session.polls[-1]["headers"] == {"X-Runner-Version": told}
    orch._report_failed(JOB, "gone")
    assert orch._session.completions()[-1][1]["json"]["runner_version"] == told
    assert "RUNNER_VERSION" not in spawn(orch).options["environment"]  # the image's own holds
