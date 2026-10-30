#!/usr/bin/env python
import json
import os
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
from urllib.parse import urlsplit, urlunsplit
from git import Repo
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
import github_dispatch
from github_client import GitHubClient, TokenProvider
from github_step import CHECK_NAME as GITHUB_CHECK_NAME, DispatchRun
from control_plane_health import ConnectivityTracker
import masking
from masking import mask, mask_steps
from vcs_credentials_client import VCSCredentialsClient

# Exit codes for ephemeral mode
EXIT_SUCCESS = 0
EXIT_JOB_FAILURE = 1
EXIT_INFRASTRUCTURE = 2
EXIT_NO_MESSAGE = 3

# Configure logging
logging.basicConfig(
    level=os.environ.get('LOG_LEVEL', 'INFO'),
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
# The job's secret values never reach the console (pod logs) either.
masking.install_console_masking()
logger = logging.getLogger(__name__)

# Configuration from environment variables
BENTRA_API_URL = os.environ.get('BENTRA_API_URL', '').rstrip('/')
BENTRA_RUNNER_TOKEN = os.environ.get('BENTRA_RUNNER_TOKEN', '')
_tls_verify_raw = os.environ.get('BENTRA_TLS_VERIFY', 'true').lower()
BENTRA_TLS_VERIFY = _tls_verify_raw not in ('false', '0', 'no')
EXECUTION_TIMEOUT = int(os.environ.get('EXECUTION_TIMEOUT', 1800))  # 30 minutes
STEP_TIMEOUT = int(os.environ.get('STEP_TIMEOUT', 300))  # 5 minutes
COMPLETION_ATTEMPTS = 5  # backoff 2+4+8+16s: rides out a Bentra deploy or reload

# Log streaming configuration
LOG_STREAMING_ENABLED = os.environ.get('LOG_STREAMING_ENABLED', 'true').lower() == 'true'

# Canonical workflow definition path inside a cloned repo (must match the Bento control plane).
DEFAULT_WORKFLOW_FILE_PATH = ".bento/workflow/workflow.yml"

# Every step runs under a strict shell: any failing command (including inside a
# pipe) fails the step, so a workflow can't silently continue past an error.
STEP_SHELL = ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c"]

# Runner credentials that must never be visible to user-authored steps.
_STEP_ENV_DENYLIST = {"BENTRA_RUNNER_TOKEN"}
_STEP_ENV_DENY_PREFIXES = ("OPENBAO_", "BAO_", "VAULT_")


def child_env_base() -> dict:
    """Copy of the runner's environment with runner/secret-store credentials removed."""
    return {
        k: v
        for k, v in os.environ.items()
        if k not in _STEP_ENV_DENYLIST and not k.startswith(_STEP_ENV_DENY_PREFIXES)
    }

__version__ = os.getenv("RUNNER_VERSION", "dev")

VARIABLES_FILE = "bento_variables.json"

RUNNER_INSTANCE_ID = os.environ.get("HOSTNAME", socket.gethostname())
RUNNER_NAME: str = os.environ.get("BENTRA_RUNNER_NAME", "") or RUNNER_INSTANCE_ID
RUNNER_LABELS: str = os.environ.get("BENTRA_RUNNER_LABELS", "")

# Shared by the poll loop (records outcomes) and the health server's /ready
# handler (reads live state) — see control_plane_health.py.
_connectivity = ConnectivityTracker()

# Set by SIGTERM/SIGINT: stop claiming jobs, finish the one in progress, exit 0. Python is
# PID 1 in the container, which ignores SIGTERM unless a handler is installed.
_stopping = threading.Event()


def _request_stop(signum, _frame) -> None:
    if not _stopping.is_set():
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

    Sends PUT /api/v1/runner/heartbeat/ so Bento knows the runner is still alive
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


class ToolVersionManager:
    """Manages tool version switching using version managers (tfenv, tofuenv)"""

    def __init__(self):
        self.tfenv_path = "/opt/tfenv/bin/tfenv"
        self.tofuenv_path = "/opt/tofuenv/bin/tofuenv"
        self.current_terraform_version = None
        self.current_opentofu_version = None

    def set_terraform_version(self, version):
        """
        Set Terraform version using tfenv

        Args:
            version: Terraform version string (e.g., "1.5.6", "latest")

        Returns:
            bool: True if successful, False otherwise
        """
        if not version:
            logger.info("No Terraform version specified, using default")
            return True

        try:
            logger.info(f"Setting Terraform version to {version}")

            # Check if version is installed
            result = subprocess.run(
                [self.tfenv_path, "list"],
                capture_output=True,
                text=True,
                timeout=10
            )

            if version not in result.stdout:
                logger.info(f"Installing Terraform {version}")
                install_result = subprocess.run(
                    [self.tfenv_path, "install", version],
                    capture_output=True,
                    text=True,
                    timeout=120  # 2 minutes for installation
                )

                if install_result.returncode != 0:
                    logger.error(f"Failed to install Terraform {version}: {install_result.stderr}")
                    return False

            # Switch to version
            use_result = subprocess.run(
                [self.tfenv_path, "use", version],
                capture_output=True,
                text=True,
                timeout=10
            )

            if use_result.returncode != 0:
                logger.error(f"Failed to switch to Terraform {version}: {use_result.stderr}")
                return False

            self.current_terraform_version = version
            logger.info(f"Successfully set Terraform version to {version}")
            return True

        except subprocess.TimeoutExpired:
            logger.error(f"Timeout setting Terraform version to {version}")
            return False
        except Exception as e:
            logger.exception(f"Error setting Terraform version: {e}")
            return False

    def set_opentofu_version(self, version):
        """
        Set OpenTofu version using tofuenv

        Args:
            version: OpenTofu version string (e.g., "1.7.0", "latest")

        Returns:
            bool: True if successful, False otherwise
        """
        if not version:
            logger.info("No OpenTofu version specified, using default")
            return True

        try:
            logger.info(f"Setting OpenTofu version to {version}")

            # Check if version is installed
            result = subprocess.run(
                [self.tofuenv_path, "list"],
                capture_output=True,
                text=True,
                timeout=10
            )

            if version not in result.stdout:
                logger.info(f"Installing OpenTofu {version}")
                install_result = subprocess.run(
                    [self.tofuenv_path, "install", version],
                    capture_output=True,
                    text=True,
                    timeout=120
                )

                if install_result.returncode != 0:
                    logger.error(f"Failed to install OpenTofu {version}: {install_result.stderr}")
                    return False

            # Switch to version
            use_result = subprocess.run(
                [self.tofuenv_path, "use", version],
                capture_output=True,
                text=True,
                timeout=10
            )

            if use_result.returncode != 0:
                logger.error(f"Failed to switch to OpenTofu {version}: {use_result.stderr}")
                return False

            self.current_opentofu_version = version
            logger.info(f"Successfully set OpenTofu version to {version}")
            return True

        except subprocess.TimeoutExpired:
            logger.error(f"Timeout setting OpenTofu version to {version}")
            return False
        except Exception as e:
            logger.exception(f"Error setting OpenTofu version: {e}")
            return False

    def get_current_versions(self):
        """Get currently active tool versions"""
        versions = {}

        try:
            # Get Terraform version
            tf_result = subprocess.run(
                ["terraform", "version", "-json"],
                capture_output=True,
                text=True,
                timeout=5
            )
            if tf_result.returncode == 0:
                import json
                tf_data = json.loads(tf_result.stdout)
                versions["terraform"] = tf_data.get("terraform_version")
        except:
            pass

        try:
            # Get OpenTofu version
            tofu_result = subprocess.run(
                ["tofu", "version", "-json"],
                capture_output=True,
                text=True,
                timeout=5
            )
            if tofu_result.returncode == 0:
                import json
                tofu_data = json.loads(tofu_result.stdout)
                versions["opentofu"] = tofu_data.get("terraform_version")
        except:
            pass

        return versions


class RetryPolicy:
    """Manages retry logic for workflow executions"""

    DEFAULT_POLICY = {
        "max_attempts": 1,
        "backoff_type": "exponential",
        "initial_delay_seconds": 5,
        "max_delay_seconds": 60,
        "retry_on_timeout": False,
        "retryable_exit_codes": []
    }

    def __init__(self, workflow_config=None, step_config=None):
        """
        Initialize retry policy from workflow and step configuration

        Args:
            workflow_config: Workflow-level retry configuration
            step_config: Step-level retry configuration (overrides workflow)
        """
        # Start with defaults
        self.policy = self.DEFAULT_POLICY.copy()

        # Apply workflow-level config
        if workflow_config and "retry" in workflow_config:
            self.policy.update(workflow_config["retry"])

        # Apply step-level config (highest priority)
        if step_config and "retry" in step_config:
            self.policy.update(step_config["retry"])

    def should_retry(self, attempt_number, exit_code, is_timeout):
        """
        Determine if an execution should be retried

        Args:
            attempt_number: Current attempt number (1-indexed)
            exit_code: Exit code from failed execution
            is_timeout: Whether the failure was due to timeout

        Returns:
            bool: True if should retry, False otherwise
        """
        # Check if we've exceeded max attempts
        if attempt_number >= self.policy["max_attempts"]:
            logger.info(f"Max retry attempts ({self.policy['max_attempts']}) reached")
            return False

        # Check timeout retry policy
        if is_timeout:
            should_retry = self.policy.get("retry_on_timeout", False)
            logger.info(f"Timeout failure, retry_on_timeout={should_retry}")
            return should_retry

        # Check exit code whitelist (if specified)
        retryable_codes = self.policy.get("retryable_exit_codes", [])
        if retryable_codes:
            should_retry = exit_code in retryable_codes
            logger.info(f"Exit code {exit_code}, retryable_codes={retryable_codes}, retry={should_retry}")
            return should_retry

        # Default: retry on any non-zero exit code
        return exit_code != 0

    def calculate_delay(self, attempt_number):
        """
        Calculate delay before next retry attempt

        Args:
            attempt_number: Current attempt number (1-indexed)

        Returns:
            int: Delay in seconds
        """
        initial_delay = self.policy["initial_delay_seconds"]
        max_delay = self.policy["max_delay_seconds"]
        backoff_type = self.policy["backoff_type"]

        if backoff_type == "fixed":
            return initial_delay

        elif backoff_type == "exponential":
            # Exponential backoff: delay = initial * (2 ^ (attempt - 1))
            delay = initial_delay * (2 ** (attempt_number - 1))
            return min(delay, max_delay)

        else:
            logger.warning(f"Unknown backoff type '{backoff_type}', using fixed delay")
            return initial_delay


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

        # Initialize structured logger with execution context
        self.logger = StructuredLogger(
            name="WorkflowExecutor",
            execution_id=execution_id,
            workflow_id=workflow_id
        )

    def _prepare_environment(self):
        """Prepare environment variables from form data"""
        env = child_env_base()

        # Inject BENTO_ system vars
        env['BENTO_EXECUTION_ID'] = str(self.execution_id or '')
        env['BENTO_WORKFLOW_ID'] = str(self.workflow_id or '')

        # Flatten form_data to UPPER_SNAKE_CASE env vars
        for key, value in self.form_data.items():
            env[key.upper()] = env_value(value)

        # OpenBao secrets override form_data (higher priority)
        for key, value in self.openbao_secrets.items():
            env[key] = str(value)  # already uppercased

        # Set after secrets so a secret can't redirect uploads or inputs.
        if self.datasets_dir:
            env['BENTRA_DATASETS'] = self.datasets_dir
        if self.inputs_dir:
            env['BENTRA_INPUTS'] = self.inputs_dir
        if self.variables:
            env['BENTRA_VARIABLES'] = str(self.workspace_dir / VARIABLES_FILE)

        return env

    def _write_bento_files(self, env):
        """Write bento.env and bento_inputs.json to workspace for user automation."""
        import json as _json

        bento_keys = {k for k in env if k.startswith('BENTO_')}
        form_keys = {k.upper() for k in self.form_data}

        # bento.env — sourceable bash file
        lines = ['# Bento form inputs']
        for key in sorted(form_keys):
            value = env.get(key, '')
            escaped = value.replace('"', '\\"')
            lines.append(f'{key}="{escaped}"')
        lines.append('')
        lines.append('# Bento system')
        for key in sorted(bento_keys):
            value = env.get(key, '')
            escaped = value.replace('"', '\\"')
            lines.append(f'{key}="{escaped}"')
        lines.append('')

        env_path = self.workspace_dir / 'bento.env'
        env_path.write_text('\n'.join(lines))

        # bento_inputs.json — normalized form_data as typed JSON
        json_path = self.workspace_dir / 'bento_inputs.json'
        json_path.write_text(_json.dumps(self.form_data, indent=2))

        # bento_variables.json — every variable, "Treat as JSON" ones as real lists/objects.
        # Owner-only: it holds secret values (already in the step env).
        if self.variables:
            variables_path = self.workspace_dir / VARIABLES_FILE
            fd = os.open(variables_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, 'w') as f:
                _json.dump(self.variables, f, indent=2)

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
        """Read lines from a pipe, log each in real time, and accumulate."""
        for line in pipe:
            stripped = line.rstrip('\n')
            log_fn(stripped)
            lines_out.append(line)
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
    ):
        """Execute a single workflow step under a strict shell, publishing
        step_start / step_check / step_end events around it."""
        step_config = step_config or {}
        logger.info(f"Executing step: {step_name}")
        self._apply_step_tool_versions(step_config)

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

        try:
            self._run_step_process(step_name, step_command, step_index, step_timeout, step_result)
        except Exception as e:
            step_result["status"] = "failed"
            step_result["exit_code"] = -1
            step_result["stderr"] = f"Exception during execution: {str(e)}"
            logger.exception(f"Exception executing step '{step_name}'")
            self.logger.audit(
                "step_exception", step=step_name, error=str(e),
                duration_seconds=time.time() - step_start_time,
            )

        self._apply_failed_checks(step_result)
        step_result["completed_at"] = datetime.now(timezone.utc).isoformat()
        self._publish_event({
            "type": "step_end",
            "index": step_index,
            "status": step_result["status"],
            "exit_code": step_result["exit_code"],
            "completed_at": step_result["completed_at"],
            "tool_versions": step_result["tool_versions"],
        })
        return step_result

    def _apply_step_tool_versions(self, step_config):
        tools = step_config.get("tools") or {}
        if "terraform_version" in tools:
            self.tool_manager.set_terraform_version(tools["terraform_version"])
            self.logger.audit("tool_version_set", tool="terraform", version=tools["terraform_version"], scope="step")
        if "opentofu_version" in tools:
            self.tool_manager.set_opentofu_version(tools["opentofu_version"])
            self.logger.audit("tool_version_set", tool="opentofu", version=tools["opentofu_version"], scope="step")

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

    def _run_step_process(self, step_name, step_command, step_index, step_timeout, step_result):
        import threading

        env = self._prepare_environment()
        self._write_bento_files(env)
        step_start_time = time.time()

        process = subprocess.Popen(
            [*STEP_SHELL, step_command],
            cwd=self.workspace_dir,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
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
            process.kill()
            timed_out = True
        stdout_thread.join(timeout=5)
        stderr_thread.join(timeout=5)

        step_result["stdout"] = "".join(stdout_lines)[:10000]  # Limit to 10KB
        step_result["stderr"] = "".join(stderr_lines)[:10000]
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

    def install_dependencies(self, first_index=1):
        """Install Python and Node.js dependencies if requirements files exist.
        Steps are numbered from ``first_index`` to match the reported plan."""
        results = []
        index = first_index

        # Install Python dependencies
        requirements_file = Path(self.workspace_dir) / "requirements.txt"
        if requirements_file.exists():
            logger.info("Installing Python dependencies from requirements.txt")
            result = self.execute_step(
                "Install Python dependencies",
                "pip install --no-cache-dir -r requirements.txt",
                step_index=index, step_kind=KIND_DEPENDENCY,
            )
            results.append(result)
            index += 1
            if result["status"] != "success":
                return results  # Stop if pip install fails

        # Install Node.js dependencies
        package_json = Path(self.workspace_dir) / "package.json"
        if package_json.exists():
            logger.info("Installing Node.js dependencies from package.json")
            result = self.execute_step(
                "Install Node.js dependencies",
                "npm install --production",
                step_index=index, step_kind=KIND_DEPENDENCY,
            )
            results.append(result)
            if result["status"] != "success":
                return results  # Stop if npm install fails

        return results


# Maps VCS connector type -> function building the HTTPS "userinfo" (user:pass)
# portion of a clone URL for that provider. New connector types register here.
_CLONE_USERINFO_BUILDERS = {
    "github": lambda token: f"x-access-token:{token}",
    "gitlab": lambda token: f"oauth2:{token}",
}


def _inject_clone_credentials(repo_url: str, token: str | None, vcs_type: str) -> str:
    """Return repo_url with HTTP Basic auth credentials injected for the given
    connector type. Unregistered vcs_types are left unmodified (unauthenticated
    clone) rather than guessing an auth scheme."""
    if not token:
        return repo_url

    builder = _CLONE_USERINFO_BUILDERS.get(vcs_type)
    if builder is None:
        return repo_url

    parts = urlsplit(repo_url)
    if not parts.scheme.startswith("http"):
        return repo_url

    netloc = f"{builder(token)}@{parts.hostname}"
    if parts.port:
        netloc = f"{netloc}:{parts.port}"

    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def _clone_target_problem(repo_url: str, ref: str) -> str | None:
    """Why repo_url/ref must not reach git, or None. Both come from the job payload, so a value
    git could read as an option, a non-HTTP transport (ext::, file://) or an env reference is
    refused before GitPython's own guards are relied on."""
    parts = urlsplit(repo_url or "")
    if parts.scheme not in ("https", "http") or not parts.hostname:
        return "repository URL must be http(s)"
    if any(c in repo_url for c in "$`\\") or any(c.isspace() for c in repo_url):
        return "repository URL contains disallowed characters"
    if not ref or ref.startswith("-"):
        return "branch/tag must not be empty or start with '-'"
    if any(c.isspace() or not c.isprintable() for c in ref):
        return "branch/tag contains whitespace or control characters"
    return None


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


def _step_end_event(index: int, status: str, exit_code=None, tool_versions=None) -> dict:
    return {
        "type": "step_end",
        "index": index,
        "status": status,
        "exit_code": exit_code,
        "completed_at": datetime.now(timezone.utc).isoformat(),
        "tool_versions": tool_versions or {},
    }


def _write_source_files(workspace_dir: str, files: list) -> str | None:
    """Materialize Bento-managed workflow files. Returns an error string if any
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


def _clone_ref(repo: dict) -> str:
    """Tag-tracking workflows run the pinned tag; everything else runs the branch head."""
    if repo.get("tracking_mode") == "tag" and repo.get("tag"):
        return repo["tag"]
    return repo["branch"]


class WorkflowRunner:
    """Main workflow runner that processes jobs from Bentra API"""

    def __init__(self):
        # Track job outcome for ephemeral mode
        self.last_job_success = None

        # Setup HTTP session with bearer token auth and identity headers
        self._session = requests.Session()
        self._session.verify = BENTRA_TLS_VERIFY
        self._session.headers["Authorization"] = f"Bearer {BENTRA_RUNNER_TOKEN}"
        self._session.headers["X-Runner-Instance-Id"] = RUNNER_INSTANCE_ID
        self._session.headers["X-Runner-Name"] = RUNNER_NAME
        self._session.headers["X-Runner-Version"] = __version__

        self.vcs_credentials_client = VCSCredentialsClient(
            api_url=BENTRA_API_URL,
            session=self._session,
        )
        self.secrets_client = SecretsClient(api_url=BENTRA_API_URL, session=self._session)

    @staticmethod
    def _sanitize_secret(value, secret):
        if not secret:
            return value
        return str(value).replace(secret, "***")

    @staticmethod
    def head_commit_sha(repo_dir) -> str:
        """SHA of the checked-out commit, so Bentra can attribute the run to the exact code;
        "" when it cannot be read (never fails the job)."""
        try:
            return Repo(repo_dir).head.commit.hexsha
        except Exception as e:
            logger.warning("Could not read HEAD commit in %s: %s", repo_dir, e)
            return ""

    def clone_repository(self, repo_url, branch, token, target_dir, vcs_type="github", execution_logger=None):
        """Clone a repository with retry logic, authenticating per the connector's vcs_type."""
        max_retries = 3
        retry_delay = 2

        problem = _clone_target_problem(repo_url, branch)
        if problem:
            logger.error("Refusing to clone: %s", problem)
            if execution_logger:
                execution_logger.audit("git_clone_rejected", reason=problem)
            return False

        repo_url = _inject_clone_credentials(repo_url, token, vcs_type)

        clone_start_time = time.time()

        sanitized_repo_url = self._sanitize_secret(repo_url, token)
        if execution_logger:
            execution_logger.audit("git_clone_start", repo_url=sanitized_repo_url, branch=branch)

        for attempt in range(max_retries):
            try:
                logger.info(f"Cloning repository {sanitized_repo_url} (attempt {attempt + 1}/{max_retries})")
                Repo.clone_from(repo_url, target_dir, branch=branch, depth=1)
                logger.info("Repository cloned successfully")

                clone_duration = time.time() - clone_start_time

                if execution_logger:
                    execution_logger.audit("git_clone_success", duration_seconds=clone_duration)

                return True
            except Exception as e:
                logger.error(
                    "Failed to clone repository (attempt %s): %s",
                    attempt + 1,
                    self._sanitize_secret(e, token),
                )
                if attempt < max_retries - 1:
                    time.sleep(retry_delay * (2 ** attempt))  # Exponential backoff
                else:
                    clone_duration = time.time() - clone_start_time

                    if execution_logger:
                        execution_logger.audit(
                            "git_clone_failed",
                            error=self._sanitize_secret(e, token),
                            duration_seconds=clone_duration
                        )

                    return False

        return False

    def load_workflow(self, workspace_dir, workflow_file_path):
        """Load and parse workflow YAML file"""
        try:
            workflow_path = Path(workspace_dir) / workflow_file_path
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
            "commit_sha": result.get("commit_sha", ""),
            "runner_version": __version__,
        }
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
                if resp.status_code < 500:
                    break
            if attempt < COMPLETION_ATTEMPTS:
                sleep(2 ** attempt)
        logger.error(f"Failed to post completion: {error}")

    def process_job(self, job: dict) -> None:
        """Process a workflow job: set up the workspace, report the step plan to
        Bentra, execute the steps, and post the completion result."""
        workspace_dir = None
        datasets_dir = None
        inputs_dir = None
        self._declared_inputs = []
        masking.clear_active()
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

        try:
            job_id = job["job_id"]
            logger.info(f"Processing job: {job_id}")

            heartbeat = ActiveHeartbeat(self._session, BENTRA_API_URL, RUNNER_INSTANCE_ID, __version__, str(job_id))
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
                )

            masking.add_active(_password_values(job))
            execution_logger.audit("workflow_received", attempt_number=1)
            _publish_event(log_publisher, _step_start_event(0, SETUP_STEP_NAME, "setup"))

            workspace_dir = tempfile.mkdtemp(prefix="workflow_")
            logger.info(f"Created workspace: {workspace_dir}")

            workflow_file_path = self._prepare_workspace(job, workspace_dir, execution_logger, result)
            if workflow_file_path is None:
                return

            loaded = self._load_and_plan(workspace_dir, workflow_file_path, log_publisher, result, job=job)
            if loaded is None:
                return
            workflow, plan, declarations = loaded

            executor = WorkflowExecutor(
                workspace_dir,
                _job_form_data(job),
                workflow_config=workflow,
                timeout=job.get("metadata", {}).get("timeout_seconds", EXECUTION_TIMEOUT),
                execution_id=result["execution_id"],
                workflow_id=result["workflow_id"],
                log_publisher=log_publisher,
            )

            if declarations:
                datasets_dir = tempfile.mkdtemp(prefix="datasets_")
                executor.datasets_dir = datasets_dir
            if self._declared_inputs:
                inputs_dir = tempfile.mkdtemp(prefix="inputs_")
                executor.inputs_dir = inputs_dir

            if not self._finish_setup(executor, job_id, log_publisher, result):
                return

            first_index = first_workflow_index(plan)
            dependency_steps = executor.install_dependencies(first_index=1)
            result["steps"].extend(dependency_steps)
            if any(step["status"] != "success" for step in dependency_steps):
                result["error"] = "Dependency installation failed"
                result["status"] = "failed"
                result["failed_step_index"] = _last_index(dependency_steps)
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
            self.last_job_success = result["status"] == "success"

            if log_publisher is not None:
                self._close_log_stream(log_publisher, result)

            for scratch in (datasets_dir, inputs_dir):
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

    # -- process_job helpers ---------------------------------------------------

    def _prepare_workspace(self, job, workspace_dir, execution_logger, result):
        """Populate the workspace from the job's source (Bento-managed files) or
        by cloning its VCS repo. Returns the workflow file path, or None on failure
        (with result["error"] set)."""
        source = job.get("source")
        if source:
            error = _write_source_files(workspace_dir, source.get("files") or [])
            if error:
                _fail(result, error)
                return None
            return source.get("workflow_file_path") or DEFAULT_WORKFLOW_FILE_PATH

        clone_token = None
        vcs_connector = job.get("vcs_connector")
        if vcs_connector:
            connector_id = vcs_connector.get("id")
            auth_type = vcs_connector.get("auth_type")
            execution_logger.audit(
                "vcs_credentials_fetch_start", connector_id=connector_id, auth_type=auth_type
            )
            try:
                clone_token = self.vcs_credentials_client.fetch_token(
                    connector_id, job_id=str(job["job_id"])
                )
                masking.add_active([clone_token])
                execution_logger.audit(
                    "vcs_credentials_fetch_success", connector_id=connector_id, auth_type=auth_type
                )
            except Exception as e:
                execution_logger.audit(
                    "vcs_credentials_fetch_failed",
                    connector_id=connector_id, auth_type=auth_type, error=str(e),
                )
                _fail(result, (
                    "Failed to fetch VCS credentials "
                    f"(connector_id={connector_id}, auth_type={auth_type}): {e}"
                ))
                return None

        vcs_type = vcs_connector.get("vcs_type", "github") if vcs_connector else "github"
        clone_success = self.clone_repository(
            job["repo"]["url"],
            _clone_ref(job["repo"]),
            clone_token,
            workspace_dir,
            vcs_type=vcs_type,
            execution_logger=execution_logger
        )
        if not clone_success:
            _fail(result, "Failed to clone repository after 3 attempts")
            return None
        result["commit_sha"] = self.head_commit_sha(workspace_dir)

        # Bento sends the path under `repo`; older control planes sent it at the top level.
        return (
            (job.get("repo") or {}).get("workflow_file_path")
            or job.get("workflow_file_path")
            or DEFAULT_WORKFLOW_FILE_PATH
        )

    def _load_and_plan(self, workspace_dir, workflow_file_path, log_publisher, result, job=None):
        """Parse the workflow YAML, build the step plan and submit it to Bentra.
        Returns (workflow, plan) or None on failure / veto."""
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

        declarations, error = job_datasets.declared_datasets(workflow)
        inputs, inputs_error = job_datasets.declared_inputs(workflow)
        if error or inputs_error:
            _fail(result, f"Invalid workflow YAML format: {error or inputs_error}")
            return None
        job = job or {}
        dispatch_error = github_dispatch.validate_steps(
            [step for step in workflow["steps"] if isinstance(step, dict)],
            _job_form_data(job),
            job.get("secret_fields"),
            has_connector=bool((job.get("vcs_connector") or {}).get("id")),
        )
        if dispatch_error:
            _fail(result, f"Invalid workflow YAML format: {dispatch_error}")
            return None
        plan = build_step_plan(workflow, workspace_dir, publish_datasets=bool(declarations))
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

    def _finish_setup(self, executor, job_id, log_publisher, result):
        """Tool versions + run secrets close out the "Set up job" step."""
        tool_setup_result = executor.setup_workflow_tools()
        if tool_setup_result["errors"]:
            result["tool_setup"] = tool_setup_result
            _fail(result, f"Tool setup failed: {', '.join(tool_setup_result['errors'])}")
            return False
        result["tool_versions"] = tool_setup_result

        # Resolved variables come from Bentra, scoped to this run. The runner
        # never contacts the secret store directly.
        try:
            executor.openbao_secrets = self.secrets_client.fetch_run_secrets(job_id)
            executor.variables = self.secrets_client.variables
        except RuntimeError as e:
            _fail(result, f"Secret fetch failed: {e}")
            return False
        masking.add_active(self.secrets_client.secret_values)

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

    def _run_workflow_steps(self, executor, steps, first_index, log_publisher, result, job=None):
        """Execute workflow.yml steps in order. Fail-fast unless a failed step
        declares continue_on_error; the run is still reported failed."""
        overall_timeout = executor.timeout
        start_time = time.time()
        executed_steps_count = 0
        run_failed_by = None

        for offset, step in enumerate(_dict_steps(steps)):
            index = first_index + offset
            if time.time() - start_time > overall_timeout:
                result["error"] = f"Workflow execution exceeded timeout of {overall_timeout} seconds"
                result["status"] = "timeout"
                return

            step_name = step.get("name") or "Unnamed step"
            if github_dispatch.is_dispatch_step(step):
                executed_steps_count += 1
                remaining = overall_timeout - (time.time() - start_time)
                step_result = self._execute_dispatch_step(step, index, job or {}, remaining, log_publisher)
                result["steps"].append(step_result)
                if step_result["status"] == "success":
                    continue
                failure = f"Step '{step_name}' {step_result['status']}"
                if step_result.get("continue_on_error") and step_result["status"] != "timeout":
                    logger.warning(f"{failure} (continue_on_error)")
                    run_failed_by = run_failed_by or (failure, index)
                    continue
                result["error"] = failure
                result["status"] = step_result["status"]
                result["failed_step_index"] = index
                return

            step_command = step.get("run", "")
            if not step_command:
                logger.warning(f"Step '{step_name}' has no 'run' command, skipping")
                _publish_event(log_publisher, _step_end_event(index, "skipped"))
                continue

            executed_steps_count += 1
            step_result = executor.execute_step(
                step_name, step_command, step_config=step, step_index=index, step_kind=KIND_WORKFLOW
            )
            result["steps"].append(step_result)
            if step_result["status"] == "success":
                continue

            failure = f"Step '{step_name}' {step_result['status']}"
            if step_result.get("continue_on_error") and step_result["status"] != "timeout":
                logger.warning(f"{failure} (continue_on_error)")
                run_failed_by = run_failed_by or (failure, index)
                continue
            result["error"] = failure
            result["status"] = step_result["status"]
            result["failed_step_index"] = index
            return

        if executed_steps_count == 0:
            _fail(result, f"Workflow contains no executable steps (`run` or `{github_dispatch.STEP_KEY}`)")
        elif run_failed_by is not None:
            result["error"], result["failed_step_index"] = run_failed_by
            result["status"] = "failed"
        else:
            result["status"] = "success"

    def _execute_dispatch_step(self, step, index, job, timeout_seconds, log_publisher):
        """Trigger a GitHub Actions workflow and wait for it (validated at plan time)."""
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
        tokens = TokenProvider(lambda: self.vcs_credentials_client.fetch_token(
            connector_id, job_id=str(job.get("job_id", "")), repo=config.repo
        ))
        context = {
            "run_id": job.get("run_id"),
            "attempt_id": job.get("job_id"),
            "workflow": job.get("workflow_slug"),
        }
        if config.timeout_minutes is not None:
            timeout_seconds = min(timeout_seconds, config.timeout_minutes * 60)
        try:
            inputs = github_dispatch.build_inputs(config, _job_form_data(job), job.get("secret_fields"), context)
            status, error = DispatchRun(
                GitHubClient(tokens), config, inputs,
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
        _publish_event(log_publisher, _step_end_event(index, status))
        return step_result

    @staticmethod
    def _close_log_stream(log_publisher, result):
        """Publish the failure reason (tagged to the responsible step) and stream_end."""
        _valid_statuses = {"success", "failed", "timeout"}
        stream_status = result["status"] if result["status"] in _valid_statuses else "failed"
        try:
            if stream_status != "success" and result["error"]:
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
        while not _stopping.is_set():
            try:
                resp = self._session.get(
                    f"{BENTRA_API_URL}/api/v1/runner/jobs/next/",
                    timeout=35,
                )
                if resp.status_code == 204:
                    _connectivity.record_success()
                    continue  # poll renewed presence; re-poll immediately
                if resp.ok:
                    _connectivity.record_success()
                    try:
                        job = resp.json()
                    except ValueError as e:
                        logger.error(f"Malformed job JSON from API: {e}, retrying in 5s")
                        _stopping.wait(5)
                        continue
                    # Claimed already, even if a stop arrived during the poll: Bento has
                    # no way to hand it back, so it runs before the loop exits.
                    self.process_job(job)
                else:
                    _connectivity.record_failure(resp=resp)
                    logger.error(
                        f"Unexpected status {resp.status_code}, retrying in 5s: "
                        f"{(resp.text or '')[:200]}"
                    )
                    if _connectivity.should_exit():
                        logger.error(f"FATAL: {_connectivity.exit_reason()} — exiting")
                        sys.exit(EXIT_INFRASTRUCTURE)
                    _stopping.wait(5)
            except requests.exceptions.RequestException as e:
                _connectivity.record_failure(exc=e)
                logger.error(f"Poll request failed: {e}, retrying in 5s")
                if _connectivity.should_exit():
                    logger.error(f"FATAL: {_connectivity.exit_reason()} — exiting")
                    sys.exit(EXIT_INFRASTRUCTURE)
                _stopping.wait(5)
        logger.info("Stopped claiming jobs; no job in progress. Exiting.")
        _report_health("idle", mode="continuous")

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

        job = resp.json()
        _report_health("active", mode="ephemeral", job_id=job.get("job_id"))
        self.process_job(job)
        return EXIT_SUCCESS if self.last_job_success else EXIT_JOB_FAILURE


def start_health_server(port=8080):
    """Start health check HTTP server"""
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import threading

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
                    "version": "2.0.0"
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
        server = HTTPServer(('0.0.0.0', port), HealthCheckHandler)
        logger.info(f"Health check server started on port {port}")
        server.serve_forever()
    except Exception as e:
        logger.error(f"Failed to start health check server: {e}")


def parse_args():
    """Parse command line arguments"""
    parser = argparse.ArgumentParser(
        description='Bento Workflow Runner - Executes workflows from Bentra API'
    )
    parser.add_argument(
        '--continuous',
        action='store_true',
        default=False,
        help='Run in continuous mode (long-running deployment). Default is ephemeral mode (single job).'
    )
    return parser.parse_args()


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
    import threading

    # Orchestrator fast-path: skip polling, process pre-claimed job directly.
    # Set by the Docker orchestrator when it has already claimed a job from the API.
    _prefetched_raw = os.environ.get("BENTRA_PREFETCHED_JOB", "")
    if _prefetched_raw:
        if not BENTRA_API_URL:
            logger.error("BENTRA_API_URL is not configured")
            sys.exit(EXIT_INFRASTRUCTURE)
        if not BENTRA_RUNNER_TOKEN:
            logger.error("BENTRA_RUNNER_TOKEN is not configured")
            sys.exit(EXIT_INFRASTRUCTURE)
        try:
            _job = json.loads(_prefetched_raw)
        except json.JSONDecodeError as e:
            logger.error(f"BENTRA_PREFETCHED_JOB is not valid JSON: {e}")
            sys.exit(EXIT_INFRASTRUCTURE)
        _print_banner(__version__, "prefetched")
        logger.info(f"Processing prefetched job: {_job.get('job_id', 'unknown')}")
        _report_health("active", mode="prefetched", job_id=_job.get("job_id"))
        runner = WorkflowRunner()
        runner.process_job(_job)
        _exit = EXIT_SUCCESS if runner.last_job_success else EXIT_JOB_FAILURE
        logger.info(f"Exiting with code: {_exit}")
        sys.exit(_exit)

    if not BENTRA_API_URL:
        logger.error("BENTRA_API_URL is not configured")
        sys.exit(EXIT_INFRASTRUCTURE)
    if not BENTRA_RUNNER_TOKEN:
        logger.error("BENTRA_RUNNER_TOKEN is not configured")
        sys.exit(EXIT_INFRASTRUCTURE)

    args = parse_args()
    _print_banner(__version__, "continuous" if args.continuous else "ephemeral")
    signal.signal(signal.SIGTERM, _request_stop)
    signal.signal(signal.SIGINT, _request_stop)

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
