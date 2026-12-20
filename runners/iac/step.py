"""One job's infrastructure steps.

    validate   init -backend=false, validate
    plan       init, plan -out (optionally -destroy / -refresh-only), show -json; the plan
               bundle is uploaded to Bentra and its changes reported. Outputs: has_changes,
               add, change, destroy, replace, plan_id.
    apply      download the plan made by the plan step (this attempt's, or after an approval
               the earlier attempt's from the job's ``stack.plans``), restore the lock file,
               init, apply the saved plan, report the inventory. Outputs: the non-sensitive
               engine outputs.

The engine runs in the workflow's working directory joined with ``stack.directory``. What the
runner writes there for a step (backend override, tfvars, plan file, .terraform) is removed
when the step ends. The engine's environment is the run's own (inputs and variables) plus the
Stack's env variables, TF_VAR_* for HCL values, the http backend's TF_HTTP_* settings
(backend.py says why they are not in a file), TF_IN_AUTOMATION=1, TF_INPUT=0 and a plugin
cache that lasts for this job only. Plan and apply steps also sign in through the Stack's
identities (identity.py): token files kept fresh while the step runs, removed after it.

``has_changes`` is the text "true" or "false": conditions compare without converting types,
and ``if: steps.plan.outputs.has_changes == 'true'`` is how an apply step asks.
"""
import logging
import shutil
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

import masking

from . import backend, identity, inventory, plan_bundle, spec, variables
from .errors import IacError, StepTimeout
from .process import INTERRUPT_GRACE_SECONDS, Engine

logger = logging.getLogger(__name__)

KEPT_OUTPUT_CHARS = 10000
INVENTORY_SECONDS = 120.0
LOCK_TIMEOUT = "-lock-timeout=60s"
COMMON = ("-input=false", "-no-color")
ENGINE_DATA_DIR = ".terraform"


class InfrastructureSteps:
    def __init__(self, *, job: dict, steps: list, first_index: int, run_dir: str, api,
                 engines, environment: Callable[[], dict], stack_variables,
                 bentra_url: str, tls_verify: bool = True, outputs: dict | None = None,
                 scratch_root: str | None = None, grace: float = INTERRUPT_GRACE_SECONDS):
        self._stack = job.get("stack") if isinstance(job.get("stack"), dict) else {}
        self._run_id = str(job.get("run_id") or "")
        self._run_dir = run_dir
        self._api = api
        self._engines = engines
        self._environment = environment
        self._stack_variables = stack_variables
        self._bentra_url = bentra_url
        self._tls_verify = tls_verify
        self._scratch_root = scratch_root
        self._grace = grace
        self._sources = spec.plan_sources(steps, first_index)
        earlier = self._stack.get("plans")
        self._earlier_plans = earlier if isinstance(earlier, dict) else {}
        self._own_plans: dict = {}
        self._scratch: str | None = None
        self._binary: str | None = None
        self.outputs = outputs if outputs is not None else {}  # step id -> outputs

    def close(self) -> None:
        """Remove the job's engine, plugin cache and captured output."""
        if self._scratch:
            shutil.rmtree(self._scratch, ignore_errors=True)
            self._scratch = None
            self._binary = None

    # -- one step --------------------------------------------------------------------

    def execute(self, step: dict, index: int, ceiling: float, publish_line) -> dict:
        """Run one infrastructure step and return its step result (never raises)."""
        result = {
            "name": step.get("name") or "Unnamed step", "index": index, "status": "failed",
            "exit_code": -1, "started_at": datetime.now(timezone.utc).isoformat(),
            "completed_at": None, "stdout": "", "stderr": "", "checks": [], "outputs": {},
            "continue_on_error": bool(step.get("continue_on_error", False)),
            "tool_versions": self._tool_versions(),
        }
        lines = {"stdout": [], "stderr": []}

        def on_line(stream: str, text: str) -> None:
            lines[stream].append(text)
            publish_line(stream, text)

        try:
            outputs = self._run(step, index, ceiling, on_line)
        except StepTimeout as exc:
            result["status"] = "timeout"
            on_line("stderr", str(exc))
        except IacError as exc:
            on_line("stderr", str(exc))
        except Exception as exc:  # a bug here must fail the step, not the whole job
            logger.exception("Infrastructure step failed unexpectedly")
            on_line("stderr", f"The infrastructure step failed unexpectedly "
                              f"({type(exc).__name__}).")
        else:
            result["status"], result["exit_code"] = "success", 0
            result["outputs"] = masking.mask_value(outputs, masking.active())
            if isinstance(step.get("id"), str):
                self.outputs[step["id"]] = outputs
        for stream in ("stdout", "stderr"):
            text = masking.mask("\n".join(lines[stream]), masking.active())
            result[stream] = text[:KEPT_OUTPUT_CHARS]
        result["completed_at"] = datetime.now(timezone.utc).isoformat()
        return result

    def _run(self, step: dict, index: int, ceiling: float, on_line) -> dict:
        try:
            step_spec = spec.read(step[spec.STEP_KEY])
        except ValueError as exc:
            raise IacError(str(exc)) from exc
        deadline = time.monotonic() + spec.step_timeout(step, ceiling)
        directory = self._directory()
        if step_spec.operation == spec.PLAN:
            plan_bundle.check_ready(self._stack)  # before the engine runs
        engine_variables = variables.split(self._stack_variables)
        if engine_variables.refused:
            on_line("stderr", "Stack variables not exported to the engine (reserved names): "
                              + ", ".join(engine_variables.refused))
        uses_backend = step_spec.operation != spec.VALIDATE
        identities = identity.read(self._stack) if uses_backend else ()
        binary = self._engine_binary(lambda message: on_line("stdout", message))
        env = self._engine_env(engine_variables, uses_backend)
        sign_in = identity.CloudSignIn(identities, self._api.identity_token,
                                       self._scratch_dir(), run_id=self._run_id,
                                       on_line=on_line)
        try:
            env = sign_in.apply(env)
            engine = Engine(binary, directory, env, deadline, on_line, self._scratch_dir(),
                            grace=self._grace)
            if uses_backend:
                backend.write_override(directory, self._stack.get("backend"),
                                       self._tls_verify)
            variables.write_tfvars(directory, engine_variables.tfvars)
            if step_spec.operation == spec.VALIDATE:
                return self._validate(engine)
            if step_spec.operation == spec.PLAN:
                return self._plan(engine, step, step_spec, index, on_line)
            return self._apply(engine, index, on_line)
        except OSError as exc:
            raise IacError(f"The runner could not prepare the Terraform root: "
                           f"{exc.strerror or type(exc).__name__}.") from exc
        finally:
            sign_in.stop()
            self._clean(directory)

    # -- operations ------------------------------------------------------------------

    def _validate(self, engine: Engine) -> dict:
        engine.run("init", "-backend=false", *COMMON)
        engine.run("validate", "-no-color")
        return {}

    def _plan(self, engine: Engine, step: dict, step_spec, index: int, on_line) -> dict:
        engine.run("init", *COMMON)
        mode = (["-destroy"] if step_spec.destroy else []) + (
            ["-refresh-only"] if step_spec.refresh_only else [])
        engine.run("plan", *COMMON, LOCK_TIMEOUT, f"-out={plan_bundle.PLAN_FILE}", *mode)
        summary = plan_bundle.summarize(
            engine.read_json("show", "-json", plan_bundle.PLAN_FILE), step_spec.refresh_only)
        serial, lineage = self._state_identity(engine)
        body = plan_bundle.seal(plan_bundle.build(engine.cwd), self._stack)
        digest = plan_bundle.sha256_hex(body)
        key = spec.plan_key(step, index)
        plan_id = self._api.upload_plan(key, body, digest, plan_bundle.summary_header(
            summary, step_spec.destroy, step_spec.refresh_only, serial, lineage))
        self._own_plans[key] = {"id": plan_id, "sha256": digest}
        self._api.post_changes(plan_id, list(summary.changes))
        if summary.truncated:
            on_line("stderr", f"Only the first {plan_bundle.MAX_CHANGES} changed resources "
                              "are listed in Bentra; the plan itself is complete.")
        on_line("stdout", "Plan saved in Bentra." if summary.has_changes
                else "Plan saved in Bentra: no changes.")
        return {"has_changes": "true" if summary.has_changes else "false",
                **summary.counts(), "plan_id": plan_id}

    def _apply(self, engine: Engine, index: int, on_line) -> dict:
        self._restore_plan(engine.cwd, index)
        engine.run("init", *COMMON)
        shown = None
        try:
            engine.run("apply", *COMMON, LOCK_TIMEOUT, plan_bundle.PLAN_FILE)
        finally:
            # Also after a failed or interrupted apply: it may have created resources.
            shown = self._report_inventory(engine, on_line)
        return inventory.step_outputs(shown)

    def _restore_plan(self, directory: str, index: int) -> None:
        key = self._sources.get(index)
        record = self._own_plans.get(key) or self._earlier_plans.get(key)
        if key is None or not isinstance(record, dict) or not record.get("id"):
            raise IacError("There is no saved plan for this step to apply: its plan step "
                           "did not run in this run, or made no plan.")
        body, stated = self._api.download_plan(str(record["id"]))
        digest = plan_bundle.sha256_hex(body)
        expected = str(record.get("sha256") or "").lower()
        if (stated and stated != digest) or (expected and expected != digest):
            raise IacError("The downloaded plan does not match its checksum.")
        plan_bundle.restore(plan_bundle.unseal(body, self._stack), directory)

    def _report_inventory(self, engine: Engine, on_line):
        """Post what the state holds now. A failure here is reported in the log and does
        not change the apply's own result. Returns the state as shown, or None."""
        shown = None
        try:
            engine.allow(INVENTORY_SECONDS)
            shown = engine.read_json("show", "-json") or {}
            serial, lineage = self._state_identity(engine)
            body, cut = inventory.payload(shown, serial, lineage)
            self._api.post_inventory(body)
            on_line("stdout", f"Reported {len(body['resources'])} resources and "
                              f"{len(body['outputs'])} outputs to Bentra.")
            if cut:
                on_line("stderr", f"Bentra lists the first {inventory.MAX_RESOURCES} resources "
                                  f"and {inventory.MAX_OUTPUTS} outputs; this Stack has more.")
        except (IacError, OSError) as exc:
            on_line("stderr", f"The Stack's resource list in Bentra was not updated: "
                              f"{exc if isinstance(exc, IacError) else type(exc).__name__}")
        return shown

    def _state_identity(self, engine: Engine) -> tuple:
        """(serial, lineage) of Bentra-managed state; (None, None) for a customer backend."""
        if not backend.is_bentra_managed(self._stack):
            return None, None
        return inventory.state_identity(engine.read_json("state", "pull"))

    # -- the step's surroundings -----------------------------------------------------

    def _tool_versions(self) -> dict:
        engine, version = self._stack.get("engine"), self._stack.get("engine_version")
        return {str(engine): str(version)} if engine and version else {}

    def _directory(self) -> str:
        """The Terraform root: ``stack.directory`` inside the working directory."""
        relative = str(self._stack.get("directory") or "")
        root = Path(self._run_dir).resolve()
        directory = (root / relative).resolve()
        if directory != root and root not in directory.parents:
            raise IacError(f"The Stack's directory '{relative}' is outside the workflow's "
                           "working directory.")
        if not directory.is_dir():
            raise IacError(f"The Stack's directory '{relative}' is not in the workflow's "
                           "files.")
        return str(directory)

    def _scratch_dir(self) -> str:
        if self._scratch is None:
            self._scratch = tempfile.mkdtemp(prefix="iac_", dir=self._scratch_root)
        return self._scratch

    def _engine_binary(self, log) -> str:
        """Resolved once per job: later steps reuse the unpacked executable."""
        if self._binary is None:
            destination = Path(self._scratch_dir(), "engine")
            destination.mkdir(exist_ok=True)
            self._binary = self._engines.resolve(
                self._stack.get("engine"), self._stack.get("engine_version"),
                str(destination), log)
        return self._binary

    def _engine_env(self, engine_variables, uses_backend: bool) -> dict:
        plugins = Path(self._scratch_dir(), "plugin-cache")
        plugins.mkdir(exist_ok=True)
        env = dict(self._environment())
        env.update(engine_variables.env)
        env.update({"TF_IN_AUTOMATION": "1", "TF_INPUT": "0",
                    "TF_PLUGIN_CACHE_DIR": str(plugins), "CHECKPOINT_DISABLE": "1"})
        if uses_backend:
            state_env = backend.engine_env(self._stack.get("backend"), self._bentra_url)
            masking.add_active([state_env.get(backend.PASSWORD_ENV)])
            env.update(state_env)
        return env

    @staticmethod
    def _clean(directory: str) -> None:
        backend.remove_override(directory)
        variables.remove_tfvars(directory)
        Path(directory, plan_bundle.PLAN_FILE).unlink(missing_ok=True)
        shutil.rmtree(Path(directory, ENGINE_DATA_DIR), ignore_errors=True)
