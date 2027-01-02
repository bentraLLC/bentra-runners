"""Cancelling a run: how the runner hears it (iac/cancel.py, log_publisher.py), what a step does
and what the job reports."""
import threading
import time
from unittest.mock import MagicMock, patch

import pytest
import requests

import log_publisher as lp
import masking
from iac.cancel import CancelSignal, asker
from iac.errors import AttemptClosed
from test_iac_step import Harness
from test_iac_worker import APPLY_OPERATION, InfrastructureHarness
from test_log_publisher import _make_publisher, _ok_response


@pytest.fixture(autouse=True)
def clean_masks():
    masking.clear_active()
    yield
    masking.clear_active()


def _session(status=200, body=None, error=None):
    session = MagicMock()
    session.get.side_effect = error
    session.get.return_value = MagicMock(status_code=status, json=lambda: body)
    return session


def test_only_a_plain_yes_from_bentra_counts():
    session = _session(body={"cancel": True})
    assert asker("https://api/", session, "job-1")() is True
    assert session.get.call_args.args == ("https://api/api/v1/runner/runs/job-1/cancellation/",)
    for quiet in (_session(body={"cancel": False}), _session(409, {"cancel": True}),
                  _session(404, {}), _session(body=["cancel"]), _session(body={"cancel": "true"}),
                  _session(error=requests.ConnectionError("down"))):
        assert asker("https://api", quiet, "job-1")() is False


def test_it_polls_until_it_hears_and_then_stops():
    answers = iter([False, False, True])
    asked = []
    signal = CancelSignal(lambda: asked.append(1) or next(answers), interval=0.01)
    signal.start()
    for _ in range(200):
        if signal.is_set():
            break
        time.sleep(0.01)
    signal.stop()
    assert signal.is_set() and len(asked) == 3
    idle = CancelSignal(lambda: False, interval=30)
    idle.start()
    started = time.monotonic()
    idle.stop()
    assert time.monotonic() - started < 2 and not idle.is_set()


def test_a_log_answer_carries_it():
    heard = MagicMock()
    publisher = _make_publisher(MagicMock(return_value=_ok_response()))
    publisher._on_cancel = heard
    publisher.publish_line("Plan", "stdout", "one", step_index=1)
    with patch.object(lp.RunnerSession, "post", MagicMock(return_value=_ok_response())):
        publisher._flush_batch()
    heard.assert_not_called()
    publisher.publish_line("Plan", "stdout", "two", step_index=1)
    answer = _ok_response({"ok": True, "cancel": True})
    with patch.object(lp.RunnerSession, "post", MagicMock(return_value=answer)):
        publisher._flush_batch()
    heard.assert_called_once()


def _cancellable(tmp_path):
    harness = Harness(tmp_path)
    harness.cancel = harness.iac._cancel = CancelSignal()
    return harness


def test_cancelled_while_planning_uploads_nothing(tmp_path):
    harness = _cancellable(tmp_path)
    harness.engine.set("sleep_plan", "30")
    threading.Timer(0.8, harness.cancel.set).start()
    result = harness.run(0)
    assert (result["status"], result["cancelled"]) == ("failed", True)
    assert "cancelled during plan" in harness.text("stderr")
    assert harness.api.uploads == [] and harness.leftovers() == ["main.tf"]


def test_cancelled_while_applying_still_reports_the_inventory(tmp_path):
    harness = _cancellable(tmp_path)
    assert harness.run(0)["status"] == "success"
    harness.engine.set("sleep_apply", "30")
    threading.Timer(0.8, harness.cancel.set).start()
    result = harness.run(1)
    assert (result["status"], result["cancelled"]) == ("failed", True)
    assert harness.api.inventories[0]["serial"] == 7


def test_a_download_refused_because_of_the_cancel_is_a_cancel(tmp_path):
    for asked in (True, False):
        harness = Harness(tmp_path / str(asked))
        assert harness.run(0)["status"] == "success"
        harness.iac._cancel = CancelSignal(lambda answer=asked: answer)
        harness.api.download_plan = MagicMock(side_effect=AttemptClosed("over"))
        result = harness.run(1)
        assert (result["status"], result["cancelled"]) == ("failed", asked)


def test_a_shutdown_interrupts_the_engine_and_says_so(tmp_path):
    harness = _cancellable(tmp_path)
    assert harness.run(0)["status"] == "success"
    going = threading.Event()
    harness.iac._cancel = CancelSignal(shutting_down=going.is_set)
    harness.engine.set("sleep_apply", "30")
    threading.Timer(0.8, going.set).start()
    result = harness.run(1)
    assert (result["status"], result["cancelled"]) == ("failed", True)
    assert "The runner was shut down during apply" in harness.text("stderr")
    assert len(harness.api.inventories) == 1


def test_a_cancel_counts_before_a_shutdown():
    signal = CancelSignal(shutting_down=lambda: True)
    assert signal.is_set() and signal.by_shutdown()
    signal.set()
    assert signal.is_set() and not signal.by_shutdown()


class CancelledJobTests(InfrastructureHarness):
    def test_a_run_its_runner_had_to_leave_is_failed_not_cancelled(self):
        with patch("worker._must_wind_down", lambda: True):
            posted = self.run_job(self.job())
        self.assertEqual((posted["status"], posted["error"]),
                         ("failed", "The runner was shut down before the run finished"))
        self.assertEqual(self.executed(), [])

    def test_a_cancelled_step_ends_the_job(self):
        run = self.iac.execute.side_effect
        self.iac.execute.side_effect = lambda *args: {**run(*args), "status": "failed",
                                                      "cancelled": True}
        steps = [*APPLY_OPERATION, {"name": "Always", "if": "always()", "run": "echo later"}]
        posted = self.run_job(self.job(steps=steps))
        self.assertEqual((posted["status"], posted["error"]), ("cancelled", ""))
        self.assertEqual(self.executed(), ["plan"])
        self.assertNotIn("cancelled", posted["steps"][-1])
        self.executor.execute_step.assert_not_called()
        self.assertEqual(self.publisher.close.call_args.kwargs, {"status": "cancelled"})
        self.assertTrue(self.runner.last_job_success)

    def test_a_cancel_after_the_plan_never_reaches_the_approval(self):
        run = self.iac.execute.side_effect

        def heard_meanwhile(*args):
            self.built.kwargs["cancel"].set()
            return run(*args)

        self.iac.execute.side_effect = heard_meanwhile
        posted = self.run_job(self.job())
        self.assertEqual(posted["status"], "cancelled")
        self.assertNotIn("paused", posted)
