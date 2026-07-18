"""Process job execution — single-shot data lookups (e.g. form dropdown options).

A process job clones a repo, reads a small manifest, runs one entrypoint
script, parses its final stdout line as JSON ({"output": ...}), and posts the
result back to the control plane. No steps, no log streaming.
"""
import json
import logging
import os
import shutil
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path

import yaml

from openbao_auth import ensure_openbao_token_in_env, fetch_variable_collection_secrets

logger = logging.getLogger(__name__)

STDERR_TAIL_CHARS = 2000
DEFAULT_PROCESS_TIMEOUT = 30

RUNTIME_COMMANDS = {
    "python": ["python3"],
    "bash": ["bash"],
    "node": ["node"],
}


def _load_manifest(workspace_dir: str, manifest_path: str):
    path = Path(workspace_dir) / manifest_path
    if not path.exists():
        return None, f"Process manifest not found: {manifest_path}"
    try:
        with open(path, "r") as f:
            manifest = yaml.safe_load(f)
    except Exception as e:
        return None, f"Failed to parse process manifest: {e}"
    if not isinstance(manifest, dict):
        return None, "Invalid process manifest: expected top-level object"
    return manifest, None


# Bridges the control plane's language enum onto RUNTIME_COMMANDS keys.
LANGUAGE_RUNTIMES = {
    "python": "python",
    "javascript": "node",
    "bash": "bash",
}


def _materialize_local_source(workspace_dir: str, source: dict):
    """Write a local process's inline files into the workspace.

    Returns (runtime, entrypoint_path, error) — error is None on success.
    """
    language = str(source.get("language", "")).lower()
    runtime = LANGUAGE_RUNTIMES.get(language)
    if runtime is None:
        return None, None, (
            f"Unsupported language '{language}'; expected one of {sorted(LANGUAGE_RUNTIMES)}"
        )

    workspace = Path(workspace_dir).resolve()
    for file_entry in source.get("files", []):
        rel_path = str(file_entry.get("path", ""))
        target = (workspace / rel_path).resolve()
        if not rel_path or not str(target).startswith(str(workspace)):
            return None, None, f"Invalid file path in source payload: {rel_path!r}"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(file_entry.get("content", ""))

    entrypoint = str(source.get("entrypoint", ""))
    entrypoint_file = workspace / entrypoint
    if not entrypoint or not entrypoint_file.exists():
        return None, None, f"Entrypoint not found in source payload: {entrypoint!r}"

    return runtime, entrypoint_file, None


def _prepare_environment(params: dict, secrets: dict, job: dict) -> dict:
    env = os.environ.copy()
    env["BENTO_PROCESS_ID"] = str(job.get("process_id") or "")
    env["BENTO_PROCESS_RUN_ID"] = str(job.get("job_id") or "")

    for key, value in (params or {}).items():
        env_key = str(key).upper()
        if isinstance(value, list):
            env[env_key] = ",".join(str(v) for v in value)
        elif isinstance(value, bool):
            env[env_key] = "true" if value else "false"
        elif isinstance(value, dict):
            env[env_key] = json.dumps(value)
        else:
            env[env_key] = str(value)

    # OpenBao secrets override params (higher priority), keys already uppercased
    for key, value in (secrets or {}).items():
        env[key] = str(value)

    return env


def _parse_output(stdout: str):
    """Parse the last non-empty stdout line as {"output": ...}."""
    lines = [line for line in (stdout or "").splitlines() if line.strip()]
    if not lines:
        return None, "Process produced no stdout; expected a JSON line {\"output\": ...}"
    try:
        parsed = json.loads(lines[-1])
    except json.JSONDecodeError:
        return None, "Last stdout line is not valid JSON; expected {\"output\": ...}"
    if not isinstance(parsed, dict) or "output" not in parsed:
        return None, "Stdout JSON must be an object with an \"output\" key"
    return parsed["output"], None


def run_process_job(runner, job: dict) -> bool:
    """Execute a process job end to end. Returns True on success.

    `runner` is the WorkflowRunner instance — reused for its HTTP session,
    VCS credentials client, clone logic, and heartbeat plumbing.
    """
    from worker import BENTRA_API_URL, RUNNER_INSTANCE_ID, ActiveHeartbeat, __version__

    workspace_dir = None
    job_id = job.get("job_id", "unknown")
    result = {"status": "failed", "output": None, "error": ""}
    heartbeat = ActiveHeartbeat(
        runner._session, BENTRA_API_URL, RUNNER_INSTANCE_ID, __version__, str(job_id)
    )
    heartbeat.start()
    logger.info(f"Processing process job: {job_id}")

    try:
        workspace_dir = tempfile.mkdtemp(prefix="process_")

        source = job.get("source")
        if source:
            # Local process: files ship inline in the payload — no clone, no manifest.
            runtime, entrypoint_file, err = _materialize_local_source(
                workspace_dir, source
            )
            if err:
                result["error"] = err
                return False
            try:
                timeout = int(job.get("timeout_seconds") or DEFAULT_PROCESS_TIMEOUT)
            except (TypeError, ValueError):
                timeout = DEFAULT_PROCESS_TIMEOUT
        else:
            # Fetch clone token (vcs_connector may be null for public repos)
            clone_token = None
            vcs_connector = job.get("vcs_connector")
            if vcs_connector:
                try:
                    clone_token = runner.vcs_credentials_client.fetch_token(
                        vcs_connector.get("id")
                    )
                except Exception as e:
                    result["error"] = f"Failed to fetch VCS credentials: {e}"
                    return False

            repo = job.get("repo") or {}
            vcs_type = vcs_connector.get("vcs_type", "github") if vcs_connector else "github"
            if not runner.clone_repository(
                repo.get("url", ""),
                repo.get("branch") or "main",
                clone_token,
                workspace_dir,
                vcs_type=vcs_type,
            ):
                result["error"] = "Failed to clone repository after 3 attempts"
                return False

            manifest, err = _load_manifest(
                workspace_dir, job.get("entrypoint_path") or ".bento/process/process.yml"
            )
            if err:
                result["error"] = err
                return False

            runtime = str(manifest.get("runtime", "python")).lower()
            if runtime not in RUNTIME_COMMANDS:
                result["error"] = (
                    f"Unsupported runtime '{runtime}'; expected one of {sorted(RUNTIME_COMMANDS)}"
                )
                return False

            entrypoint = manifest.get("entrypoint", "")
            if not entrypoint:
                result["error"] = "Process manifest is missing 'entrypoint'"
                return False
            entrypoint_file = Path(workspace_dir) / entrypoint
            if not entrypoint_file.exists():
                result["error"] = f"Entrypoint not found in repository: {entrypoint}"
                return False

            try:
                timeout = int(
                    manifest.get("timeout_seconds")
                    or job.get("timeout_seconds")
                    or DEFAULT_PROCESS_TIMEOUT
                )
            except (TypeError, ValueError):
                timeout = DEFAULT_PROCESS_TIMEOUT

        # OpenBao: pod-identity token exchange + per-job secret paths
        openbao_secrets = {}
        openbao_info = job.get("openbao") or {}
        if openbao_info.get("variable_collection_ids") or openbao_info.get("variables"):
            auth_err = ensure_openbao_token_in_env()
            if auth_err:
                result["error"] = f"OpenBao auth failed: {auth_err}"
                return False
            secrets_err, openbao_secrets = fetch_variable_collection_secrets({
                "mount_point": openbao_info.get("mount_point", "bento"),
                "variable_collection_ids": openbao_info.get("variable_collection_ids", []),
                "workflow_variables": openbao_info.get("variables", []),
            })
            if secrets_err:
                result["error"] = f"OpenBao secret fetch failed: {secrets_err}"
                return False

        params = job.get("params") or {}
        params_path = Path(workspace_dir) / "process_params.json"
        params_path.write_text(json.dumps({"params": params}, indent=2))

        env = _prepare_environment(params, openbao_secrets, job)

        command = RUNTIME_COMMANDS[runtime] + [str(entrypoint_file)]
        try:
            proc = subprocess.run(
                command,
                cwd=workspace_dir,
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            result["status"] = "timeout"
            result["error"] = f"Process exceeded timeout of {timeout} seconds"
            return False

        if proc.returncode != 0:
            stderr_tail = (proc.stderr or "")[-STDERR_TAIL_CHARS:]
            result["error"] = (
                f"Process exited with code {proc.returncode}: {stderr_tail}"
            )
            return False

        output, parse_err = _parse_output(proc.stdout)
        if parse_err:
            result["error"] = parse_err
            return False

        result["status"] = "success"
        result["output"] = output
        logger.info(f"Process job {job_id} completed successfully")
        return True

    except Exception as e:
        logger.exception("Unexpected error during process execution")
        result["error"] = f"Unexpected error: {e}"
        return False

    finally:
        heartbeat.stop()

        if workspace_dir and os.path.exists(workspace_dir):
            try:
                shutil.rmtree(workspace_dir)
            except Exception as e:
                logger.error(f"Failed to cleanup workspace: {e}")

        payload = {
            "status": result["status"],
            "output": result["output"],
            "error": result["error"],
            "completed_at": datetime.now().isoformat(),
            "runner_version": __version__,
        }
        try:
            resp = runner._session.post(
                f"{BENTRA_API_URL}/api/v1/runner/processes/runs/{job_id}/complete/",
                json=payload,
                timeout=30,
            )
            resp.raise_for_status()
            logger.info(f"Posted process completion for job {job_id}")
        except Exception as e:
            logger.error(f"Failed to post process completion: {e}")
