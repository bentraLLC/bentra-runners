"""Run one `github_workflow_dispatch` step: dispatch, record the GitHub run, wait, pass/fail.

Only a run that concludes `success` passes the step. The GitHub run link is reported as a
check as soon as it's known, so it survives a runner restart.
"""
import time

from github_client import AmbiguousDispatch, GitHubError, LOST_CONTACT_SECONDS, POLL_INTERVAL, TransientError
from github_dispatch import DispatchConfig

CHECK_NAME = "GitHub run"


class DispatchRun:
    def __init__(self, client, config: DispatchConfig, inputs: dict, *, timeout_seconds, log, publish_check,
                 clock=time.monotonic, sleep=time.sleep):
        self.client = client
        self.config = config
        self.inputs = inputs
        self.timeout_seconds = timeout_seconds
        self.log = log
        self.publish_check = publish_check
        self.clock = clock
        self.sleep = sleep

    def execute(self) -> tuple[str, str | None]:
        """Returns (status, error): status is success, failed or timeout."""
        cfg = self.config
        self.log(f"Dispatching {cfg.workflow} on {cfg.repo}@{cfg.ref} with {len(self.inputs)} input(s)")
        try:
            run = self.client.dispatch(cfg.repo, cfg.workflow, cfg.ref, self.inputs)
        except AmbiguousDispatch as e:
            return "failed", (
                f"The dispatch outcome is unknown ({e}); it was not retried to avoid a duplicate run. "
                f"Check https://github.com/{cfg.repo}/actions/workflows/{cfg.workflow}"
            )
        except GitHubError as e:
            return "failed", str(e)

        if run.run_id is None:
            if cfg.wait:
                return "failed", (
                    "GitHub accepted the dispatch but returned no run id (older GitHub Enterprise "
                    "Server?), so Bentra can't wait for it. Set `wait: false`."
                )
            self.log("Dispatched; this GitHub server doesn't return run ids")
            return "success", None

        url = run.html_url or f"https://github.com/{cfg.repo}/actions/runs/{run.run_id}"
        self.publish_check("info", f"Dispatched {cfg.repo} {cfg.workflow}@{cfg.ref}", self._details(run.run_id, url))
        self.log(f"GitHub run: {url}")
        if not cfg.wait:
            return "success", None
        return self._wait(run.run_id, url)

    def _details(self, run_id, url, **extra) -> dict:
        cfg = self.config
        return {"provider": "github_actions", "repo": cfg.repo, "workflow": cfg.workflow,
                "ref": cfg.ref, "run_id": run_id, "url": url, **extra}

    def _wait(self, run_id, url) -> tuple[str, str | None]:
        cfg = self.config
        deadline = self.clock() + self.timeout_seconds
        last_status = None
        failing_since = None
        while True:
            if self.clock() >= deadline:
                cancelled = self.client.cancel(cfg.repo, run_id)
                self.log("Cancelled the GitHub run" if cancelled else "Couldn't cancel the GitHub run")
                self.publish_check("failed", f"Timed out after {self.timeout_seconds // 60} min",
                                   self._details(run_id, url, conclusion="timed_out"))
                return "timeout", f"GitHub run didn't finish within {self.timeout_seconds} seconds"
            pause = POLL_INTERVAL
            try:
                run = self.client.get_run(cfg.repo, run_id)
                failing_since = None
            except TransientError as e:
                failing_since = failing_since or self.clock()
                if self.clock() - failing_since > LOST_CONTACT_SECONDS:
                    return "failed", f"Lost contact with GitHub: {e}. The run continues at {url}"
                self.log(f"GitHub unavailable, retrying: {e}")
                pause = max(POLL_INTERVAL, e.retry_after or 0)
            except GitHubError as e:
                return "failed", str(e)
            else:
                status = run.get("status")
                if status != last_status:
                    self.log(f"GitHub run is {status}")
                    last_status = status
                if status == "completed":
                    return self._conclude(run, run_id, url)
            self.sleep(max(0, min(pause, deadline - self.clock())))

    def _conclude(self, run, run_id, url) -> tuple[str, str | None]:
        conclusion = run.get("conclusion") or "unknown"
        details = self._details(run_id, url, conclusion=conclusion)
        if conclusion == "success":
            self.publish_check("passed", "GitHub run succeeded", details)
            return "success", None
        self.publish_check("failed", f"GitHub run concluded: {conclusion}", details)
        return "failed", f"GitHub run concluded '{conclusion}': {url}"
