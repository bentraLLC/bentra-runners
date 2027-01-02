"""iac/unsaved_state.py: the state an apply could not write is stored by the runner."""
import json

import pytest

import masking
from fake_bentra import FakeBentra
from iac import unsaved_state
from iac_fakes import http_stack
from test_iac_step import Harness

STATE = {"version": 4, "serial": 8, "lineage": "lin-1", "resources": [],
         "outputs": {"token": {"value": "in-the-state-1", "sensitive": True}}}
CUSTOMER = {"type": "s3", "config": {"bucket": "example-state", "key": "dev.tfstate"}}


@pytest.fixture
def bentra():
    server = FakeBentra()
    server.attempts["job-1"] = {"token": "t", "password": "state-password-abc"}
    server.state = {**STATE, "serial": 7}
    yield server
    server.close()
    masking.clear_active()


@pytest.fixture
def waits(monkeypatch):
    found = []
    monkeypatch.setattr(unsaved_state, "_sleep", found.append)
    return found


def failed_apply(tmp_path, bentra, state=STATE, stack=None):
    h = Harness(tmp_path, stack=stack)
    h.iac._bentra_url = bentra.url
    h.run(0)
    h.engine.set("unsaved_state", state)
    h.engine.set("fail_apply", "1")
    result = h.run(1)
    assert result["status"] == "failed"
    assert "in-the-state-1" not in h.text()
    return h


def test_the_state_is_stored_under_a_lock_that_is_released(tmp_path, bentra, waits):
    h = failed_apply(tmp_path, bentra)
    assert bentra.state == STATE and bentra.lock is None and waits == []
    assert "The state of this apply is saved." in h.text("stdout") and not h.iac.state_unsaved
    assert "errored.tfstate" not in h.leftovers()
    assert len(h.api.inventories) == 1


def test_a_lock_the_engine_could_not_release_is_used_and_released(tmp_path, bentra, waits):
    bentra.lock = {"ID": "engine-lock", "Operation": "OperationTypeApply"}
    failed_apply(tmp_path, bentra)
    assert bentra.state == STATE and bentra.lock is None


def test_a_lock_that_is_not_this_attempts_is_left_alone(tmp_path, bentra, waits):
    bentra.lock = {"ID": "engine-lock"}
    bentra.state_answers = [(409, {})]  # no lock info: nothing to retry under
    h = failed_apply(tmp_path, bentra)
    assert bentra.state["serial"] == 7 and bentra.lock == {"ID": "engine-lock"}
    assert "THE STATE OF THIS APPLY WAS NOT SAVED" in h.text("stderr")
    assert h.iac.state_unsaved


def test_outages_and_rate_limits_are_waited_out(tmp_path, bentra, waits):
    bentra.state_answers = [(503, {}), (429, {"Retry-After": "45"}), (502, {})]
    failed_apply(tmp_path, bentra)
    assert bentra.state == STATE and waits == [2, 45, 8]


def test_a_write_whose_answer_was_lost_counts_as_saved(tmp_path, bentra, waits):
    bentra.state = json.loads(json.dumps(STATE))
    bentra.state_answers = [(409, {})]
    h = failed_apply(tmp_path, bentra)
    assert "The state of this apply is saved." in h.text("stdout")


def test_a_refused_state_is_said_loudly_and_the_file_stays(tmp_path, bentra, waits):
    bentra.state = {**STATE, "serial": 9}
    h = failed_apply(tmp_path, bentra)
    assert bentra.state["serial"] == 9 and waits == []
    assert "THE STATE OF THIS APPLY WAS NOT SAVED: Bentra answered HTTP 409" in h.text("stderr")
    assert "errored.tfstate" in h.leftovers()


def test_it_gives_up_when_time_is_up(tmp_path, bentra, waits, monkeypatch):
    monkeypatch.setattr(unsaved_state, "SAVE_SECONDS", 5.0)
    monkeypatch.setattr(unsaved_state, "MAX_WAIT", 6.0)
    bentra.state_down = True
    h = failed_apply(tmp_path, bentra)
    assert waits == [2, 4] and "NOT SAVED: Bentra answered HTTP 503." in h.text("stderr")


def test_an_attempt_that_can_no_longer_lock_still_offers_its_state(tmp_path, bentra, waits):
    bentra.attempt_over = True
    failed_apply(tmp_path, bentra)
    assert bentra.state == STATE


def test_a_file_from_the_repository_is_never_stored(tmp_path, bentra, waits):
    h = Harness(tmp_path)
    h.iac._bentra_url = bentra.url
    (h.infra / "errored.tfstate").write_text(json.dumps({**STATE, "serial": 99}))
    h.run(0)
    h.engine.set("fail_apply", "1")
    h.run(1)
    assert bentra.state["serial"] == 7 and "THE STATE" not in h.text()


def test_a_customers_backend_gets_it_from_the_engine(tmp_path, bentra, waits, monkeypatch):
    monkeypatch.setenv("RUNNER_PLAN_KEY", "MDEyMzQ1Njc4OTAxMjM0NTY3ODkwMTIzNDU2Nzg5MDE=")
    stack = {**http_stack(), "backend": CUSTOMER, "plan_encryption": "runner"}
    h = failed_apply(tmp_path, bentra, stack=stack)
    assert ["state", "push", "-lock-timeout=60s", "errored.tfstate"] in h.engine.commands()
    assert bentra.state["serial"] == 7 and waits == []
    assert "The state of this apply is saved." in h.text("stdout")


def test_a_customers_backend_that_stays_away_is_tried_three_times(
        tmp_path, bentra, waits, monkeypatch):
    monkeypatch.setenv("RUNNER_PLAN_KEY", "MDEyMzQ1Njc4OTAxMjM0NTY3ODkwMTIzNDU2Nzg5MDE=")
    h = Harness(tmp_path, stack={**http_stack(), "backend": CUSTOMER, "plan_encryption": "runner"})
    h.run(0)
    h.engine.set("unsaved_state", STATE)
    h.engine.set("fail_apply", "1")
    h.engine.set("fail_state push", "1")
    h.run(1)
    assert waits == [5, 20] and "THE STATE OF THIS APPLY WAS NOT SAVED" in h.text("stderr")
