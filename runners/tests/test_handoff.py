"""Claimer/executor handoff: the claimer only hands a job over once the
executor's previous job and its cleanup are done, and the executor runs each job once."""
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import handoff


class HandoffTests(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ, {"BENTRA_CLAIMER_UID": str(os.getuid())})
        env.start()
        self.addCleanup(env.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.handoff_dir, self.state_dir = root / "handoff", root / "state"
        self.workspace = root / "workspace"
        self.state_dir.mkdir()
        self.workspace.mkdir()
        self.jobs = [{"job_id": f"job-{n}", "attempt_token": f"tok-{n}"} for n in range(3)]
        self.ran, self.beats, self.events = [], [], []

    def claimer(self):
        queue = list(self.jobs)

        def claim():
            self.events.append("claim")
            return queue.pop(0) if queue else None

        return handoff.Claimer(claim, self.beats.append, self.handoff_dir, self.state_dir,
                               sleep=lambda s: time.sleep(0.01))

    def supervisor(self, run_job):
        return handoff.Supervisor(run_job, self.handoff_dir, self.state_dir,
                                  wipe_dirs=(self.workspace,), sleep=lambda s: time.sleep(0.01))

    def run_job(self, job):
        (self.workspace / "left-behind").write_text(job["job_id"])
        self.events.append(f"run:{job['job_id']}")
        time.sleep(0.05)
        self.ran.append(job["job_id"])
        return 0

    def serve_in_background(self, supervisor, once=False):
        result = {}
        thread = threading.Thread(target=lambda: result.setdefault("code",
                                                                   supervisor.serve(once)))
        thread.start()
        return thread, result

    def test_jobs_are_handed_over_one_at_a_time_and_cleaned_between(self):
        claimer = self.claimer()
        thread, _ = self.serve_in_background(self.supervisor(self.run_job))
        while claimer.run_once():
            self.assertEqual(list(self.workspace.iterdir()), [], "wiped before the next claim")
        claimer.stop()
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(self.ran, ["job-0", "job-1", "job-2"])
        # never a claim while a job runs
        self.assertEqual(self.events, ["claim", "run:job-0", "claim", "run:job-1",
                                       "claim", "run:job-2", "claim"])

    def test_prepare_runs_before_the_job_and_can_change_what_it_gets(self):
        seen = []

        def prepare(job, cleanup):
            (self.workspace / "from-prepare").write_text("x")
            cleanup()  # what a build leaves is wiped before the job's own process
            self.events.append(f"prepare:{job['job_id']}")
            return {**job, "prepared_environments": [{"key": "k"}]}

        def run_job(job):
            seen.append((job["prepared_environments"], list(self.workspace.iterdir())))
            return self.run_job(job)

        supervisor = handoff.Supervisor(
            run_job, self.handoff_dir, self.state_dir, wipe_dirs=(self.workspace,),
            sleep=lambda s: time.sleep(0.01), prepare=prepare)
        claimer = self.claimer()
        thread, _ = self.serve_in_background(supervisor)
        while claimer.run_once():
            pass
        claimer.stop()
        thread.join(5)
        self.assertEqual(self.events[:3], ["claim", "prepare:job-0", "run:job-0"])
        self.assertEqual(seen[0], ([{"key": "k"}], []))

    def test_the_plan_key_goes_from_the_claimer_to_the_job_that_needs_it_only(self):
        encrypted = {"plan_encryption": "runner"}
        self.jobs = [{"job_id": "job-0", "stack": encrypted},
                     {"job_id": "job-1", "stack": {"plan_encryption": "bentra"}},
                     {"job_id": "job-2", "runner_plan_key": "from-bentra"}]
        prepared, ran = [], []

        def prepare(job, _cleanup):
            prepared.append(job)
            on_disk = (self.handoff_dir / "ctl" / handoff.JOB_FILE).read_text()
            self.assertNotIn("cGxhbi1rZXk=", on_disk)  # withdrawn before any code runs
            return job

        supervisor = handoff.Supervisor(
            lambda job: ran.append(job) or 0, self.handoff_dir, self.state_dir,
            wipe_dirs=(self.workspace,), sleep=lambda s: time.sleep(0.01), prepare=prepare)
        with mock.patch.dict(os.environ, {"RUNNER_PLAN_KEY": "cGxhbi1rZXk="}):  # made up; gitleaks:allow
            claimer = self.claimer()
            thread, _ = self.serve_in_background(supervisor)
            while claimer.run_once():
                pass
            claimer.stop()
            thread.join(5)
        self.assertEqual([job.get("runner_plan_key") for job in ran], ["cGxhbi1rZXk=", None, None])
        self.assertTrue(all("runner_plan_key" not in job for job in prepared))

    def test_the_jobs_process_takes_the_key_out_of_the_job(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("RUNNER_PLAN_KEY", None)
            self.assertEqual(handoff.adopt_plan_key({"job_id": "a", "runner_plan_key": "k"}),
                             {"job_id": "a"})
            self.assertEqual(os.environ["RUNNER_PLAN_KEY"], "k")

    def test_an_instant_job_does_not_stall_the_claimer(self):
        claimer = self.claimer()
        thread, _ = self.serve_in_background(self.supervisor(lambda job: 0))
        started = time.monotonic()
        while claimer.run_once():
            pass
        claimer.stop()
        thread.join(5)
        self.assertLess(time.monotonic() - started, 5)

    def test_a_job_file_found_at_start_is_never_run(self):
        ctl = self.handoff_dir / "ctl"
        ctl.mkdir(parents=True)
        (ctl / handoff.LOCK_FILE).write_text("")
        (ctl / handoff.JOB_FILE).write_text(json.dumps(self.jobs[0]))  # a crash left it
        claimer = self.claimer()
        thread, _ = self.serve_in_background(self.supervisor(self.run_job))
        claimer._wait_ready()
        self.assertEqual((self.state_dir / handoff.DONE_FILE).read_text(), "job-0")
        claimer.stop()
        thread.join(5)
        self.assertEqual(self.ran, [])

    def test_a_renamed_control_dir_does_not_redirect_the_handoff(self):
        claimer = self.claimer()
        thread, _ = self.serve_in_background(self.supervisor(self.run_job))
        claimer._wait_ready()
        ctl = self.handoff_dir / "ctl"
        os.rename(ctl, self.handoff_dir / "moved")  # what a step could do to the shared root
        ctl.mkdir()
        (ctl / handoff.LOCK_FILE).write_text("")
        self.assertTrue(claimer.run_once())  # still through the real directory
        self.assertEqual(self.ran, ["job-0"])
        self.assertFalse((ctl / handoff.JOB_FILE).exists())
        claimer.stop()
        thread.join(5)

    def test_supervisor_refuses_a_control_dir_it_could_have_planted(self):
        os.environ["BENTRA_CLAIMER_UID"] = str(os.getuid() + 1)
        (self.handoff_dir / "ctl").mkdir(parents=True)
        (self.handoff_dir / "ctl" / handoff.LOCK_FILE).write_text("")
        sup = self.supervisor(self.run_job)
        sleeps = []

        def sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) > 2:
                raise TimeoutError

        sup._sleep = sleep
        with self.assertRaises(TimeoutError):
            sup._open_control()

    def test_control_dir_is_not_writable_by_others(self):
        self.claimer()
        mode = (self.handoff_dir / "ctl").stat().st_mode & 0o777
        self.assertEqual(mode, 0o755)

    def test_a_fake_ack_left_by_a_step_is_wiped(self):
        def forging_job(job):
            (self.state_dir / handoff.ACK_FILE).write_text("job-1")  # what a step could do
            return self.run_job(job)

        claimer = self.claimer()
        thread, _ = self.serve_in_background(self.supervisor(forging_job))
        claimer.run_once()
        self.assertNotEqual((self.state_dir / handoff.ACK_FILE).read_text()
                            if (self.state_dir / handoff.ACK_FILE).exists() else "", "job-1")
        claimer.stop()
        thread.join(5)

    def test_the_job_is_gone_from_the_handoff_before_it_runs(self):
        """Steps and modules can read the file; the token opens secrets and the identity."""
        seen = []

        def look(job, _cleanup=None):
            seen.append((self.handoff_dir / "ctl" / handoff.JOB_FILE).read_text())
            return job if _cleanup else 0

        claimer = self.claimer()
        supervisor = handoff.Supervisor(look, self.handoff_dir, self.state_dir,
                                        wipe_dirs=(self.workspace,), prepare=look,
                                        sleep=lambda s: time.sleep(0.01))
        thread, _ = self.serve_in_background(supervisor)
        self.assertTrue(claimer.run_once())
        claimer.stop()
        thread.join(5)
        self.assertEqual(seen, ['{"job_id": "job-0"}'] * 2)

    def test_a_job_the_claimer_leaves_readable_is_not_run(self):
        ctl = self.handoff_dir / "ctl"
        ctl.mkdir(parents=True)
        (ctl / handoff.LOCK_FILE).write_text("")
        with mock.patch.object(handoff, "WITHDRAW_TIMEOUT_SECONDS", 0.05):
            thread, _ = self.serve_in_background(self.supervisor(self.run_job), once=True)
            while not (self.state_dir / handoff.READY_FILE).exists():
                time.sleep(0.01)
            tmp = ctl / "tmp"
            tmp.write_text(json.dumps(self.jobs[0]))
            tmp.rename(ctl / handoff.JOB_FILE)  # and no claimer answers the ack
            thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(self.ran, [])

    def test_heartbeats_while_the_job_runs(self):
        clock = iter(range(0, 10_000, 30))
        claimer = handoff.Claimer(lambda: self.jobs[0], self.beats.append, self.handoff_dir,
                                  self.state_dir, clock=lambda: next(clock),
                                  sleep=lambda s: time.sleep(0.01))
        slow = threading.Event()

        def slow_job(job):
            slow.wait(1)
            return 0

        thread, _ = self.serve_in_background(self.supervisor(slow_job), once=True)
        threading.Timer(0.3, slow.set).start()
        claimer.run_once()
        thread.join(5)
        self.assertTrue(self.beats)
        self.assertEqual(self.beats[0]["job_id"], "job-0")

    def test_one_job_pod_stops_when_nothing_is_queued(self):
        self.jobs = []
        claimer = self.claimer()
        thread, result = self.serve_in_background(self.supervisor(self.run_job), once=True)
        self.assertFalse(claimer.run_once(stop_when_idle=True))
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(self.ran, [])

    def test_unreadable_or_repeated_job_files_are_not_run(self):
        sup = self.supervisor(self.run_job)
        ctl = self.handoff_dir / "ctl"
        ctl.mkdir(parents=True)
        (ctl / handoff.JOB_FILE).write_text("{not json")
        sup._ctl = os.open(ctl, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, sup._ctl)
        self.assertIsNone(sup._take(None))
        (ctl / handoff.JOB_FILE).write_text(json.dumps({"job_id": "job-0"}))
        self.assertIsNone(sup._take("job-0"))
        self.assertEqual(sup._take(None), {"job_id": "job-0"})

    def test_kill_is_skipped_outside_a_container(self):
        self.assertNotEqual(os.getpid(), 1)
        handoff.kill_everything_else()  # must not signal the test runner's other processes

    def test_wipe_keeps_the_mount_point_and_leaves_links_alone(self):
        target = self.state_dir / "outside"
        target.write_text("keep")
        (self.workspace / "sub").mkdir()
        (self.workspace / "sub" / "f").write_text("x")
        os.symlink(target, self.workspace / "link")
        handoff.wipe(self.workspace)
        self.assertTrue(self.workspace.is_dir())
        self.assertEqual(list(self.workspace.iterdir()), [])
        self.assertEqual(target.read_text(), "keep")


if __name__ == "__main__":
    unittest.main()


class HardeningTests(HandoffTests):
    """What a step may plant or kill, and what the other side makes of it."""

    def test_planted_fifo_or_device_link_does_not_block_or_flood_the_claimer(self):
        os.mkfifo(self.state_dir / handoff.ACK_FILE)
        os.symlink("/dev/zero", self.state_dir / handoff.DONE_FILE)
        (self.state_dir / handoff.READY_FILE).write_text("x" * 10_000)
        self.assertIsNone(handoff._state_file(self.state_dir, handoff.ACK_FILE))
        self.assertIsNone(handoff._state_file(self.state_dir, handoff.DONE_FILE))
        self.assertEqual(len(handoff._state_file(self.state_dir, handoff.READY_FILE)),
                         handoff.MAX_STATE_BYTES)

    def test_read_only_trees_are_wiped(self):
        tree = self.workspace / "gomod" / "pkg"
        tree.mkdir(parents=True)
        (tree / "f").write_text("x")
        os.chmod(tree, 0o555)
        os.chmod(self.workspace / "gomod", 0o555)
        handoff.wipe(self.workspace)
        self.assertEqual(list(self.workspace.iterdir()), [])

    def test_a_restarted_claimer_finds_the_executor_ready_after_a_job(self):
        claimer = self.claimer()
        thread, _ = self.serve_in_background(self.supervisor(self.run_job))
        self.assertTrue(claimer.run_once())
        self.jobs = self.jobs[1:]  # Bentra never hands out the same attempt twice
        restarted = self.claimer()
        self.assertTrue(restarted.run_once())
        restarted.stop()
        thread.join(5)
        self.assertEqual(self.ran, ["job-0", "job-1"])

    def test_claimer_moves_on_when_the_executor_dies_mid_job(self):
        ticks = iter(range(0, 100_000, 10))
        claimer = handoff.Claimer(lambda: self.jobs[0], self.beats.append, self.handoff_dir,
                                  self.state_dir, clock=lambda: next(ticks),
                                  sleep=lambda s: None)
        (self.state_dir / handoff.READY_FILE).write_text("")
        (self.state_dir / handoff.ACK_FILE).write_text("job-0")  # taken, then the executor died
        self.assertTrue(claimer.run_once())  # returns instead of waiting forever
