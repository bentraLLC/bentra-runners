"""The sealed environment cache: only the keeper writes it, and only on a request the
supervisor made while nothing else was running."""
import fcntl
import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest

RUNNERS_DIR = Path(__file__).resolve().parents[1]
if str(RUNNERS_DIR) not in sys.path:
    sys.path.insert(0, str(RUNNERS_DIR))

import env_prepare  # noqa: E402
import module_env  # noqa: E402
import sealing  # noqa: E402

KEY = "a" * 64
OTHER = "b" * 64


def make_environment(source_dir: Path, key: str = KEY, metadata_key: str | None = None) -> Path:
    root = source_dir / key
    (root / "environment" / "bin").mkdir(parents=True)
    tool = root / "environment" / "bin" / "tool"
    tool.write_text("#!/bin/sh\necho tool\n")
    tool.chmod(0o700)
    (root / "environment" / "data.txt").write_text("data")
    (root / "environment" / "link").symlink_to("data.txt")
    (root / "metadata.json").write_text(json.dumps({"key": metadata_key or key}))
    return root


class Pod:
    """A keeper and the directories of one pod, with the keeper stepped by a thread."""

    def __init__(self, tmp_path: Path, name: str = "pod-a", sealed: Path | None = None):
        self.sealed = sealed or tmp_path / "sealed"
        self.control = tmp_path / name / "seal-ctl"
        self.requests = tmp_path / name / "seal"
        self.source = tmp_path / name / "workspace"
        self.requests.mkdir(parents=True)
        self.source.mkdir(parents=True)
        self.name = name
        self.keeper = sealing.Keeper(self.sealed, self.control, self.requests, self.source,
                                     pod=name)
        self.keeper.start()
        self._stop = threading.Event()
        self._thread = None

    def run_keeper(self):
        def loop():
            while not self._stop.is_set():
                self.keeper.beat()
                self.keeper.step()
                time.sleep(0.01)
        self._thread = threading.Thread(target=loop, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)

    def sealer(self, monkeypatch=None):
        return sealing.Sealer.open(self.control, self.requests, wait=1,
                                   sleep=lambda _s: time.sleep(0.01))

    def request(self, key: str = KEY, nonce: str = "c" * 32):
        (self.requests / "request.json").write_text(json.dumps({"nonce": nonce, "key": key}))


@pytest.fixture
def pod(tmp_path):
    pod = Pod(tmp_path)
    yield pod
    pod.stop()


def sealed_keys(pod) -> list:
    return sorted(p.name for p in (pod.sealed / "environments").iterdir())


# -- the handshake ------------------------------------------------------------------

def test_the_supervisor_seals_an_environment(pod):
    make_environment(pod.source)
    sealer = pod.sealer()
    pod.run_keeper()
    assert sealer.seal(KEY, pod.source / KEY) is True
    stored = pod.sealed / "environments" / KEY
    assert module_env.ready(stored, KEY)
    assert (stored / "environment" / "data.txt").read_text() == "data"
    assert os.readlink(stored / "environment" / "link") == "data.txt"
    assert (stored / "environment" / "bin" / "tool").stat().st_mode & 0o777 == 0o755
    assert json.loads((stored / "sealed.json").read_text())["key"] == KEY
    assert list(pod.requests.iterdir()) == []


def test_a_request_is_ignored_while_the_supervisor_holds_quiet(pod):
    make_environment(pod.source)
    sealer = pod.sealer()  # holds both locks, as during a job
    pod.request()  # what a step could plant
    for _ in range(5):
        pod.keeper.step()
    assert sealed_keys(pod) == []
    assert sealer is not None


def test_a_request_with_no_supervisor_alive_is_ignored(pod):
    make_environment(pod.source)
    pod.request()  # left behind by a container that died
    for _ in range(5):
        pod.keeper.step()
    assert sealed_keys(pod) == []


def test_what_a_step_planted_is_removed_before_the_real_request(pod):
    make_environment(pod.source)
    make_environment(pod.source, OTHER)
    sealer = pod.sealer()
    pod.request(OTHER)
    (pod.requests / "extra").mkdir()
    pod.run_keeper()
    assert sealer.seal(KEY, pod.source / KEY) is True
    assert sealed_keys(pod) == [KEY]


def test_without_a_keeper_the_executor_refuses_to_start(tmp_path):
    (tmp_path / "seal").mkdir()
    with pytest.raises(sealing.SealError, match="did not start"):
        sealing.Sealer.open(tmp_path / "seal-ctl", tmp_path / "seal", wait=0.05,
                            sleep=lambda _s: time.sleep(0.01))


def test_a_step_holding_alive_cannot_stand_in_for_the_supervisor(pod):
    """The hole the locks must not have: with no supervisor holding them, a step that takes
    ``alive`` itself would make its own request look real. A supervisor always holds both
    before any step runs, so the step's lock attempt fails."""
    make_environment(pod.source)
    sealer = pod.sealer()
    step_fd = os.open(pod.control / "alive", os.O_RDONLY)
    with pytest.raises(BlockingIOError):
        fcntl.flock(step_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    with pytest.raises(BlockingIOError):
        fcntl.flock(step_fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    os.close(step_fd)
    pod.request()
    for _ in range(5):
        pod.keeper.step()
    assert sealed_keys(pod) == [] and sealer is not None


def test_a_lock_that_is_never_released_ends_in_an_error(pod, monkeypatch):
    make_environment(pod.source)
    sealer = pod.sealer()
    monkeypatch.setattr(sealing, "SEAL_TIMEOUT", 0.2)
    monkeypatch.setattr(sealing, "LOCK_TIMEOUT", 0.2)
    stuck = os.open(pod.control / "quiet", os.O_RDONLY)  # a keeper that hangs with the lock

    def grab(_seconds):
        try:
            fcntl.flock(stuck, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            pass
        time.sleep(0.01)

    sealer._sleep = grab
    with pytest.raises(sealing.SealError):
        sealer.seal(KEY, pod.source / KEY)
    os.close(stuck)


def test_a_keeper_that_stopped_answering_is_not_waited_for(pod):
    make_environment(pod.source)
    sealer = pod.sealer()
    old = time.time() - 120
    os.utime(pod.control / "heartbeat", (old, old))
    assert sealer.seal(KEY, pod.source / KEY) is False


# -- what the keeper accepts --------------------------------------------------------

def step_as_supervisor(pod, key=KEY):
    """One keeper step with ``alive`` held and ``quiet`` free, as in a seal window."""
    fd = os.open(pod.control / "alive", os.O_RDONLY)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        pod.request(key, nonce=os.urandom(16).hex())
        pod.keeper.step()
    finally:
        os.close(fd)


def test_metadata_for_another_key_is_rejected(pod):
    make_environment(pod.source, KEY, metadata_key=OTHER)
    step_as_supervisor(pod)
    assert sealed_keys(pod) == []
    (ack,) = (pod.control / "acks").iterdir()
    assert ack.read_text().startswith("rejected")


def test_planted_sealed_and_metadata_links_are_rejected(pod, tmp_path):
    victim = tmp_path / "victim.json"
    victim.write_text("untouched")
    root = make_environment(pod.source)
    (root / "sealed.json").symlink_to(victim)
    step_as_supervisor(pod)
    assert sealed_keys(pod) == [] and victim.read_text() == "untouched"
    other = make_environment(pod.source, OTHER)
    (other / "metadata.json").unlink()
    real = tmp_path / "real-metadata.json"
    real.write_text(json.dumps({"key": OTHER}))
    (other / "metadata.json").symlink_to(real)
    step_as_supervisor(pod, OTHER)
    assert sealed_keys(pod) == []


def test_too_many_files_are_rejected(pod, monkeypatch):
    make_environment(pod.source)
    monkeypatch.setattr(sealing, "ENV_MAX_ENTRIES", 3)
    step_as_supervisor(pod)
    assert sealed_keys(pod) == []


def test_special_files_and_a_linked_root_are_rejected(pod, tmp_path):
    root = make_environment(pod.source)
    os.mkfifo(root / "environment" / "pipe")
    step_as_supervisor(pod)
    assert sealed_keys(pod) == []
    elsewhere = make_environment(tmp_path / "elsewhere", OTHER)
    (pod.source / OTHER).symlink_to(elsewhere)
    step_as_supervisor(pod, OTHER)
    assert sealed_keys(pod) == []


def test_links_are_copied_as_links_never_followed(pod, tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("outside")
    root = make_environment(pod.source)
    (root / "environment" / "escape").symlink_to(secret)
    step_as_supervisor(pod)
    stored = pod.sealed / "environments" / KEY / "environment" / "escape"
    assert stored.is_symlink() and os.readlink(stored) == str(secret)


def test_an_oversized_environment_is_rejected(pod, monkeypatch):
    make_environment(pod.source)
    monkeypatch.setattr(sealing, "ENV_MAX_BYTES", 3)
    step_as_supervisor(pod)
    assert sealed_keys(pod) == []


def test_bad_keys_and_requests_are_ignored(pod):
    for text in ("{not json", json.dumps({"nonce": "c" * 32, "key": "../../etc"}),
                 json.dumps(["x"]), json.dumps({"nonce": "short", "key": KEY})):
        (pod.requests / "request.json").write_text(text)
        assert pod.keeper._request() is None


def test_the_first_keeper_wins_and_the_second_keeps_it(tmp_path):
    one = Pod(tmp_path, "pod-a")
    two = Pod(tmp_path, "pod-b", sealed=one.sealed)
    make_environment(one.source)
    make_environment(two.source)
    (two.source / KEY / "environment" / "data.txt").write_text("second")
    step_as_supervisor(one)
    step_as_supervisor(two)
    assert (one.sealed / "environments" / KEY / "environment" / "data.txt").read_text() == "data"
    (ack,) = (two.control / "acks").iterdir()
    assert ack.read_text() == "sealed"


def test_leftovers_are_cleared_when_the_keeper_starts(pod):
    (pod.sealed / "environments" / f".partial-{KEY}-{pod.name}").mkdir()
    (pod.sealed / "environments" / f".partial-{KEY}-another-pod").mkdir()
    pod.keeper.start()
    assert sealed_keys(pod) == [f".partial-{KEY}-another-pod"]  # not this pod's to remove


# -- eviction -----------------------------------------------------------------------

def test_the_oldest_are_evicted_but_never_one_in_use(pod, monkeypatch):
    keys = ["1" * 64, "2" * 64, "3" * 64]
    for key in keys:
        make_environment(pod.source, key)
        step_as_supervisor(pod, key)
        time.sleep(0.01)
    assert sealed_keys(pod) == keys
    held = sealing.hold_shared(pod.sealed / "environments" / keys[0])  # a running job
    monkeypatch.setattr(sealing, "CACHE_BYTES", 1)
    pod.keeper._evict()
    assert sealed_keys(pod) == [keys[0]]
    os.close(held)
    pod.keeper._evict()
    assert sealed_keys(pod) == []


# -- the supervisor's prepare phase --------------------------------------------------

class FakeSealer:
    def __init__(self, answer=True):
        self.answer, self.sealed = answer, []

    def seal(self, key, source):
        self.sealed.append(key)
        return self.answer


def preparer(tmp_path, children, sealer, events):
    def run_child(mode, job, lock):
        events.append(f"{mode}:{lock['name']}")
        return children[(mode, lock["name"])]

    return env_prepare.EnvPreparer(
        tmp_path, kill=lambda: events.append("kill"), sealer=sealer, run_child=run_child)


JOB = {"job_id": "j", "modules": [{"name": "one"}, {"name": "two"}, {"name": "three"}]}


def test_missing_environments_are_built_killed_sealed_and_wiped(tmp_path):
    events, sealer = [], FakeSealer()
    children = {
        ("plan", "one"): {"label": "one 1.0.0", "key": KEY, "needs_environment": True,
                          "sealed": False},
        ("build", "one"): {"ok": True, "lines": ["installed"]},
        ("plan", "two"): {"label": "two", "key": OTHER, "needs_environment": True,
                          "sealed": True},
        ("plan", "three"): {"label": "three", "key": "", "needs_environment": False,
                            "sealed": False},
    }
    job = preparer(tmp_path, children, sealer, events).prepare(
        JOB, lambda: events.append("wipe"))
    assert events == ["plan:one", "build:one", "kill", "wipe", "plan:two", "plan:three"]
    assert sealer.sealed == [KEY]
    assert job["prepared_environments"] == [
        {"label": "one 1.0.0", "key": KEY, "sealed": True, "lines": ["installed"]}]
    assert "prepared_environments" not in JOB


def test_a_failed_build_is_not_sealed_and_the_job_still_runs(tmp_path):
    events, sealer = [], FakeSealer()
    children = {("plan", "one"): {"label": "one", "key": KEY, "needs_environment": True,
                                  "sealed": False},
                ("build", "one"): None,
                ("plan", "two"): None, ("plan", "three"): None}
    job = preparer(tmp_path, children, sealer, events).prepare(
        JOB, lambda: events.append("wipe"))
    assert sealer.sealed == []
    assert events[:4] == ["plan:one", "build:one", "kill", "wipe"]
    assert job["prepared_environments"][0]["sealed"] is False


def test_without_a_keeper_or_modules_nothing_runs(tmp_path):
    events = []
    assert preparer(tmp_path, {}, None, events).prepare(JOB, lambda: None) is JOB
    no_modules = {"job_id": "j", "modules": []}
    assert preparer(tmp_path, {}, FakeSealer(), events).prepare(no_modules, lambda: None) \
        is no_modules
    assert events == []


def test_a_child_result_must_be_a_small_regular_file(tmp_path):
    path = tmp_path / "prepare.json"
    path.write_text(json.dumps({"key": KEY}))
    assert env_prepare._read_result(path) == {"key": KEY}
    path.unlink()
    path.symlink_to(tmp_path / "elsewhere")
    assert env_prepare._read_result(path) is None
    path.unlink()
    path.write_text("x" * (env_prepare.MAX_RESULT_BYTES + 1))
    assert env_prepare._read_result(path) is None


def test_losing_the_locks_stops_the_executor(tmp_path):
    class Lost:
        def seal(self, key, source):
            raise sealing.SealError("gone")

    children = {("plan", "one"): {"label": "one", "key": KEY, "needs_environment": True,
                                  "sealed": False},
                ("build", "one"): {"ok": True, "lines": []}}
    with pytest.raises(sealing.SealError):
        preparer(tmp_path, children, Lost(), []).prepare(JOB, lambda: None)


def test_a_build_child_gets_no_plan_key(tmp_path, monkeypatch):
    monkeypatch.setenv("RUNNER_PLAN_KEY", "cGxhbi1rZXk=")
    monkeypatch.setenv("RUNNER_PLAN_KEY_FILE", "/keys/plan")
    monkeypatch.setenv("OTHER_SETTING", "kept")
    child = tmp_path / "child.py"
    child.write_text("import json, os, sys\n"
                     "payload = json.load(sys.stdin)\n"
                     "json.dump(dict(os.environ), open(payload['result_path'], 'w'))\n")
    state = tmp_path / "state"
    state.mkdir()
    seen = env_prepare.EnvPreparer(state, None, FakeSealer(), str(child))._spawn("plan", {}, {})
    assert seen["OTHER_SETTING"] == "kept"
    assert not {"RUNNER_PLAN_KEY", "RUNNER_PLAN_KEY_FILE"} & set(seen)


def test_the_build_child_is_undumpable_before_it_reads_the_job(monkeypatch):
    import handoff
    import worker

    events = []

    class Stdin:
        def read(self):
            events.append("read")
            return "{}"

    monkeypatch.setattr(handoff, "make_undumpable", lambda: events.append("undumpable"))
    monkeypatch.setattr(worker.sys, "stdin", Stdin())
    monkeypatch.setattr(env_prepare, "run_child", lambda *_args: 0)
    assert worker.prepare_env_from_stdin() == 0
    assert events == ["undumpable", "read"]
