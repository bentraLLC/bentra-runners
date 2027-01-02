#!/usr/bin/env python
import json
import os
import random
import shlex
import socket
import subprocess
import tempfile
import shutil
import signal
import time
import logging
import sys
import threading
import uuid
import argparse
from datetime import datetime, timezone
from pathlib import Path
import yaml

import requests

from checks import parse_check_line
from log_publisher import LogPublisher  # noqa: F401  (re-exported; tests patch worker.LogPublisher)
from secrets_client import SecretsClient
import datasets as job_datasets
from step_plan import (
    KIND_DEPENDENCY, KIND_GITHUB_DISPATCH, KIND_OUTPUTS, KIND_WORKFLOW, SETUP_STEP_NAME,
    build_step_plan, first_workflow_index,
)
from form_values import env_value
from input_env import input_env_name, variable_env_name
from step_env import uninstalled_dependency_notices, user_install_env
import github_auth
import github_dispatch
from github_client import GitHubClient
from github_step import CHECK_NAME as GITHUB_CHECK_NAME, DispatchRun
from control_plane_health import ConnectivityTracker, api_url_problem
from http_retry import RunnerSession
import approval_step
import capabilities
import image_tools
from iac import api as iac_api, cancel as iac_cancel, engines as iac_engines, spec as iac_spec
from iac.plan_bundle import PLAN_KEY_ENV
from iac.step import InfrastructureSteps
import conditions
import masking
import module_expressions
import module_step
import step_outputs
import stack_step
import step_types
import runtime_credential
from runtime_credential import CredentialClient, StepCredential
import trigger_workflow
from masking import mask, mask_steps
from module_env import BuildContext
from module_manager import ModuleManager, default_cache_dir
from proc import kill_group
from snapshot_client import SnapshotClient, SnapshotError, default_cache
from vcs_credentials_client import VCSCredentialsClient
from workflow_trigger_client import WorkflowTriggerClient

# Exit codes for ephemeral mode
EXIT_SUCCESS = 0
EXIT_JOB_FAILURE = 1
EXIT_INFRASTRUCTURE = 2
EXIT_NO_MESSAGE = 3

# Configure logging
_log_level = getattr(logging, os.environ.get('LOG_LEVEL', 'INFO').upper(), None)
logging.basicConfig(
    level=_log_level if isinstance(_log_level, int) else logging.INFO,  # a typo isn't fatal
    format='%(asctime)s - %(name)s - %(levelname)s - %(job)s%(message)s'
)
# The job's secret values never reach the console (pod logs) either.
masking.install_console_masking()


class JobContextFilter(logging.Filter):
    """Puts the job being processed on every console line, so one job's lines can be
    picked out of a runner's log."""

    job_id = ""

    def filter(self, record: logging.LogRecord) -> bool:
        record.job = f"[job {self.job_id}] " if self.job_id else ""
        return True


_job_context = JobContextFilter()
for _handler in logging.getLogger().handlers:
    _handler.addFilter(_job_context)
logger = logging.getLogger(__name__)

# Configuration from environment variables
BENTRA_API_URL = os.environ.get('BENTRA_API_URL', '').rstrip('/')
BENTRA_RUNNER_TOKEN = os.environ.get('BENTRA_RUNNER_TOKEN', '')
_tls_verify_raw = os.environ.get('BENTRA_TLS_VERIFY', 'true').lower()
BENTRA_TLS_VERIFY = _tls_verify_raw not in ('false', '0', 'no')
EXECUTION_TIMEOUT = int(os.environ.get('EXECUTION_TIMEOUT', 1800))  # 30 minutes
STEP_TIMEOUT = int(os.environ.get('STEP_TIMEOUT', 300))  # 5 minutes
# Backoff 2, 4, 8, 16, 32, 60, 60, 60 s: about four minutes, for a Bentra deploy or outage. A
# lost completion leaves the run "running" until Bentra's reaper ends it.
COMPLETION_ATTEMPTS = 9
COMPLETION_MAX_WAIT = 60

# Log streaming configuration
LOG_STREAMING_ENABLED = os.environ.get('LOG_STREAMING_ENABLED', 'true').lower() == 'true'

# Workflow definition path when the job doesn't name one (must match the control plane).
DEFAULT_WORKFLOW_FILE_PATH = "workflow.yml"

# Where job workspaces are created. A step's .venv and node_modules land here, so the chart
# points it at the workspace volume rather than the smaller tmp one. Unset: the temp dir.
WORKSPACE_ROOT = os.environ.get("BENTRA_WORKSPACE_DIR") or None

# Every step runs under a strict shell: any failing command (including inside a
# pipe) fails the step, so a workflow can't silently continue past an error.
STEP_SHELL = ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c"]

# A step's output is streamed to Bentra line by line; the runner itself keeps only the
# start of it (the completion's stdout/stderr) and never an unbounded line in memory.
MAX_LINE_CHARS = 16384
KEPT_OUTPUT_CHARS = 10000

# Poll retries back off (with jitter) up to this, so a Bentra restart isn't met by every
# runner at once.
POLL_RETRY_BASE_SECONDS = 5
POLL_RETRY_MAX_SECONDS = 60

# Runner credentials that must never be visible to user-authored steps.
# RUNNER_PLAN_KEY encrypts saved plans (iac/plan_bundle.py): the runner reads it, no step
# or engine process inherits it.
PLAN_KEY_FILE_ENV = "RUNNER_PLAN_KEY_FILE"
_STEP_ENV_DENYLIST = {"BENTRA_RUNNER_TOKEN", "BENTRA_PREFETCHED_JOB",
                      "BENTRA_PREFETCHED_JOB_FILE", PLAN_KEY_ENV, PLAN_KEY_FILE_ENV}
_STEP_ENV_DENY_PREFIXES = ("OPENBAO_", "BAO_", "VAULT_")


def _write_private(path, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    os.fchmod(fd, 0o600)  # an existing file keeps its old mode through O_CREAT
    with os.fdopen(fd, "w") as f:
        f.write(text)


def child_env_base() -> dict:
    """Copy of the runner's environment with runner/secret-store credentials removed."""
    return {
        k: v
        for k, v in os.environ.items()
        if k not in _STEP_ENV_DENYLIST and not k.startswith(_STEP_ENV_DENY_PREFIXES)
    }

__version__ = os.getenv("RUNNER_VERSION", "dev")

VARIABLES_FILE = "bento_variables.json"
ATTEMPT_TOKEN_HEADER = "X-Attempt-Token"
STEP_OUTPUTS_FILE = "bento_step_outputs.json"

RUNNER_INSTANCE_ID = os.environ.get("HOSTNAME", socket.gethostname())
RUNNER_NAME: str = os.environ.get("BENTRA_RUNNER_NAME", "") or RUNNER_INSTANCE_ID
RUNNER_LABELS: str = os.environ.get("BENTRA_RUNNER_LABELS", "")

# Shared by the poll loop (records outcomes) and the health server's /ready
# handler (reads live state) — see control_plane_health.py.
_connectivity = ConnectivityTracker()

# Set by SIGTERM/SIGINT: stop claiming jobs, finish the one in progress, exit 0. Python is
# PID 1 in the container, which ignores SIGTERM unless a handler is installed.
_stopping = threading.Event()
_stopped_at: float | None = None
_wind_down = threading.Event()  # told to this job's process by the executor's supervisor

# Seconds between SIGTERM and SIGKILL, as the platform was told (the chart sets it). 0: unknown,
# and a job then runs until it is done or killed.
TERMINATION_GRACE_SECONDS = int(os.environ.get("BENTRA_TERMINATION_GRACE_SECONDS") or 0)
# Kept for stopping an engine (two minutes), storing its state and reporting the job.
WIND_DOWN_SECONDS = 300


def _must_wind_down() -> bool:
    """Whether what is left before SIGKILL is only enough to stop the job in good order."""
    if _wind_down.is_set():
        return True
    if not TERMINATION_GRACE_SECONDS or _stopped_at is None:
        return False
    kept = min(WIND_DOWN_SECONDS, TERMINATION_GRACE_SECONDS / 2)
    return time.monotonic() - _stopped_at >= TERMINATION_GRACE_SECONDS - kept


def _request_wind_down(_signum, _frame) -> None:
    logger.warning("The runner is about to be killed: stopping this job")
    _wind_down.set()


def _request_stop(signum, _frame) -> None:
    global _stopped_at
    if not _stopping.is_set():
        _stopped_at = time.monotonic()
        logger.info(
            f"Received {signal.Signals(signum).name}: claiming no new jobs; "
            "the job in progress (if any) runs to completion"
        )
    _stopping.set()


def _report_health(status: str, mode: str = "continuous", job_id: str | None = None) -> None:
    """Report runner presence to Bentra control plane. Best-effort — never blocks execution."""
    if not BENTRA_API_URL or not BENTRA_RUNNER_TOKEN:
        return
    try:
        requests.post(
            f"{BENTRA_API_URL}/api/v1/runner/health/",
            json={
                "instance_id": RUNNER_INSTANCE_ID,
                "runner_name": RUNNER_NAME,
                "runner_labels": RUNNER_LABELS,
                "capabilities": capabilities.detect(),
                "version": __version__,
                "mode": mode,
                "status": status,
                "job_id": str(job_id) if job_id else None,
            },
            headers={"Authorization": f"Bearer {BENTRA_RUNNER_TOKEN}"},
            timeout=5,
        )
    except Exception:
        pass


class ActiveHeartbeat:
    """Renews the runner's active lease every 45s while a job is executing.

    Sends PUT /api/v1/runner/heartbeat/ so Bentra knows the runner is still alive
    even during long-running jobs where the poll loop is paused.
    """

    INTERVAL = 45

    def __init__(self, session: requests.Session, api_url: str, instance_id: str, version: str, job_id: str):
        self._session = session
        self._url = f"{api_url}/api/v1/runner/heartbeat/"
        self._payload = {"instance_id": instance_id, "runner_name": RUNNER_NAME, "version": version, "job_id": job_id}
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True, name="heartbeat")

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5)

    def _run(self) -> None:
        while not self._stop.wait(self.INTERVAL):
            try:
                self._session.put(self._url, json=self._payload, timeout=5)
            except Exception:
                pass


class StructuredLogger:
    """JSON structured logger for audit and observability"""

    def __init__(self, name, execution_id=None, workflow_id=None, request_id=None, run_id=None):
        self.logger = logging.getLogger(name)
        self.execution_id = execution_id
        self.workflow_id = workflow_id
        self.request_id = request_id
        self.run_id = run_id
        self.correlation_id = str(uuid.uuid4())

    def _format_log(self, level, message, extra=None):
        """Format log as JSON structure"""
        log_entry = {
            "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "level": level,
            "message": message,
            "logger": self.logger.name,
            "correlation_id": self.correlation_id,
        }

        # Add execution context
        if self.execution_id:
            log_entry["execution_id"] = str(self.execution_id)
        if self.workflow_id:
            log_entry["workflow_id"] = str(self.workflow_id)
        if self.request_id:
            log_entry["request_id"] = str(self.request_id)
        if self.run_id:
            log_entry["run_id"] = str(self.run_id)

        # Add extra fields
        if extra:
            log_entry.update(extra)

        # Masked before encoding: JSON escaping would hide a secret from the console filter.
        return json.dumps(masking.mask_value(log_entry, masking.active()))

    def info(self, message, **extra):
        self.logger.info(self._format_log("INFO", message, extra))

    def warning(self, message, **extra):
        self.logger.warning(self._format_log("WARNING", message, extra))

    def error(self, message, **extra):
        self.logger.error(self._format_log("ERROR", message, extra))

    def debug(self, message, **extra):
        self.logger.debug(self._format_log("DEBUG", message, extra))

    def audit(self, action, **extra):
        """Log audit event"""
        audit_entry = {
            "event_type": "audit",
            "action": action,
            **extra
        }
        self.logger.info(self._format_log("AUDIT", f"Audit: {action}", audit_entry))

    def security_audit(self, event, **extra):
        """Log security-relevant event"""
        security_entry = {
            "event_type": "security_audit",
            "security_event": event,
            **extra
        }
        self.logger.warning(self._format_log("SECURITY", f"Security: {event}", security_entry))


def _version_listed(listing: str, version) -> bool:
    """Whether `tfenv list` / `tofuenv list` output has exactly this version: its lines
    look like "* 1.5.5 (set by ...)" or "  1.6.0"."""
    wanted = str(version)
    return any(line.replace("*", " ").split()[:1] == [wanted] for line in listing.splitlines())


class ToolVersionManager:
    """Manages tool version switching using version managers (tfenv, tofuenv)"""

    def __init__(self):
        self.tfenv_path = "/opt/tfenv/bin/tfenv"
        self.tofuenv_path = "/opt/tofuenv/bin/tofuenv"
        self.current_terraform_version = None
        self.current_opentofu_version = None

    def set_terraform_version(self, version) -> bool:
        """Select a Terraform version with tfenv (installing it if needed)."""
        if self._select("Terraform", self.tfenv_path, version):
            self.current_terraform_version = version or self.current_terraform_version
            return True
        return False

    def set_opentofu_version(self, version) -> bool:
        """Select an OpenTofu version with tofuenv (installing it if needed)."""
        if self._select("OpenTofu", self.tofuenv_path, version):
            self.current_opentofu_version = version or self.current_opentofu_version
            return True
        return False

    def _select(self, tool: str, manager: str, version) -> bool:
        if not version:
            logger.info(f"No {tool} version specified, using default")
            return True
        version = str(version)
        try:
            logger.info(f"Setting {tool} version to {version}")
            listing = subprocess.run(
                [manager, "list"], capture_output=True, text=True, timeout=10)
            if not _version_listed(listing.stdout, version):
                logger.info(f"Installing {tool} {version}")
                installed = subprocess.run(
                    [manager, "install", version], capture_output=True, text=True,
                    timeout=120)
                if installed.returncode != 0:
                    logger.error(f"Failed to install {tool} {version}: {installed.stderr}")
                    return False
            used = subprocess.run(
                [manager, "use", version], capture_output=True, text=True, timeout=10)
            if used.returncode != 0:
                logger.error(f"Failed to switch to {tool} {version}: {used.stderr}")
                return False
            logger.info(f"Successfully set {tool} version to {version}")
            return True
        except subprocess.TimeoutExpired:
            logger.error(f"Timeout setting {tool} version to {version}")
            return False
        except (OSError, subprocess.SubprocessError) as e:
            logger.error(f"Error setting {tool} version: {e}")
            return False

    def get_current_versions(self) -> dict:
        """The active tool versions, asked of the tools every time: a step can change the
        selection itself (`tfenv use`, a `.terraform-version` file)."""
        return {
            name: version
            for name, command in (("terraform", "terraform"), ("opentofu", "tofu"))
            if (version := self._tool_version(command)) is not None
        }

    @staticmethod
    def _tool_version(command: str):
        try:
            result = subprocess.run(
                [command, "version", "-json"], capture_output=True, text=True, timeout=5)
            if result.returncode == 0:
                return json.loads(result.stdout).get("terraform_version")
        except (OSError, subprocess.SubprocessError, ValueError, AttributeError):
            pass  # the tool isn't installed or didn't answer: no version to report
        return None


class WorkflowExecutor:
    """Handles execution of workflow steps"""

    def __init__(self, workspace_dir, form_data, workflow_config=None, timeout=EXECUTION_TIMEOUT, execution_id=None, workflow_id=None, openbao_secrets=None, log_publisher=None):
        self.workspace_dir = Path(workspace_dir)
        self.form_data = form_data
        self.workflow_config = workflow_config or {}
        self.timeout = timeout
        self.start_time = None
        self.tool_manager = ToolVersionManager()
        self.execution_id = execution_id
        self.workflow_id = workflow_id
        self.openbao_secrets = openbao_secrets or {}
        self.variables = {}  # env name -> value, "Treat as JSON" ones parsed (SecretsClient)
        self.log_publisher = log_publisher
        self.datasets_dir = None  # set by process_job when the workflow declares datasets
        self.inputs_dir = None  # set by process_job when the workflow reads other jobs' datasets
        self.step_outputs = None  # step id -> outputs of earlier steps
        self.credentials = None  # set by process_job: script steps call Bentra with it

        # Initialize structured logger with execution context
        self.logger = StructuredLogger(
            name="WorkflowExecutor",
            execution_id=execution_id,
            workflow_id=workflow_id
        )

    def _prepare_environment(self):
        """Prepare environment variables from form data"""
        env = child_env_base()
        env.update(user_install_env(env))

        # Inject BENTO_ system vars
        env['BENTO_EXECUTION_ID'] = str(self.execution_id or '')
        env['BENTO_WORKFLOW_ID'] = str(self.workflow_id or '')

        # Flatten form_data to UPPER_SNAKE_CASE env vars, under safe names only
        refused = []
        for key, value in self.form_data.items():
            name = input_env_name(key)
            if name is None:
                refused.append(str(key))
                continue
            env[name] = env_value(value)
        if refused:
            self.logger.warning(
                f"Inputs not exported as env vars (reserved or invalid names): "
                f"{', '.join(sorted(refused))}; read them from bento_inputs.json"
            )

        # Run variables override form_data (higher priority). Names a shell or the dynamic
        # loader would act on are never exported (input_env.variable_env_name); they stay
        # readable in bento_variables.json.
        for key, value in self.openbao_secrets.items():
            if variable_env_name(key) is not None:
                env[key] = str(value)  # already uppercased

        # Set after secrets so a secret can't redirect uploads or inputs.
        if self.datasets_dir:
            env['BENTRA_DATASETS'] = self.datasets_dir
        if self.inputs_dir:
            env['BENTRA_INPUTS'] = self.inputs_dir
        if self.variables:
            env['BENTRA_VARIABLES'] = str(self.workspace_dir / VARIABLES_FILE)
        if self.step_outputs is not None:
            env['BENTRA_STEP_OUTPUTS'] = str(self.workspace_dir / STEP_OUTPUTS_FILE)

        return env

    def _write_bento_files(self, env):
        """Write bento.env and bento_inputs.json to workspace for user automation."""
        import json as _json

        bento_keys = {k for k in env if k.startswith('BENTO_')}
        form_keys = {name for name in map(input_env_name, self.form_data) if name}

        # bento.env — sourceable bash file; values single-quoted so sourcing runs nothing
        lines = ['# Bentra form inputs']
        for key in sorted(form_keys):
            lines.append(f'{key}={shlex.quote(env.get(key, ""))}')
        lines.append('')
        lines.append('# Bentra system')
        for key in sorted(bento_keys):
            lines.append(f'{key}={shlex.quote(env.get(key, ""))}')
        lines.append('')

        # Owner-only: both hold password answers.
        _write_private(self.workspace_dir / 'bento.env', '\n'.join(lines))
        # bento_inputs.json — normalized form_data as typed JSON
        _write_private(self.workspace_dir / 'bento_inputs.json',
                       _json.dumps(self.form_data, indent=2))

        # bento_variables.json — every variable, "Treat as JSON" ones as real lists/objects.
        # Owner-only: it holds secret values (already in the step env).
        if self.variables:
            _write_private(self.workspace_dir / VARIABLES_FILE,
                           _json.dumps(self.variables, indent=2))

        # bento_step_outputs.json: what earlier steps returned, keyed by step id.
        # Owner-only: an output can be a secret.
        if self.step_outputs is not None:
            _write_private(self.workspace_dir / STEP_OUTPUTS_FILE,
                           _json.dumps(self.step_outputs, indent=2))

    def setup_workflow_tools(self):
        """Setup tool versions specified in workflow YAML"""
        tools_config = self.workflow_config.get("tools", {})

        results = {
            "terraform": None,
            "opentofu": None,
            "errors": []
        }

        self.logger.audit("configure_tools", tools_config=tools_config)

        # Set Terraform version if specified
        if "terraform_version" in tools_config:
            version = tools_config["terraform_version"]
            success = self.tool_manager.set_terraform_version(version)
            if success:
                results["terraform"] = version
                self.logger.audit("tool_version_set", tool="terraform", version=version)
            else:
                error_msg = f"Failed to set Terraform version {version}"
                results["errors"].append(error_msg)
                self.logger.error(f"Tool setup failed: {error_msg}")

        # Set OpenTofu version if specified
        if "opentofu_version" in tools_config:
            version = tools_config["opentofu_version"]
            success = self.tool_manager.set_opentofu_version(version)
            if success:
                results["opentofu"] = version
                self.logger.audit("tool_version_set", tool="opentofu", version=version)
            else:
                error_msg = f"Failed to set OpenTofu version {version}"
                results["errors"].append(error_msg)
                self.logger.error(f"Tool setup failed: {error_msg}")

        return results

    @staticmethod
    def _stream_pipe(pipe, log_fn, lines_out, publish_fn=None):
        """Read lines from a pipe and log each in real time. Only the first
        KEPT_OUTPUT_CHARS are accumulated, and a line longer than MAX_LINE_CHARS arrives
        in pieces: a step that prints without end can't exhaust the runner's memory."""
        kept = 0
        held = ""        # the end of an over-long line, kept back so no secret is cut in two
        in_long_line = False
        while True:
            piece = pipe.readline(MAX_LINE_CHARS)
            text = held + piece
            held = ""
            if not text:
                break
            if piece and not text.endswith('\n'):
                # More of this line follows (or the output ended without a line end, which
                # the next, empty, read settles).
                text, held = masking.split_for_masking(text, masking.active())
                if len(held) > 4 * MAX_LINE_CHARS:  # a "secret" longer than any piece
                    text, held = text + held, ""
                in_long_line = True
                if not text:
                    continue
            elif in_long_line:
                in_long_line = False
                if text == '\n':
                    continue  # only the line end of a line already sent in pieces
            line = text
            stripped = line.rstrip('\n')
            log_fn(stripped)
            if kept < KEPT_OUTPUT_CHARS:
                lines_out.append(line)
                kept += len(line)
            if publish_fn is not None:
                try:
                    publish_fn(stripped)
                except Exception:
                    pass  # best-effort
        pipe.close()

    def execute_step(
        self,
        step_name,
        step_command,
        step_config=None,
        step_timeout=STEP_TIMEOUT,
        step_index=None,
        step_kind=KIND_WORKFLOW,
        decision=None,
    ):
        """Execute a single workflow step under a strict shell, publishing
        step_start / step_check / step_end events around it. What the step writes to
        $BENTRA_OUTPUT_FILE becomes its outputs. ``decision`` is its ``if:`` result."""
        step_config = step_config or {}
        logger.info(f"Executing step: {step_name}")
        tool_error = self._apply_step_tool_versions(step_config)

        step_result = {
            "name": step_name,
            "index": step_index,
            "status": "success",
            "started_at": datetime.now(timezone.utc).isoformat(),
            "completed_at": None,
            "exit_code": 0,
            "stdout": "",
            "stderr": "",
            "checks": [],
            "continue_on_error": bool(step_config.get("continue_on_error", False)),
            "tool_versions": self.tool_manager.get_current_versions(),
        }
        self._publish_event({
            "type": "step_start",
            "index": step_index,
            "name": step_name,
            "kind": step_kind,
            "started_at": step_result["started_at"],
        })

        step_start_time = time.time()
        self._audit_step_start(step_name, step_command, step_timeout)

        descriptor, output_path = tempfile.mkstemp(prefix="step_output_")
        os.close(descriptor)
        try:
            if tool_error:
                self._fail_before_running(step_result, tool_error)
            else:
                self._run_step_process(
                    step_name, step_command, step_index, step_timeout, step_result,
                    output_path)
                self._collect_outputs(step_config, output_path, step_result)
        except Exception as e:
            step_result["status"] = "failed"
            step_result["exit_code"] = -1
            step_result["stderr"] = f"Exception during execution: {str(e)}"
            logger.exception(f"Exception executing step '{step_name}'")
            self.logger.audit(
                "step_exception", step=step_name, error=str(e),
                duration_seconds=time.time() - step_start_time,
            )
        finally:
            try:
                os.unlink(output_path)
            except OSError:
                pass

        self._apply_failed_checks(step_result)
        step_result["completed_at"] = datetime.now(timezone.utc).isoformat()
        event = {
            "type": "step_end",
            "index": step_index,
            "status": step_result["status"],
            "exit_code": step_result["exit_code"],
            "completed_at": step_result["completed_at"],
            "tool_versions": step_result["tool_versions"],
        }
        if step_result.get("outputs"):
            event["outputs"] = step_result["outputs"]
        if decision is not None:
            step_result["decision"] = event["decision"] = decision
        self._publish_event(event)
        return step_result

    def _fail_before_running(self, step_result, problem):
        step_result["status"] = "failed"
        step_result["exit_code"] = -1
        step_result["stderr"] = problem
        logger.error(f"Step '{step_result['name']}' not run: {problem}")
        if self.log_publisher is not None:
            self.log_publisher.publish_line(
                step_result["name"], "stderr", problem, step_index=step_result["index"])

    def _collect_outputs(self, step_config, output_path, step_result):
        """Read the step's output file. A file that can't be read fails a step that
        otherwise succeeded; a step that already failed keeps its own failure."""
        if step_result["status"] == "timeout":
            return
        outputs, problem = step_outputs.read(output_path)
        if problem:
            if step_result["status"] == "success":
                step_result["status"] = "failed"
                step_result["stderr"] = (step_result["stderr"] + "\n" + problem).strip()
                if self.log_publisher is not None:
                    self.log_publisher.publish_line(
                        step_result["name"], "stderr", problem, step_index=step_result["index"])
            return
        if not outputs:
            return
        step_result["outputs"] = masking.mask_value(outputs, masking.active())
        step_id = step_config.get("id")
        if isinstance(step_id, str) and self.step_outputs is not None:
            self.step_outputs[step_id] = outputs

    def _apply_step_tool_versions(self, step_config):
        """Switch to the step's tool versions. Returns what went wrong, or None."""
        tools = step_config.get("tools") or {}
        switches = (
            ("terraform", "terraform_version", self.tool_manager.set_terraform_version),
            ("opentofu", "opentofu_version", self.tool_manager.set_opentofu_version),
        )
        for tool, key, switch in switches:
            if key not in tools:
                continue
            if not switch(tools[key]):
                return f"Could not switch to {tool} {tools[key]}"
            self.logger.audit("tool_version_set", tool=tool, version=tools[key], scope="step")
        return None

    def _audit_step_start(self, step_name, step_command, step_timeout):
        import hashlib

        # Audit log command execution (hash only for security)
        command_hash = hashlib.sha256(step_command.encode()).hexdigest()[:16]
        self.logger.audit(
            "step_start", step=step_name, command_hash=command_hash, timeout_seconds=step_timeout
        )

    def _publish_event(self, payload):
        if self.log_publisher is None:
            return
        try:
            self.log_publisher.publish_event(payload)
        except Exception:
            logger.debug("Failed to publish %s event", payload.get("type"))

    def _make_publish_fn(self, step_name, step_index, stream, step_result):
        """Per-stream callback: publish the line and, on stdout, detect check lines."""
        if self.log_publisher is None and stream != "stdout":
            return None

        def publish(line):
            if stream == "stdout":
                check = parse_check_line(line)
                if check is not None:
                    step_result["checks"].append(check.to_payload())
                    self._publish_event({"type": "step_check", "index": step_index, "check": check.to_payload()})
            if self.log_publisher is not None:
                self.log_publisher.publish_line(step_name, stream, line, step_index=step_index)

        return publish

    def _run_step_process(self, step_name, step_command, step_index, step_timeout, step_result,
                          output_path=None):
        with StepCredential(self.credentials) as credential_env:
            self._run_process(step_name, step_command, step_index, step_timeout, step_result,
                              output_path, credential_env)

    def _run_process(self, step_name, step_command, step_index, step_timeout, step_result,
                     output_path, credential_env):
        # Set last, and never by an input or a variable: a step must not send its credential
        # where one of those says.
        env = {key: value for key, value in self._prepare_environment().items()
               if key not in runtime_credential.VARIABLES} | credential_env
        if output_path:
            env['BENTRA_OUTPUT_FILE'] = output_path
        self._write_bento_files(env)
        step_start_time = time.time()

        process = subprocess.Popen(
            [*STEP_SHELL, step_command],
            cwd=self.workspace_dir,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )

        stdout_lines, stderr_lines = [], []
        stdout_thread = threading.Thread(
            target=self._stream_pipe,
            args=(
                process.stdout,
                lambda line: logger.info(f"[{step_name}] {line}"),
                stdout_lines,
                self._make_publish_fn(step_name, step_index, "stdout", step_result),
            ),
            daemon=True,
        )
        stderr_thread = threading.Thread(
            target=self._stream_pipe,
            args=(
                process.stderr,
                lambda line: logger.warning(f"[{step_name}] {line}"),
                stderr_lines,
                self._make_publish_fn(step_name, step_index, "stderr", step_result),
            ),
            daemon=True,
        )
        stdout_thread.start()
        stderr_thread.start()

        try:
            process.wait(timeout=step_timeout)
            timed_out = False
        except subprocess.TimeoutExpired:
            kill_group(process)
            timed_out = True
        stdout_thread.join(timeout=5)
        stderr_thread.join(timeout=5)

        step_result["stdout"] = "".join(stdout_lines)[:KEPT_OUTPUT_CHARS]
        step_result["stderr"] = "".join(stderr_lines)[:KEPT_OUTPUT_CHARS]
        duration = time.time() - step_start_time

        if timed_out:
            step_result["status"] = "timeout"
            step_result["exit_code"] = -1
            step_result["stderr"] += "\n\nStep timeout exceeded"
            logger.error(f"Step '{step_name}' timed out after {step_timeout} seconds")
            self.logger.audit(
                "step_timeout", step=step_name, timeout_seconds=step_timeout, duration_seconds=duration
            )
            return

        step_result["exit_code"] = process.returncode
        if process.returncode != 0:
            step_result["status"] = "failed"
            logger.error(f"Step '{step_name}' failed with exit code {process.returncode}")
            self.logger.audit(
                "step_failed", step=step_name, exit_code=process.returncode, duration_seconds=duration
            )
        else:
            logger.info(f"Step '{step_name}' completed successfully")
            self.logger.audit("step_success", step=step_name, exit_code=0, duration_seconds=duration)

    @staticmethod
    def _apply_failed_checks(step_result):
        """A `status=failed` check fails an otherwise-successful step."""
        if step_result["status"] != "success":
            return
        failed = next((c for c in step_result["checks"] if c["status"] == "failed"), None)
        if failed is not None:
            step_result["status"] = "failed"
            step_result["failed_by_check"] = failed["name"]
            logger.error(f"Step '{step_result['name']}' failed by check '{failed['name']}'")


def _fail(result: dict, error: str) -> None:
    result["error"] = error
    result["status"] = "failed"


def _job_form_data(job: dict) -> dict:
    """What steps see as inputs: job trigger runtime_variables, overridden by form_data."""
    return {**(job.get("runtime_variables") or {}), **(job.get("form_data") or {})}


def _password_values(job: dict) -> list:
    """Values of the request's password fields, masked like secrets."""
    form = job.get("form_data") or {}
    return [str(form[field]) for field in job.get("secret_fields") or () if form.get(field)]


def _job_timeout(job: dict) -> float:
    """The job's time limit: Bentra's, when it sent a usable one, else EXECUTION_TIMEOUT."""
    metadata = job.get("metadata")
    value = metadata.get("timeout_seconds") if isinstance(metadata, dict) else None
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
        return value
    return EXECUTION_TIMEOUT


def _step_shape_problem(steps) -> str:
    """"" when every step's ``run`` is text and ``continue_on_error`` a boolean, else the
    problem. Without this a number as ``run`` crashed the job, and the text "false" as
    ``continue_on_error`` counted as true."""
    for number, step in enumerate(steps, start=1):
        where = f"step {number} ({step.get('name') or 'unnamed'})"
        if "run" in step and step["run"] is not None and not isinstance(step["run"], str):
            return f"{where}: run must be text"
        if "continue_on_error" in step and not isinstance(step["continue_on_error"], bool):
            return f"{where}: continue_on_error must be true or false"
    return ""


def _operation_steps(job: dict):
    """The steps Bentra sent for an operation started on a Stack (plan, apply, destroy,
    refresh, validate): they run instead of the version's workflow.yml. None for any other
    job."""
    steps = job.get("steps")
    return steps if isinstance(steps, list) and steps else None


def _poll_retry_delay(failures: int) -> float:
    """Seconds to wait after the nth failed poll in a row: 5, 10, 20, 40, 60 ... with up
    to 20% taken off at random, so runners don't retry in step."""
    ceiling = min(POLL_RETRY_MAX_SECONDS, POLL_RETRY_BASE_SECONDS * 2 ** (failures - 1))
    return ceiling * random.uniform(0.8, 1.0)


def _dict_steps(steps):
    for step in steps:
        if isinstance(step, dict):
            yield step
        else:
            logger.warning("Encountered invalid workflow step entry; expected object")


def _last_index(step_results):
    return step_results[-1].get("index") if step_results else None


def _publish_event(log_publisher, payload: dict) -> None:
    if log_publisher is None:
        return
    try:
        log_publisher.publish_event(payload)
    except Exception:
        logger.debug("Failed to publish %s event", payload.get("type"))


def _step_start_event(index: int, name: str, kind: str) -> dict:
    return {
        "type": "step_start",
        "index": index,
        "name": name,
        "kind": kind,
        "started_at": datetime.now(timezone.utc).isoformat(),
    }


def _step_end_event(index: int, status: str, exit_code=None, tool_versions=None,
                    decision=None) -> dict:
    event = {
        "type": "step_end",
        "index": index,
        "status": status,
        "exit_code": exit_code,
        "completed_at": datetime.now(timezone.utc).isoformat(),
        "tool_versions": tool_versions or {},
    }
    if decision is not None:
        event["decision"] = decision
    return event


def _condition_problem(steps) -> str:
    """"" when every step id is unique and every ``if:`` is a valid expression that only
    reads earlier steps, else the problem. Checked before any step runs."""
    seen = set()
    for number, step in enumerate(steps, start=1):
        where = f"step {number} ({step.get('name') or 'unnamed'})"
        if "if" in step:
            try:
                references = conditions.step_references(conditions.parse(step["if"]))
            except conditions.ConditionError as exc:
                return f"{where}: if: {exc}"
            unknown = sorted(references - seen)
            if unknown:
                return (f"{where}: if: reads steps.{unknown[0]}, but no earlier step has "
                        f"id: {unknown[0]}")
        step_id = step.get("id")
        if isinstance(step_id, str):
            if step_id in seen:
                return f"{where}: id '{step_id}' is used by more than one step"
            seen.add(step_id)
    return ""


def _runs_after_failure(step: dict) -> bool:
    """A step whose condition asks about a failure (checked valid at plan time)."""
    if "if" not in step:
        return False
    try:
        return conditions.runs_after_failure(conditions.parse(step["if"]))
    except conditions.ConditionError:
        return True  # let _decide report it as that step's failure


def _decision_argument(decision) -> dict:
    return {} if decision is None else {"decision": decision}


def _skipped_step(name: str, index: int, decision: dict) -> dict:
    now = datetime.now(timezone.utc).isoformat()
    return {"name": name, "index": index, "status": "skipped", "started_at": None,
            "completed_at": now, "exit_code": None, "stdout": "", "stderr": "",
            "checks": [], "decision": decision}


def _run_directory(workspace_dir: str, working_directory) -> str | None:
    """Where steps start: the version's working directory inside the workspace (the
    workspace itself when there is none). None when it is missing or outside the workspace."""
    if not working_directory:
        return workspace_dir
    root = Path(workspace_dir).resolve()
    run_dir = (root / str(working_directory)).resolve()
    if root not in run_dir.parents or not run_dir.is_dir():
        return None
    return str(run_dir)


def _write_source_files(workspace_dir: str, files: list) -> str | None:
    """Materialize Bentra-managed workflow files. Returns an error string if any
    path escapes the workspace."""
    root = Path(workspace_dir).resolve()
    for entry in files:
        rel = str(entry.get("path") or "")
        target = (root / rel).resolve()
        if not rel or os.path.isabs(rel) or root not in target.parents:
            return f"Unsafe source file path rejected: '{rel}'"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(entry.get("content") or "")
    logger.info(f"Wrote {len(files)} source file(s) to workspace")
    return None


class _StepReport:
    """Log lines, checks and the result of a step the runner carries out itself."""

    def __init__(self, name: str, index: int, log_publisher):
        self.name = name
        self.index = index
        self.log_publisher = log_publisher
        self.lines = []
        self.checks = []
        self.started_at = datetime.now(timezone.utc).isoformat()

    def log(self, message: str, stream: str = "stdout") -> None:
        self.lines.append(message)
        logger.info(message)
        if self.log_publisher is not None:
            self.log_publisher.publish_line(self.name, stream, message, step_index=self.index)

    def check(self, check: dict) -> None:
        masked = masking.mask_value(check, masking.active())
        self.checks.append(masked)
        _publish_event(self.log_publisher, {"type": "step_check", "index": self.index, "check": masked})

    def finish(self, step: dict, status: str, error: str, outputs=None, decision=None) -> dict:
        """The step's result, after its step_end event."""
        if error:
            self.log(error, stream="stderr")
        step_result = {
            "name": self.name,
            "index": self.index,
            "status": status,
            "started_at": self.started_at,
            "completed_at": datetime.now(timezone.utc).isoformat(),
            "exit_code": None,
            "stdout": "\n".join(self.lines),
            "stderr": error or "",
            "checks": self.checks,
            "continue_on_error": bool(step.get("continue_on_error", False)),
            "tool_versions": {},
        }
        event = _step_end_event(self.index, status, decision=decision)
        if outputs:
            step_result["outputs"] = event["outputs"] = masking.mask_value(outputs, masking.active())
        if decision is not None:
            step_result["decision"] = decision
        _publish_event(self.log_publisher, event)
        return step_result


class WorkflowRunner:
    """Main workflow runner that processes jobs from Bentra API"""

    def __init__(self):
        # Track job outcome for ephemeral mode
        self.last_job_success = None

        # Setup HTTP session with bearer token auth and identity headers
        self._session = RunnerSession()
        self._session.verify = BENTRA_TLS_VERIFY
        if BENTRA_RUNNER_TOKEN:  # an executor has none: job calls use the attempt token
            self._session.headers["Authorization"] = f"Bearer {BENTRA_RUNNER_TOKEN}"
        self._session.headers["X-Runner-Instance-Id"] = RUNNER_INSTANCE_ID
        self._session.headers["X-Runner-Name"] = RUNNER_NAME
        self._session.headers["X-Runner-Version"] = __version__

        self.vcs_credentials_client = VCSCredentialsClient(
            api_url=BENTRA_API_URL,
            session=self._session,
        )
        self.secrets_client = SecretsClient(api_url=BENTRA_API_URL, session=self._session)
        self.workflow_trigger_client = WorkflowTriggerClient(BENTRA_API_URL, self._session)
        self.snapshot_client = SnapshotClient(
            api_url=BENTRA_API_URL, session=self._session, cache=default_cache()
        )
        self._module_manager = None  # built on the first job with module steps
        self._modules = None  # the current job's module steps
        self._modules_dir = None  # where the current job's packages are extracted
        self._engine_cache = None  # built on the first job with infrastructure steps
        self._iac = None  # the current job's infrastructure steps
        self._cancel = iac_cancel.CancelSignal()  # the current job's

    def load_workflow(self, workspace_dir, workflow_file_path):
        """Load and parse workflow YAML file"""
        try:
            root = Path(workspace_dir).resolve()
            workflow_path = (root / workflow_file_path).resolve()
            if root not in workflow_path.parents:
                logger.error(f"Workflow file path escapes the workspace: {workflow_file_path}")
                return None
            if not workflow_path.exists():
                logger.error(f"Workflow file not found: {workflow_file_path}")
                return None

            with open(workflow_path, 'r') as f:
                workflow = yaml.safe_load(f)

            logger.info(f"Loaded workflow: {workflow.get('name', 'Unnamed')}")
            return workflow
        except Exception as e:
            logger.exception(f"Failed to parse workflow YAML: {e}")
            return None

    def post_completion(self, job_id: str, result: dict, sleep=time.sleep) -> None:
        """Post job completion result to Bentra API."""
        secrets = masking.active()
        payload = {
            "run_id": result["run_id"],
            "status": result["status"],
            "steps": mask_steps(result["steps"], secrets),
            "error": mask(result.get("error", ""), secrets),
            "started_at": result["started_at"],
            "completed_at": result["completed_at"],
            "runner_version": __version__,
        }
        if result.get("paused"):
            payload["paused"] = masking.mask_value(result["paused"], secrets)
        if result.get("state_unsaved"):  # Bentra holds the Stack's next run
            payload["state_unsaved"] = True
        url = f"{BENTRA_API_URL}/api/v1/runner/runs/{job_id}/complete/"
        # Completion is idempotent server-side, so network errors and 5xx (e.g. a deploy)
        # are retried with backoff; a lost completion would leave the run stuck "running".
        for attempt in range(1, COMPLETION_ATTEMPTS + 1):
            try:
                resp = self._session.post(url, json=payload, timeout=30)
            except requests.RequestException as e:
                error = str(e)
            else:
                if resp.status_code < 300:
                    logger.info(f"Posted completion for job {job_id}")
                    return
                error = f"HTTP {resp.status_code}: {resp.text[:200]}"
                if resp.status_code < 500 and resp.status_code != 429:
                    break
            if attempt < COMPLETION_ATTEMPTS:
                sleep(min(COMPLETION_MAX_WAIT, 2 ** attempt))
        logger.error(f"Failed to post completion: {error}")

    def process_job(self, job: dict) -> None:
        """Process a workflow job: set up the workspace, report the step plan to
        Bentra, execute the steps, and post the completion result."""
        workspace_dir = None
        datasets_dir = None
        inputs_dir = None
        self._declared_inputs = []
        self._modules = None
        self._modules_dir = None
        self._iac = None
        self._outputs = {}  # step id -> outputs, for conditions, module inputs and later steps
        self._step_status = {}  # step id -> {outcome, conclusion}
        masking.clear_active()
        self._cancel = iac_cancel.CancelSignal(iac_cancel.asker(
            BENTRA_API_URL or "", self._session, str(job.get("job_id") or "")),
            shutting_down=_must_wind_down)
        log_publisher = None
        heartbeat = None
        # Use .get() for all job fields to avoid KeyError on malformed API responses
        result = {
            "execution_id": job.get("execution_id"),
            "request_id": None,
            "run_id": job.get("run_id"),
            "workflow_id": job.get("workflow_id"),
            "workflow_slug": job.get("workflow_slug"),
            "status": "failed",
            "started_at": datetime.now(timezone.utc).isoformat(),
            "completed_at": None,
            "steps": [],
            "error": "",
            "failed_step_index": None,
            "submitted_by": {},
            "approved_by": {},
            "timestamps": {},
            "workflow_metadata": {}
        }

        # Bentra serves a job's secrets, code and log stream only to the runner that claimed
        # it: every call about it, heartbeat included, carries the claim's attempt token.
        self._session.headers[ATTEMPT_TOKEN_HEADER] = str(job.get("attempt_token") or "")
        _job_context.job_id = str(job.get("job_id") or "")
        try:
            job_id = job["job_id"]
            logger.info(f"Processing job: {job_id}")
            # The attempt token is this job's credential: never in a log line either.
            masking.add_active([str(job.get("attempt_token") or "")])

            if BENTRA_RUNNER_TOKEN:  # in an executor the claimer heartbeats (handoff.py)
                heartbeat = ActiveHeartbeat(self._session, BENTRA_API_URL, RUNNER_INSTANCE_ID,
                                            __version__, str(job_id))
                heartbeat.start()

            execution_logger = StructuredLogger(
                name="WorkflowRunner",
                execution_id=result["execution_id"],
                workflow_id=result["workflow_id"],
                request_id=result["request_id"],
                run_id=result["run_id"]
            )

            if LOG_STREAMING_ENABLED:
                log_publisher = LogPublisher(
                    BENTRA_API_URL,
                    job_id=job_id,
                    headers=dict(self._session.headers),  # snapshot, not a live reference
                    attempt=1,
                    verify=BENTRA_TLS_VERIFY,
                    on_cancel=self._cancel.set,
                )

            masking.add_active(_password_values(job))
            execution_logger.audit("workflow_received", attempt_number=1)
            _publish_event(log_publisher, _step_start_event(0, SETUP_STEP_NAME, "setup"))

            if WORKSPACE_ROOT:
                os.makedirs(WORKSPACE_ROOT, exist_ok=True)
            workspace_dir = tempfile.mkdtemp(prefix="workflow_", dir=WORKSPACE_ROOT)
            logger.info(f"Created workspace: {workspace_dir}")

            workflow_file_path = self._prepare_workspace(job, workspace_dir, execution_logger, result)
            if workflow_file_path is None:
                return

            # Steps and the bento_* files live in the working directory; the rest of the repository is reachable from it (../tools).
            working_directory = (job.get("source") or {}).get("working_directory")
            run_dir = _run_directory(workspace_dir, working_directory)
            if run_dir is None:
                _fail(result, f"The working directory '{working_directory}' isn't in the workflow's files")
                return

            loaded = self._load_and_plan(
                workspace_dir, workflow_file_path, log_publisher, result, job=job, run_dir=run_dir
            )
            if loaded is None:
                return
            workflow, plan, declarations = loaded

            executor = WorkflowExecutor(
                run_dir,
                _job_form_data(job),
                workflow_config=workflow,
                timeout=_job_timeout(job),
                execution_id=result["execution_id"],
                workflow_id=result["workflow_id"],
                log_publisher=log_publisher,
            )

            if not job.get("stack"):  # a stack's code isn't its workflow's
                executor.credentials = CredentialClient(BENTRA_API_URL, self._session, str(job_id))

            if declarations:
                datasets_dir = tempfile.mkdtemp(prefix="datasets_")
                executor.datasets_dir = datasets_dir
            if self._declared_inputs:
                inputs_dir = tempfile.mkdtemp(prefix="inputs_")
                executor.inputs_dir = inputs_dir

            if not self._finish_setup(executor, job_id, log_publisher, result, steps=workflow["steps"],
                                      has_connector=bool((job.get("vcs_connector") or {}).get("id"))):
                return

            first_index = first_workflow_index(plan)
            if not self._prepare_modules(executor, workflow, plan, job, workspace_dir,
                                           log_publisher, result):
                pass  # the failed "Prepare modules" step is already in the result
            else:
                self._run_workflow_steps(executor, workflow["steps"], first_index, log_publisher, result, job=job)
                if declarations and result["status"] == "success":
                    self._publish_datasets(job_id, datasets_dir, declarations, plan, log_publisher, result)

            result["completed_at"] = datetime.now(timezone.utc).isoformat()
            logger.info(f"Workflow execution completed with status: {result['status']}")
            if result["status"] == "success":
                execution_logger.audit("workflow_success", total_steps=len(result["steps"]))
            else:
                execution_logger.audit(
                    "workflow_failed",
                    status=result["status"],
                    error=result["error"],
                    total_steps=len(result["steps"])
                )

        except Exception as e:
            logger.exception("Unexpected error during workflow execution")
            result["error"] = f"Unexpected error: {str(e)}"
            result["status"] = "failed"
            result["completed_at"] = datetime.now(timezone.utc).isoformat()

        finally:
            if heartbeat is not None:
                heartbeat.stop()

            # Ensure completed_at is always set (early returns may skip it)
            if result.get("completed_at") is None:
                result["completed_at"] = datetime.now(timezone.utc).isoformat()

            # Track job outcome for ephemeral mode
            # A run that stopped for approval did its part: not a failed job.
            self.last_job_success = result["status"] in ("success", "paused", "cancelled")
            self._cancel.stop()

            if log_publisher is not None:
                self._close_log_stream(log_publisher, result)

            if self._iac is not None:
                result["state_unsaved"] = self._iac.state_unsaved
                self._iac.close()
            for scratch in (datasets_dir, inputs_dir, self._modules_dir):
                if scratch and os.path.exists(scratch):
                    shutil.rmtree(scratch, ignore_errors=True)

            # Cleanup workspace
            if workspace_dir and os.path.exists(workspace_dir):
                try:
                    shutil.rmtree(workspace_dir)
                    logger.info(f"Cleaned up workspace: {workspace_dir}")
                except Exception as e:
                    logger.error(f"Failed to cleanup workspace: {e}")

            # Post completion result
            _job_id = job.get("job_id", "unknown")
            try:
                self.post_completion(_job_id, result)
            except Exception as e:
                logger.error(f"Failed to post completion: {e}")
            finally:
                masking.clear_active()
                self._session.headers.pop(ATTEMPT_TOKEN_HEADER, None)
                _job_context.job_id = ""

    # -- process_job helpers ---------------------------------------------------

    def _prepare_workspace(self, job, workspace_dir, execution_logger, result):
        """Populate the workspace with the version the attempt runs: inline files for a
        Bentra-stored version, a verified snapshot archive for a repository version.
        Returns the workflow file path, or None on failure (with result["error"] set)."""
        source = job.get("source")
        if not source:
            _fail(result, "The job has no workflow version to run")
            return None
        snapshot = source.get("snapshot")
        if snapshot:
            try:
                cached = self.snapshot_client.fetch(
                    str(job["job_id"]), snapshot["sha256"], snapshot["size"], workspace_dir
                )
            except (SnapshotError, KeyError, TypeError) as e:
                _fail(result, f"Could not fetch the workflow snapshot: {e}")
                return None
            execution_logger.audit(
                "snapshot_fetched",
                version=source.get("version_number"),
                commit_sha=source.get("commit_sha", ""),
                cached=cached,
            )
        else:
            error = _write_source_files(workspace_dir, source.get("files") or [])
            if error:
                _fail(result, error)
                return None
        return source.get("workflow_file_path") or DEFAULT_WORKFLOW_FILE_PATH

    def _load_and_plan(self, workspace_dir, workflow_file_path, log_publisher, result, job=None,
                       run_dir=None):
        """Parse the workflow YAML, build the step plan and submit it to Bentra.
        ``workflow_file_path`` is relative to the workspace. Returns (workflow, plan) or
        None on failure / veto. A Stack operation runs the steps Bentra sent instead."""
        job = job or {}
        operation_steps = _operation_steps(job)
        if operation_steps is not None:
            workflow = {"name": (job.get("stack") or {}).get("operation") or "Stack operation",
                        "steps": operation_steps}
        else:
            workflow = self.load_workflow(workspace_dir, workflow_file_path)
        if not workflow:
            _fail(result, f"Failed to load or parse workflow YAML file at '{workflow_file_path}'")
            return None
        if not isinstance(workflow, dict):
            _fail(result, "Invalid workflow YAML format: expected top-level object")
            return None
        if not isinstance(workflow.get("steps"), list):
            _fail(result, "Invalid workflow YAML format: 'steps' must be a list")
            return None
        if operation_steps is None:
            steps, type_error = step_types.rewrite(workflow["steps"])
            if type_error:
                _fail(result, f"Invalid workflow YAML format: {type_error}")
                return None
            workflow = {**workflow, "steps": steps}

        shape_error = _step_shape_problem(
            [step for step in workflow["steps"] if isinstance(step, dict)])
        if shape_error:
            _fail(result, f"Invalid workflow YAML format: {shape_error}")
            return None
        declarations, error = job_datasets.declared_datasets(workflow)
        inputs, inputs_error = job_datasets.declared_inputs(workflow)
        if error or inputs_error:
            _fail(result, f"Invalid workflow YAML format: {error or inputs_error}")
            return None
        dispatch_error = github_dispatch.validate_steps(
            [step for step in workflow["steps"] if isinstance(step, dict)],
            _job_form_data(job),
            job.get("secret_fields"),
        )
        if dispatch_error:
            _fail(result, f"Invalid workflow YAML format: {dispatch_error}")
            return None
        module_error = module_step.validate_steps(
            [step for step in workflow["steps"] if isinstance(step, dict)], job.get("modules")
        )
        if module_error:
            _fail(result, f"Invalid workflow YAML format: {module_error}")
            return None
        infrastructure_error = iac_spec.validate_steps(
            [step for step in workflow["steps"] if isinstance(step, dict)], job.get("stack"))
        if infrastructure_error:
            _fail(result, f"Invalid workflow YAML format: {infrastructure_error}")
            return None
        approval_error = approval_step.validate_steps(
            [step for step in workflow["steps"] if isinstance(step, dict)])
        if approval_error:
            _fail(result, f"Invalid workflow YAML format: {approval_error}")
            return None
        trigger_error = (
            trigger_workflow.validate_steps([s for s in workflow["steps"] if isinstance(s, dict)])
            or stack_step.validate_steps([s for s in workflow["steps"] if isinstance(s, dict)]))
        if trigger_error:
            _fail(result, f"Invalid workflow YAML format: {trigger_error}")
            return None
        condition_error = _condition_problem(
            [step for step in workflow["steps"] if isinstance(step, dict)])
        if condition_error:
            _fail(result, f"Invalid workflow YAML format: {condition_error}")
            return None
        plan = build_step_plan(workflow, publish_datasets=bool(declarations))
        if log_publisher is not None:
            ok, reason = log_publisher.publish_plan(
                plan,
                outputs={"datasets": declarations} if declarations else None,
                inputs={"datasets": inputs} if inputs else None,
            )
            if not ok:
                _fail(result, f"Control plane rejected step plan: {reason}")
                return None
        self._declared_inputs = inputs
        return workflow, plan, declarations

    def _publish_datasets(self, job_id, datasets_dir, declarations, plan, log_publisher, result):
        """The "Publish datasets" step: upload each declared $BENTRA_DATASETS/<name>.json.
        Runs only after every workflow step succeeded; any failure fails the run."""
        index = next(step["index"] for step in plan if step["kind"] == KIND_OUTPUTS)
        name = job_datasets.PUBLISH_STEP_NAME
        _publish_event(log_publisher, _step_start_event(index, name, KIND_OUTPUTS))
        started = datetime.now(timezone.utc).isoformat()
        messages = []

        def log(message):
            messages.append(message)
            if log_publisher is not None:
                log_publisher.publish_line(name, "stdout", message, step_index=index)

        ok, error = job_datasets.publish_datasets(
            self._session, BENTRA_API_URL, job_id, datasets_dir, list(declarations), log=log
        )
        result["steps"].append({
            "name": name,
            "status": "success" if ok else "failed",
            "stdout": "\n".join(messages),
            "stderr": error,
            "started_at": started,
            "completed_at": datetime.now(timezone.utc).isoformat(),
        })
        _publish_event(log_publisher, _step_end_event(index, "success" if ok else "failed"))
        if not ok:
            result["status"] = "failed"
            result["error"] = f"Publishing datasets failed: {error}"
            result["failed_step_index"] = index

    def _prepare_modules(self, executor, workflow, plan, job, workspace_dir, log_publisher,
                         result) -> bool:
        """The "Prepare modules" step: fetch, verify and ready every module package the
        workflow version pins, before any workflow step runs. True when there are no
        module steps or all packages are ready."""
        self._modules = None
        steps = [step for step in workflow["steps"] if isinstance(step, dict)]
        if not module_step.uses_modules(steps):
            return True
        name = module_step.PREPARE_STEP_NAME
        index = next(step["index"] for step in plan if step["name"] == name)
        started = datetime.now(timezone.utc).isoformat()
        _publish_event(log_publisher, _step_start_event(index, name, KIND_DEPENDENCY))
        messages = []

        def log(message):
            messages.append(message)
            logger.info(masking.mask(message, masking.active()))
            if log_publisher is not None:
                log_publisher.publish_line(name, "stdout", message, step_index=index)

        if self._module_manager is None:
            self._module_manager = ModuleManager(
                BENTRA_API_URL, self._session, default_cache_dir())
        # Beside the workspace, not inside it: steps must not be able to edit a package.
        self._modules_dir = tempfile.mkdtemp(prefix="modules_")
        modules = module_step.ModuleSteps(self._module_manager, job, self._modules_dir)
        for note in job.get("prepared_environments") or []:
            for line in note.get("lines") or []:
                log(str(line))
        error = modules.prepare(log, BuildContext(
            variables=dict(executor.openbao_secrets),
            secret_names=frozenset(self.secrets_client.secret_names),
            workflow_id=str(job.get("workflow_id") or ""),
        ))
        status = "failed" if error else "success"
        result["steps"].append({
            "name": name, "index": index, "status": status, "stdout": "\n".join(messages),
            "stderr": error, "started_at": started,
            "completed_at": datetime.now(timezone.utc).isoformat(),
        })
        _publish_event(log_publisher, _step_end_event(index, status))
        if error:
            if log_publisher is not None:
                log_publisher.publish_line(name, "stderr", error, step_index=index)
            result["status"] = "failed"
            result["error"] = error
            result["failed_step_index"] = index
            return False
        modules.outputs = self._outputs
        self._modules = modules
        return True

    def _execute_module_step(self, executor, step, index, remaining, log_publisher, job,
                             decision=None):
        """Run one module action (validated at plan time, package ready)."""
        name = step.get("name") or "Unnamed step"
        _publish_event(log_publisher, _step_start_event(index, name, module_step.KIND))

        def publish_line(stream, text):
            (logger.info if stream == "stdout" else logger.warning)(f"[{name}] {text}")
            if log_publisher is not None:
                log_publisher.publish_line(name, stream, text, step_index=index)

        step_result = self._modules.execute(
            step, index, min(STEP_TIMEOUT, max(1.0, remaining)), _job_form_data(job),
            executor.variables, publish_line,
        )
        if decision is not None:
            step_result["decision"] = decision
        _publish_event(log_publisher, {
            **_step_end_event(index, step_result["status"], exit_code=step_result["exit_code"],
                              decision=decision),
            "outputs": step_result["outputs"],
        })
        return step_result

    def _infrastructure_steps(self, executor, steps, first_index, job):
        """The job's infrastructure steps (iac/step.py). The engine gets the environment a
        script step would, plus the Stack's own variables."""
        if self._engine_cache is None:
            self._engine_cache = iac_engines.EngineCache(iac_engines.default_cache_dir())
        return InfrastructureSteps(
            job=job, steps=steps, first_index=first_index,
            run_dir=str(executor.workspace_dir),
            api=iac_api.StackApi(BENTRA_API_URL, self._session, str(job.get("job_id") or "")),
            engines=self._engine_cache,
            environment=executor._prepare_environment,
            stack_variables=self.secrets_client.stack_variables,
            run_variables=self.secrets_client.run_variables,
            bentra_url=BENTRA_API_URL, tls_verify=BENTRA_TLS_VERIFY,
            outputs=self._outputs, scratch_root=WORKSPACE_ROOT, cancel=self._cancel,
        )

    def _execute_infrastructure_step(self, step, index, remaining, log_publisher,
                                     decision=None):
        """Run one infrastructure step: validate, plan or apply (checked at plan time)."""
        name = step.get("name") or "Unnamed step"
        _publish_event(log_publisher, _step_start_event(index, name, iac_spec.KIND))

        def publish_line(stream, text):
            (logger.info if stream == "stdout" else logger.warning)(f"[{name}] {text}")
            if log_publisher is not None:
                log_publisher.publish_line(name, stream, text, step_index=index)

        step_result = self._iac.execute(step, index, max(1.0, remaining), publish_line)
        if decision is not None:
            step_result["decision"] = decision
        event = _step_end_event(
            index, step_result["status"], exit_code=step_result["exit_code"],
            tool_versions=step_result["tool_versions"], decision=decision)
        if step_result["outputs"]:
            event["outputs"] = step_result["outputs"]
        _publish_event(log_publisher, event)
        return step_result

    def _finish_setup(self, executor, job_id, log_publisher, result, steps=(), has_connector=False):
        """Tool versions + run secrets close out the "Set up job" step."""
        image_tools.link_image_tools()
        tool_setup_result = executor.setup_workflow_tools()
        if tool_setup_result["errors"]:
            result["tool_setup"] = tool_setup_result
            _fail(result, f"Tool setup failed: {', '.join(tool_setup_result['errors'])}")
            return False
        result["tool_versions"] = tool_setup_result
        for notice in uninstalled_dependency_notices(
                str(executor.workspace_dir), executor.workflow_config.get("steps") or []):
            logger.warning(notice)
            if log_publisher is not None:
                log_publisher.publish_line(SETUP_STEP_NAME, "stderr", notice, step_index=0)

        # Resolved variables come from Bentra, scoped to this run. The runner
        # never contacts the secret store directly.
        try:
            executor.openbao_secrets = self.secrets_client.fetch_run_secrets(job_id)
            executor.variables = self.secrets_client.variables
        except RuntimeError as e:
            _fail(result, f"Secret fetch failed: {e}")
            return False
        masking.add_active(self.secrets_client.secret_values)
        github_auth.mask_variables(executor.openbao_secrets)
        auth_problem = github_auth.setup_problem(
            [step for step in steps if isinstance(step, dict)], executor.openbao_secrets, has_connector)
        if auth_problem:
            _fail(result, f"GitHub auth: {auth_problem}")
            return False
        refused = sorted(name for name in executor.openbao_secrets
                         if variable_env_name(name) is None)
        if refused:
            notice = (f"Variables not exported as env vars (a shell or the loader would act "
                      f"on these names): {', '.join(refused)}; read them from "
                      f"{VARIABLES_FILE}")
            logger.warning(notice)
            if log_publisher is not None:
                log_publisher.publish_line(SETUP_STEP_NAME, "stderr", notice, step_index=0)

        if self._declared_inputs:
            ok, error = job_datasets.download_inputs(
                self._session, BENTRA_API_URL, job_id, executor.inputs_dir, self._declared_inputs,
                log=lambda message: logger.info(message),
            )
            if not ok:
                _fail(result, f"Loading dataset inputs failed: {error}")
                return False

        result["status"] = "running"
        _publish_event(log_publisher, _step_end_event(0, "success", tool_versions=tool_setup_result))
        return True

    def _stop_run(self, result) -> None:
        if self._cancel.by_shutdown():
            _fail(result, "The runner was shut down before the run finished")
        else:
            result["status"] = "cancelled"

    def _run_workflow_steps(self, executor, steps, first_index, log_publisher, result, job=None):
        """Execute workflow.yml steps in order. A step with ``if:`` runs only when the
        condition is true. Once a step fails (without continue_on_error), later steps are
        skipped unless their condition asks about the failure: failure(), always(), or a
        step's outcome compared to 'failure'. The run is still reported failed. A timeout
        ends the run at once, and so does a cancel: nothing runs after it."""
        job = job or {}
        overall_timeout = executor.timeout
        start_time = time.time()
        handled_steps_count = 0
        run_failed_by = None  # first failure the run reports: (message, index, status)
        failed_step = None  # name of the step that stopped the normal path
        executor.step_outputs = self._outputs
        if iac_spec.uses_infrastructure(steps):
            self._iac = self._infrastructure_steps(executor, steps, first_index, job)
            self._cancel.start()
        # An approved run, or one whose child run finished, continues at the step it stopped
        # at (approval_step.py, trigger_workflow.py).
        resume = job.get("resume") if isinstance(job.get("resume"), dict) else None
        resume_at = resume.get("step_index") if resume else None
        child_resume = bool(resume) and resume.get("kind") == trigger_workflow.CHILD_RUN
        done_before = approval_step.restore(resume) if resume else {}

        for offset, step in enumerate(_dict_steps(steps)):
            index = first_index + offset
            if self._cancel.is_set():
                self._stop_run(result)
                return
            if time.time() - start_time > overall_timeout:
                result["error"] = f"Workflow execution exceeded timeout of {overall_timeout} seconds"
                result["status"] = "timeout"
                return

            step_name = step.get("name") or "Unnamed step"
            if resume_at is not None and index < resume_at:
                # Done before the pause, in another workspace: take its result and outputs.
                handled_steps_count += 1
                earlier = self._restore_step(step, done_before.get(index))
                if earlier == "failed":
                    run_failed_by = run_failed_by or (f"Step '{step_name}' failed", index)
                    if not (done_before.get(index) or {}).get("continue_on_error"):
                        failed_step = failed_step or step_name
                continue
            finishing_child = child_resume and index == resume_at
            if failed_step is not None and not finishing_child and not _runs_after_failure(step):
                self._record_status(step, "skipped")
                continue  # not reached: Bentra marks it skipped when the run completes
            # A child run's step already passed its condition before the pause.
            decision = None if finishing_child else self._decide(step, executor, job, failed_step)
            remaining = overall_timeout - (time.time() - start_time)
            if finishing_child:
                step_result = self._finish_child_step(step, step_name, index, resume, log_publisher)
            elif decision is not None and "error" in decision:
                step_result = self._condition_failed(step_name, index, decision, log_publisher)
            elif decision is not None and not decision["result"]:
                logger.info(f"Step '{step_name}' skipped: if: {decision['expression']} is false")
                handled_steps_count += 1
                result["steps"].append(_skipped_step(step_name, index, decision))
                _publish_event(log_publisher, _step_end_event(index, "skipped", decision=decision))
                self._record_status(step, "skipped")
                continue
            elif (approval_step.needs_approval(step) and failed_step is None
                  and index != resume_at):
                handled_steps_count += 1
                self._pause_for_approval(step, step_name, index, executor, job, result)
                return
            elif iac_spec.is_infrastructure_step(step):
                step_result = self._execute_infrastructure_step(
                    step, index, remaining, log_publisher, **_decision_argument(decision))
            elif trigger_workflow.is_trigger_step(step):
                step_result = self._execute_trigger_step(
                    step, step_name, index, offset, executor, job, log_publisher, result, decision)
                if result["status"] == "paused":
                    return
            elif stack_step.is_stack_step(step):
                step_result = self._execute_stack_step(
                    step, step_name, index, offset, job, log_publisher, result, decision)
                if result["status"] == "paused":
                    return
            elif module_step.is_module_step(step):
                step_result = self._execute_module_step(
                    executor, step, index, remaining, log_publisher, job,
                    **_decision_argument(decision))
            elif github_dispatch.is_dispatch_step(step):
                step_result = self._execute_dispatch_step(
                    step, index, job, remaining, log_publisher, **_decision_argument(decision),
                    variables=executor.openbao_secrets)
            elif not step.get("run", ""):
                logger.warning(f"Step '{step_name}' has no 'run' command, skipping")
                _publish_event(log_publisher, _step_end_event(index, "skipped"))
                self._record_status(step, "skipped")
                continue
            else:
                step_result = executor.execute_step(
                    step_name, step["run"], step_config=step, step_index=index,
                    step_kind=KIND_WORKFLOW,
                    step_timeout=min(STEP_TIMEOUT, max(1.0, remaining)),
                    **_decision_argument(decision),
                )

            handled_steps_count += 1
            cancelled = step_result.pop("cancelled", False)
            result["steps"].append(step_result)
            if cancelled:
                self._stop_run(result)
                return
            continues = bool(step.get("continue_on_error", False))
            self._record_status(step, step_result["status"], continues)
            if step_result["status"] == "success":
                continue
            failure = f"Step '{step_name}' {step_result['status']}"
            if step_result["status"] == "timeout":
                result["error"] = failure
                result["status"] = "timeout"
                result["failed_step_index"] = index
                return
            run_failed_by = run_failed_by or (failure, index)
            if continues:
                logger.warning(f"{failure} (continue_on_error)")
            elif failed_step is None:
                logger.error(f"{failure}; only steps that handle a failure run from here")
                failed_step = step_name

        if result["status"] == "paused":
            return
        if handled_steps_count == 0:
            _fail(result, "Workflow contains no executable steps (`run`, `module`, "
                          f"`{github_dispatch.STEP_KEY}`, `{trigger_workflow.STEP_KEY}` or `{stack_step.STEP_KEY}`)")
        elif run_failed_by is not None:
            result["error"], result["failed_step_index"] = run_failed_by
            result["status"] = "failed"
        else:
            result["status"] = "success"

    def _pause_for_approval(self, step, step_name, index, executor, job, result):
        """Stop here and let go of the run: Bentra asks the approvers and queues the run
        again when one of them approves. A message that can't be filled in fails the run."""
        variables = executor.variables if isinstance(executor.variables, dict) else {}
        try:
            message = approval_step.message(step, {
                "steps": self._outputs, "inputs": _job_form_data(job), "vars": variables})
        except module_expressions.ExpressionError as exc:
            result["error"] = f"Step '{step_name}': approval.message: {exc}"
            result["status"] = "failed"
            result["failed_step_index"] = index
            return
        logger.info(f"Step '{step_name}' needs approval; pausing the run")
        result["status"] = "paused"
        result["paused"] = {"step_index": index, "step_name": step_name, "message": message}

    def _execute_trigger_step(self, step, step_name, index, position, executor, job, log_publisher,
                              result, decision=None) -> dict:
        """Ask Bentra to start the step's workflow (validated at plan time). Without ``wait``
        the step succeeds once Bentra accepts; with it the run pauses (result["paused"])
        until Bentra reports the child finished."""
        config, _ = trigger_workflow.parse_config(step)
        _publish_event(log_publisher, _step_start_event(index, step_name, trigger_workflow.KIND))
        report = _StepReport(step_name, index, log_publisher)
        variables = executor.variables if isinstance(executor.variables, dict) else {}
        try:
            inputs = trigger_workflow.resolve_inputs(
                config, {"steps": self._outputs, "inputs": _job_form_data(job), "vars": variables},
                self.secrets_client.secret_names, job.get("secret_fields") or (), masking.whole())
            report.log(f"Triggering workflow {config.workflow} with {len(inputs)} input(s)")
            child = self.workflow_trigger_client.trigger(
                str(job.get("job_id", "")),
                trigger_workflow.request_body(config, inputs, index, position))
        except (trigger_workflow.TriggerError, RuntimeError) as exc:
            return report.finish(step, "failed", str(exc), decision=decision)
        report.check(trigger_workflow.trigger_check(child))
        report.log(f"Bentra workflow: {child.get('url') or child.get('run_id') or child.get('request_id')}")
        if config.wait:
            logger.info(f"Step '{step_name}' waits for its child run; pausing the run")
            result["status"] = "paused"
            result["paused"] = trigger_workflow.paused(index, step_name, child, config)
            return {}
        return self._record_outputs(step, report.finish(
            step, "success", "", outputs=trigger_workflow.accepted_outputs(child), decision=decision))

    def _execute_stack_step(self, step, step_name, index, position, job, log_publisher, result,
                            decision=None) -> dict:
        """Ask Bentra to create the step's stack and queue its first run, then pause
        (result["paused"]) until Bentra reports that run finished."""
        block, _ = stack_step.parse_config(step)
        _publish_event(log_publisher, _step_start_event(index, step_name, stack_step.KIND))
        report = _StepReport(step_name, index, log_publisher)
        try:
            values = stack_step.render_values(
                block, {"steps": self._outputs, "inputs": _job_form_data(job)})
            report.log("Creating the stack and queuing its first run")
            child = self.workflow_trigger_client.create_stack(
                str(job.get("job_id", "")), stack_step.request_body(values, index, position))
        except (stack_step.StackStepError, RuntimeError) as exc:
            return report.finish(step, "failed", str(exc), decision=decision)
        report.check(stack_step.created_check(child))
        report.log(f"Bentra stack: {(child.get('stack') or {}).get('url') or child.get('url')}")
        logger.info(f"Step '{step_name}' waits for its stack's first run; pausing the run")
        result["status"] = "paused"
        result["paused"] = stack_step.paused(index, step_name, child, block)
        return {}

    def _finish_child_step(self, step, step_name, index, resume, log_publisher) -> dict:
        """The waiting step of a resumed run: Bentra says how its child ended. Never triggers
        again."""
        if stack_step.is_stack_step(step):
            return self._finish_stack_step(step, step_name, index, resume, log_publisher)
        _publish_event(log_publisher, _step_start_event(index, step_name, trigger_workflow.KIND))
        report = _StepReport(step_name, index, log_publisher)
        config, problem = (trigger_workflow.parse_config(step) if trigger_workflow.is_trigger_step(step)
                           else (None, "the run resumed at a step that isn't trigger_workflow"))
        child = resume.get("child")
        if config is None or not isinstance(child, dict):
            return report.finish(step, "failed", problem or "Bentra resumed the run without the child run's result")
        status, error, outputs = trigger_workflow.finished(config, child)
        report.check(trigger_workflow.finished_check(child, status))
        return self._record_outputs(step, report.finish(step, status, error, outputs=outputs))

    def _finish_stack_step(self, step, step_name, index, resume, log_publisher) -> dict:
        _publish_event(log_publisher, _step_start_event(index, step_name, stack_step.KIND))
        report = _StepReport(step_name, index, log_publisher)
        child = resume.get("child")
        if not isinstance(child, dict):
            return report.finish(step, "failed", "Bentra resumed the run without the stack's result")
        status, error, outputs = stack_step.finished(child)
        report.check(stack_step.finished_check(child, status))
        return self._record_outputs(step, report.finish(step, status, error, outputs=outputs))

    def _record_outputs(self, step, step_result) -> dict:
        step_id = step.get("id")
        if isinstance(step_id, str) and step_result.get("outputs"):
            self._outputs[step_id] = step_result["outputs"]
        return step_result

    def _restore_step(self, step, earlier) -> str:
        """A step that ran before the pause: its outputs and result, for conditions and
        later steps. Returns its status ("skipped" when Bentra had nothing for it)."""
        status = (earlier or {}).get("status") or "skipped"
        outputs = (earlier or {}).get("outputs")
        step_id = step.get("id")
        if isinstance(step_id, str) and isinstance(outputs, dict) and outputs:
            self._outputs[step_id] = outputs
        self._record_status(step, status, bool((earlier or {}).get("continue_on_error")))
        return status

    def _decide(self, step, executor, job, failed_step=None):
        """The step's ``if:`` decision: ``{expression, result, values}``, or with ``error``
        when it can't be decided. None when the step has no condition. Masked: it is sent
        to Bentra and shown on the run page."""
        if "if" not in step:
            return None
        variables = executor.variables if isinstance(executor.variables, dict) else {}
        context = {
            "inputs": _job_form_data(job),
            "vars": variables,
            "steps": {
                step_id: {"outputs": self._outputs.get(step_id) or {}, **status}
                for step_id, status in self._step_status.items()
            },
            "secret_inputs": set(job.get("secret_fields") or ()),
            "secret_vars": self.secrets_client.secret_names,
            "failed": failed_step is not None,
            "failed_step": failed_step,
        }
        try:
            decision = conditions.evaluate(step["if"], context)
        except conditions.ConditionError as exc:
            decision = {"expression": str(step["if"]), "error": str(exc)}
        return masking.mask_value(decision, masking.active())

    def _record_status(self, step, status, continue_on_error=False):
        """What later conditions read as steps.<id>.outcome / .conclusion."""
        step_id = step.get("id")
        if not isinstance(step_id, str):
            return
        outcome = status if status in ("success", "skipped") else "failure"
        conclusion = "success" if outcome == "failure" and continue_on_error else outcome
        self._step_status[step_id] = {"outcome": outcome, "conclusion": conclusion}

    @staticmethod
    def _condition_failed(name, index, decision, log_publisher):
        """A condition that can't be decided fails its step: never assume true or false."""
        message = f"if: {decision['expression']}: {decision['error']}"
        logger.error(f"Step '{name}': {message}")
        if log_publisher is not None:
            log_publisher.publish_line(name, "stderr", message, step_index=index)
        _publish_event(log_publisher, _step_end_event(index, "failed", decision=decision))
        return {**_skipped_step(name, index, decision), "status": "failed", "stderr": message}

    def _execute_dispatch_step(self, step, index, job, timeout_seconds, log_publisher,
                               decision=None, variables=None):
        """Trigger a GitHub Actions workflow and wait for it (validated at plan time). The
        run's variables choose the credentials (github_auth.py)."""
        name = step.get("name") or "Unnamed step"
        config, _ = github_dispatch.parse_config(step)
        lines, checks = [], []
        started_at = datetime.now(timezone.utc).isoformat()
        _publish_event(log_publisher, _step_start_event(index, name, KIND_GITHUB_DISPATCH))

        def log(message, stream="stdout"):
            lines.append(message)
            logger.info(message)
            if log_publisher is not None:
                log_publisher.publish_line(name, stream, message, step_index=index)

        def publish_check(status, message, details):
            check = {"name": GITHUB_CHECK_NAME, "status": status, "message": message, "details": details}
            checks.append(check)
            _publish_event(log_publisher, {"type": "step_check", "index": index, "check": check})

        connector_id = (job.get("vcs_connector") or {}).get("id")
        context = {
            "run_id": job.get("run_id"),
            "attempt_id": job.get("job_id"),
            "workflow": job.get("workflow_slug"),
        }
        if config.timeout_minutes is not None:
            timeout_seconds = min(timeout_seconds, config.timeout_minutes * 60)
        try:
            client = self._github_client(config.repo, variables, connector_id, job, log)
            inputs = github_dispatch.build_inputs(config, _job_form_data(job), job.get("secret_fields"), context)
            status, error = DispatchRun(
                client, config, inputs,
                timeout_seconds=max(0, int(timeout_seconds)), log=log, publish_check=publish_check,
            ).execute()
        except Exception as e:  # token fetch, oversized inputs, unexpected responses
            logger.exception(f"GitHub dispatch step '{name}' failed")
            status, error = "failed", str(e)
        if error:
            log(error, stream="stderr")

        step_result = {
            "name": name,
            "index": index,
            "status": status,
            "started_at": started_at,
            "completed_at": datetime.now(timezone.utc).isoformat(),
            "exit_code": None,
            "stdout": "\n".join(lines),
            "stderr": error or "",
            "checks": checks,
            "continue_on_error": bool(step.get("continue_on_error", False)),
            "tool_versions": {},
        }
        if decision is not None:
            step_result["decision"] = decision
        _publish_event(log_publisher, _step_end_event(index, status, decision=decision))
        return step_result

    def _github_client(self, repo, variables, connector_id, job, log):
        """A GitHub client with the credentials the run's variables select. Explicit
        credentials never fall back to the connector."""
        auth = github_auth.select(variables if isinstance(variables, dict) else {})
        github_auth.mask(auth)
        if auth.kind == github_auth.CONNECTOR and not connector_id:
            raise github_auth.GitHubAuthError(
                "No GitHub credentials: the workflow has no GitHub connector and no "
                "GITHUB_TOKEN or GITHUB_APP_* variables")
        log(auth.description)
        tokens = github_auth.token_provider(auth, repo, lambda: self.vcs_credentials_client.fetch_token(
            connector_id, job_id=str(job.get("job_id", "")), repo=repo))
        if auth.kind == github_auth.CONNECTOR:
            return GitHubClient(tokens)
        return GitHubClient(tokens, api_url=auth.api_url, auth=auth.kind)

    @staticmethod
    def _close_log_stream(log_publisher, result):
        """Publish the failure reason (tagged to the responsible step) and stream_end."""
        _valid_statuses = {"success", "failed", "timeout", "paused", "cancelled"}
        stream_status = result["status"] if result["status"] in _valid_statuses else "failed"
        try:
            if stream_status not in ("success", "paused") and result["error"]:
                index = result.get("failed_step_index")
                if index is None:
                    # Failure happened during setup: attribute it to "Set up job".
                    log_publisher.publish_line(SETUP_STEP_NAME, "stderr", result["error"], step_index=0)
                    log_publisher.publish_event(_step_end_event(0, "failed"))
                else:
                    log_publisher.publish_line("Runner", "stderr", result["error"], step_index=index)
        except Exception:
            pass
        try:
            log_publisher.close(status=stream_status)
        except Exception:
            pass

    def start_consuming(self):
        """Start consuming jobs from Bentra API (continuous mode)"""
        logger.info(f"Starting continuous runner, polling {BENTRA_API_URL}...")
        while True:
            # Claimed already, even if a stop arrived during the poll: Bentra has no way to
            # hand it back, so it runs before the loop exits.
            job = self.claim_next()
            if job is None:
                break
            self.process_job(job)
        logger.info("Stopped claiming jobs; no job in progress. Exiting.")
        _report_health("idle", mode="continuous")

    def claim_next(self, once: bool = False) -> dict | None:
        """Long-poll jobs/next/ until a job is claimed. None once a stop is requested, or
        (with `once`) when nothing is queued. Failed polls are retried with a growing,
        jittered wait; ConnectivityTracker decides when to give up."""
        failures = 0
        while not _stopping.is_set():
            problem = None
            try:
                resp = self._session.get(
                    f"{BENTRA_API_URL}/api/v1/runner/jobs/next/",
                    timeout=35,
                )
            except requests.exceptions.RequestException as e:
                _connectivity.record_failure(exc=e)
                problem = f"Poll request failed: {type(e).__name__}: {e}"
            else:
                if resp.status_code == 204:
                    _connectivity.record_success()
                    failures = 0
                    if once:
                        return None
                    continue  # poll renewed presence; re-poll immediately
                if resp.ok:
                    _connectivity.record_success()
                    try:
                        job = resp.json()
                    except ValueError as e:
                        problem = f"Malformed job JSON from API: {e}"
                    else:
                        if isinstance(job, dict):
                            return job
                        problem = "Malformed job from API: not an object"
                else:
                    _connectivity.record_failure(resp=resp)
                    problem = (f"Unexpected status {resp.status_code}: "
                               f"{(resp.text or '')[:200]}")
            failures += 1
            delay = _poll_retry_delay(failures)
            logger.error(f"{problem}, retrying in {delay:.0f}s")
            if _connectivity.should_exit():
                logger.error(f"FATAL: {_connectivity.exit_reason()} — exiting")
                sys.exit(EXIT_INFRASTRUCTURE)
            _stopping.wait(delay)
        return None

    def heartbeat(self, job: dict) -> None:
        """Renew a job's lease for an executor that runs it (claimer side, handoff.py)."""
        self._session.put(
            f"{BENTRA_API_URL}/api/v1/runner/heartbeat/",
            json={"instance_id": RUNNER_INSTANCE_ID, "runner_name": RUNNER_NAME,
                  "version": __version__, "job_id": str(job.get("job_id", ""))},
            headers={ATTEMPT_TOKEN_HEADER: str(job.get("attempt_token") or "")},
            timeout=5,
        )

    def process_single_job(self):
        """
        Process exactly one job from API (ephemeral mode).

        Returns:
            int: Exit code indicating result
                - EXIT_SUCCESS (0): Job completed successfully
                - EXIT_JOB_FAILURE (1): Workflow execution failed
                - EXIT_INFRASTRUCTURE (2): Infrastructure error
                - EXIT_NO_MESSAGE (3): No message available
        """
        logger.info(f"Starting ephemeral runner, polling {BENTRA_API_URL}...")

        try:
            resp = self._session.get(
                f"{BENTRA_API_URL}/api/v1/runner/jobs/next/",
                timeout=35,
            )
        except requests.exceptions.RequestException as e:
            logger.error(f"Failed to poll for job: {e}")
            return EXIT_INFRASTRUCTURE

        if resp.status_code == 204:
            logger.info("No job available")
            return EXIT_NO_MESSAGE
        if not resp.ok:
            logger.error(f"Job poll returned {resp.status_code}: {(resp.text or '')[:200]}")
            return EXIT_INFRASTRUCTURE

        try:
            job = resp.json()
        except ValueError as e:
            logger.error(f"Malformed job JSON from API: {e}")
            return EXIT_INFRASTRUCTURE
        if not isinstance(job, dict):
            logger.error("Malformed job from API: not an object")
            return EXIT_INFRASTRUCTURE
        _report_health("active", mode="ephemeral", job_id=job.get("job_id"))
        self.process_job(job)
        return EXIT_SUCCESS if self.last_job_success else EXIT_JOB_FAILURE


def start_health_server(port=8080):
    """Start health check HTTP server"""
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class HealthCheckHandler(BaseHTTPRequestHandler):
        """HTTP handler for health checks"""

        def do_GET(self):
            """Handle GET requests"""
            if self.path == '/health':
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()

                health_status = {
                    "status": "healthy",
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "version": __version__
                }

                self.wfile.write(json.dumps(health_status).encode())

            elif self.path == '/ready':
                # Readiness probe - reflects real control-plane connectivity
                # state tracked by _connectivity, not just "server is running".
                ready = _connectivity.is_ready() and not _stopping.is_set()
                self.send_response(200 if ready else 503)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()

                ready_status = {
                    "status": "ready" if ready else "not_ready",
                    "timestamp": datetime.now(timezone.utc).isoformat()
                }

                self.wfile.write(json.dumps(ready_status).encode())

            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, format, *args):
            """Suppress default logging"""
            pass

    try:
        # The kubelet probes the pod's address: /health and /ready say nothing but up or not.
        server = HTTPServer(('0.0.0.0', port), HealthCheckHandler)  # nosec B104
        logger.info(f"Health check server started on port {port}")
        server.serve_forever()
    except Exception as e:
        logger.error(f"Failed to start health check server: {e}")


def parse_args():
    """Parse command line arguments"""
    parser = argparse.ArgumentParser(
        description='Bentra Workflow Runner - Executes workflows from Bentra API'
    )
    parser.add_argument(
        '--continuous',
        action='store_true',
        default=False,
        help='Run in continuous mode (long-running deployment). Default is ephemeral mode (single job).'
    )
    role = parser.add_mutually_exclusive_group()
    role.add_argument('--claimer', action='store_true',
                      help='Hold the pool token: claim jobs and hand them to the executor '
                           'container (handoff.py). Never runs a step.')
    role.add_argument('--executor', action='store_true',
                      help='Run the jobs the claimer hands over, without the pool token.')
    role.add_argument('--run-job', action='store_true',
                      help='Internal: run one job read from stdin (the executor\'s child).')
    role.add_argument('--prepare-env', action='store_true',
                      help='Internal: plan or build one module environment read from stdin.')
    role.add_argument('--cache-keeper', action='store_true',
                      help='Write the sealed environment cache (its own container, no token).')
    parser.add_argument('--once', action='store_true',
                        help='With --claimer/--executor: one job, then exit (one-job pods).')
    return parser.parse_args()


def run_claimer(once: bool) -> int:
    """The pool-token side of a claimer/executor pod (handoff.py)."""
    import handoff

    if not BENTRA_API_URL or not BENTRA_RUNNER_TOKEN:
        logger.error("BENTRA_API_URL and BENTRA_RUNNER_TOKEN are required")
        return EXIT_INFRASTRUCTURE
    runner = WorkflowRunner()
    claimer = handoff.Claimer(lambda: runner.claim_next(once=once), runner.heartbeat)
    if once:
        handled = claimer.run_once(stop_when_idle=True)
        claimer.stop()
        return EXIT_SUCCESS if handled else EXIT_NO_MESSAGE
    threading.Thread(target=start_health_server, daemon=True).start()
    _report_health("idle", mode="continuous")
    while not _stopping.is_set():
        claimer.run_once()
    claimer.stop()
    _report_health("idle", mode="continuous")
    return EXIT_SUCCESS


def run_executor(once: bool) -> int:
    """The step side: PID 1 of a container that has no pool token (handoff.py)."""
    import handoff

    if BENTRA_RUNNER_TOKEN:
        logger.error("The executor must not have BENTRA_RUNNER_TOKEN; only the claimer holds it")
        return EXIT_INFRASTRUCTURE
    import sealing
    from env_prepare import EnvPreparer

    # With a sealed cache, its locks are taken now, before any job has run, and held for
    # this container's life: a step must never find them free (sealing.py).
    sealer = None
    if sealing.SEALED_DIR is not None:
        try:
            sealer = sealing.Sealer.open()
        except sealing.SealError as exc:
            logger.error(f"The sealed cache is configured but can't be used: {exc}")
            return EXIT_INFRASTRUCTURE
    preparer = EnvPreparer(handoff.STATE_DIR, handoff.kill_everything_else, sealer)
    return handoff.Supervisor(run_job_reporting_a_crash, prepare=preparer.prepare).serve(once=once)


def run_job_reporting_a_crash(job: dict, run=None) -> int:
    """Run one job in a child process (handoff.run_job_in_child). A child that was killed
    (out of memory, most often) reported nothing, so the supervisor tells Bentra itself
    with the job's attempt token; otherwise the run would stay "running" until Bentra's
    reaper gave up on it."""
    import handoff

    code = run(job) if run else handoff.run_job_in_child(job, wind_down=_must_wind_down)
    if code >= 0 or not job.get("job_id"):
        return code
    try:
        name = signal.Signals(-code).name
    except ValueError:
        name = f"signal {-code}"
    logger.error(f"The job's process was killed ({name}); reporting job {job['job_id']} failed")
    now = datetime.now(timezone.utc).isoformat()
    runner = WorkflowRunner()
    runner._session.headers[ATTEMPT_TOKEN_HEADER] = str(job.get("attempt_token") or "")
    try:
        runner.post_completion(job["job_id"], {
            "run_id": job.get("run_id"), "status": "failed", "steps": [],
            "error": f"The job's process was killed ({name}), most often because it ran "
                     "out of memory",
            "started_at": now, "completed_at": now,
        })
    except Exception as e:  # reporting is best effort: the reaper is the backstop
        logger.error(f"Could not report the killed job: {e}")
    return code


def run_cache_keeper() -> int:
    """The sealed cache's only writer (sealing.py): its own container, no token."""
    import sealing

    if BENTRA_RUNNER_TOKEN:
        logger.error("The cache keeper must not have BENTRA_RUNNER_TOKEN")
        return EXIT_INFRASTRUCTURE
    if sealing.SEALED_DIR is None:
        logger.error("BENTRA_SEALED_CACHE is not set")
        return EXIT_INFRASTRUCTURE
    signal.signal(signal.SIGTERM, _request_stop)
    sealing.Keeper(sealing.SEALED_DIR).run_forever(stop=lambda: _stopping.is_set())
    return EXIT_SUCCESS


def prepare_env_from_stdin() -> int:
    """Plan or build one module environment (the executor's child, env_prepare.py)."""
    import env_prepare
    from handoff import make_undumpable

    make_undumpable()  # before the token is read: a module's setup runs as this same user
    try:
        payload = json.loads(sys.stdin.read())
    except json.JSONDecodeError as e:
        logger.error(f"The request handed over is not valid JSON: {e}")
        return EXIT_INFRASTRUCTURE
    runner = WorkflowRunner()
    return env_prepare.run_child(payload, BENTRA_API_URL, runner._session, runner.secrets_client)


def run_job_from_stdin() -> int:
    """One job (the executor's child process), with its attempt token only."""
    from handoff import adopt_plan_key, make_undumpable

    make_undumpable()  # before the token is read: steps run as this same user
    try:
        job = json.loads(sys.stdin.read())
    except json.JSONDecodeError as e:
        logger.error(f"The job handed over is not valid JSON: {e}")
        return EXIT_INFRASTRUCTURE
    job = adopt_plan_key(job)
    runner = WorkflowRunner()
    runner.process_job(job)
    return EXIT_SUCCESS if runner.last_job_success else EXIT_JOB_FAILURE


def _prefetched_job_text() -> str:
    """The job a Docker orchestrator claimed for this container, or "". It arrives as a
    file (BENTRA_PREFETCHED_JOB_FILE) that is deleted once read, so neither the container's
    configuration nor a later step holds the job's attempt token and password answers."""
    path = os.environ.get("BENTRA_PREFETCHED_JOB_FILE", "")
    if not path:
        return ""
    with open(path, encoding="utf-8") as handle:
        text = handle.read()
    try:
        os.unlink(path)
    except OSError as e:
        logger.warning(f"The job file could not be deleted: {e}")
    return text


def _load_plan_key_file() -> None:
    """RUNNER_PLAN_KEY from the file RUNNER_PLAN_KEY_FILE names (how a Docker orchestrator
    hands it over: never the container's environment), unless the key is already set. A file
    the orchestrator copied in next to the job file is deleted once read, so no step can read
    it; an operator's own key file (a mounted secret) is left alone."""
    path = os.environ.get(PLAN_KEY_FILE_ENV, "")
    if not path:
        return
    with open(path, encoding="utf-8") as handle:
        key = handle.read().strip()
    if not os.environ.get(PLAN_KEY_ENV) and key:
        os.environ[PLAN_KEY_ENV] = key
    job_file = os.environ.get("BENTRA_PREFETCHED_JOB_FILE", "")
    if not job_file or os.path.dirname(path) != os.path.dirname(job_file):
        return
    try:
        os.unlink(path)
    except OSError as e:
        logger.warning(f"The plan key file could not be deleted: {e}")


def _print_banner(version: str, mode: str) -> None:
    G = "\033[92m"   # bright green  — BENTRA letters
    C = "\033[96m"   # bright cyan   — bento box border
    Y = "\033[93m"   # bright yellow — dynamic values
    R = "\033[0m"    # reset

    print(
        f"\n{G}"
        "  ██████╗  ███████╗ ███╗   ██╗ ████████╗ ██████╗   █████╗ \n"
        "  ██╔══██╗ ██╔════╝ ████╗  ██║ ╚══██╔══╝ ██╔══██╗ ██╔══██╗\n"
        "  ██████╔╝ █████╗   ██╔██╗ ██║    ██║    ██████╔╝ ███████║\n"
        "  ██╔══██╗ ██╔══╝   ██║╚██╗██║    ██║    ██╔══██╗ ██╔══██║\n"
        "  ██████╔╝ ███████╗ ██║ ╚████║    ██║    ██║  ██║ ██║  ██║\n"
        f"  ╚═════╝  ╚══════╝ ╚═╝  ╚═══╝    ╚═╝    ╚═╝  ╚═╝ ╚═╝  ╚═╝{R}\n"
    )

    host = (BENTRA_API_URL.replace("https://", "").replace("http://", "")
            or "not configured")[:32]

    lw, rw = 32, 14
    l1 = "  workflow runner".ljust(lw)
    l2 = "".ljust(lw)
    l3 = f"  {host}".ljust(lw)
    r1 = f"  v{version}".ljust(rw)
    r2 = f"  {mode}".ljust(rw)
    r3 = "  mode".ljust(rw)
    h  = "═"

    print(
        f"{C}"
        f"  ╔{h*lw}╦{h*rw}╗\n"
        f"  ║{Y}{l1}{C}║{Y}{r1}{C}║\n"
        f"  ║{l2}╠{h*rw}╣\n"
        f"  ╠{h*lw}╣{Y}{r2}{C}║\n"
        f"  ║{Y}{l3}{C}║{r3}║\n"
        f"  ╚{h*lw}╩{h*rw}╝\n"
        f"{R}"
    )


def main():
    """Main entry point"""

    # Orchestrator fast-path: skip polling, process pre-claimed job directly.
    # Set by the Docker orchestrator when it has already claimed a job from the API.
    args = parse_args()
    if BENTRA_API_URL and not args.cache_keeper:
        problem = api_url_problem(BENTRA_API_URL, BENTRA_TLS_VERIFY)
        if problem:
            logger.error(problem)
            sys.exit(EXIT_INFRASTRUCTURE)
        if not BENTRA_TLS_VERIFY and not (args.run_job or args.prepare_env):
            logger.warning(
                "TLS verification is OFF (BENTRA_TLS_VERIFY=false): the runner token and "
                "every job's secrets can be read on the network. Development only.")

    try:
        _prefetched_raw = _prefetched_job_text()
        _load_plan_key_file()
    except OSError as e:
        logger.error(f"The job or plan key file could not be read: {e}")
        sys.exit(EXIT_INFRASTRUCTURE)
    if _prefetched_raw:
        if not BENTRA_API_URL:
            logger.error("BENTRA_API_URL is not configured")
            sys.exit(EXIT_INFRASTRUCTURE)
        # A stop request lets the job finish (the orchestrator waits for its workers).
        signal.signal(signal.SIGTERM, _request_stop)
        signal.signal(signal.SIGINT, _request_stop)
        # No BENTRA_RUNNER_TOKEN here: the orchestrator keeps it, job calls use the job's
        # attempt token.
        from handoff import make_undumpable

        make_undumpable()  # steps run as this same user
        try:
            _job = json.loads(_prefetched_raw)
        except json.JSONDecodeError as e:
            logger.error(f"The prefetched job is not valid JSON: {e}")
            sys.exit(EXIT_INFRASTRUCTURE)
        _print_banner(__version__, "prefetched")
        try:
            logger.info(f"Processing prefetched job: {_job.get('job_id', 'unknown')}")
            runner = WorkflowRunner()
            runner.process_job(_job)
        except Exception:
            # Exit code 1 tells the orchestrator "the worker reported the job itself", and
            # an uncaught error would exit 1 without having reported anything.
            logger.exception("The worker failed before it could report the job")
            sys.exit(EXIT_INFRASTRUCTURE)
        _exit = EXIT_SUCCESS if runner.last_job_success else EXIT_JOB_FAILURE
        logger.info(f"Exiting with code: {_exit}")
        sys.exit(_exit)

    if args.cache_keeper:  # talks to nothing but its own volumes
        _print_banner(__version__, "cache keeper")
        sys.exit(run_cache_keeper())
    if not BENTRA_API_URL:
        logger.error("BENTRA_API_URL is not configured")
        sys.exit(EXIT_INFRASTRUCTURE)
    if args.run_job:
        signal.signal(signal.SIGTERM, _request_wind_down)  # from handoff.run_job_in_child
        sys.exit(run_job_from_stdin())
    signal.signal(signal.SIGTERM, _request_stop)
    signal.signal(signal.SIGINT, _request_stop)
    if args.prepare_env:
        sys.exit(prepare_env_from_stdin())
    if args.claimer:
        _print_banner(__version__, "claimer")
        sys.exit(run_claimer(args.once))
    if args.executor:
        _print_banner(__version__, "executor")
        sys.exit(run_executor(args.once))
    if not BENTRA_RUNNER_TOKEN:
        logger.error("BENTRA_RUNNER_TOKEN is not configured")
        sys.exit(EXIT_INFRASTRUCTURE)

    _print_banner(__version__, "continuous" if args.continuous else "ephemeral")
    logger.warning(
        "This mode runs steps in the process that holds the runner token, so a step can "
        "read it. Local development only: use the Helm chart or the Docker orchestrator "
        "for real workloads.")

    runner = WorkflowRunner()

    if args.continuous:
        # Continuous mode: long-running deployment with health server
        logger.info("Starting in continuous mode (long-running deployment)")

        # Start health check server in background thread
        health_thread = threading.Thread(target=start_health_server, daemon=True)
        health_thread.start()

        # Register with control plane immediately so runner appears in UI on startup
        _report_health("idle", mode="continuous")

        # Start workflow runner (main thread) - consumes continuously
        runner.start_consuming()

    else:
        # Ephemeral mode: process single job and exit
        logger.info("Starting in ephemeral mode (single job)")

        # Process exactly one job
        exit_code = runner.process_single_job()

        # Exit with appropriate code
        logger.info(f"Exiting with code: {exit_code}")
        sys.exit(exit_code)


if __name__ == '__main__':
    main()
