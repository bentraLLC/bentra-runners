"""Workflow steps that run a module action.

    - id: workspace
      name: Create workspace
      module:
        name: example-module
        version: "1.2.0"
        action: create_workspace
        auth:                          # one of the methods its module.yaml accepts
          type: token
          token: ${{ vars.TF_TOKEN }}
        inputs:
          name: ${{ inputs.workspace_name }}

Bentra validated the step when the workflow version was cut and pinned the package
(the job's ``modules``). Here the step is checked against those pins, the packages are
prepared before any step runs, and each action runs through module_contract. The step's
``auth`` resolves against the run's inputs and variables (never step outputs), the fields the
module marks secret are masked, and the action reads it from $BENTRA_AUTH_FILE.
"""
import logging
from datetime import datetime, timezone

import masking
import module_auth
import module_contract
import module_expressions
from module_manager import ModuleError

logger = logging.getLogger(__name__)

STEP_KEY = "module"
KIND = "module"
PREPARE_STEP_NAME = "Prepare modules"
MAX_TIMEOUT_MINUTES = 1440


def is_module_step(step: dict) -> bool:
    return STEP_KEY in step


def uses_modules(steps) -> bool:
    return any(isinstance(step, dict) and is_module_step(step) for step in steps)


def describe(step: dict) -> str:
    """What the run page shows as the step's command."""
    spec = step.get(STEP_KEY)
    if not isinstance(spec, dict):
        return "module"
    return f"{spec.get('name')}@{spec.get('version')} {spec.get('action')}"


def plan_info(step: dict) -> dict:
    spec = step.get(STEP_KEY) or {}
    return {key: spec[key] for key in ("name", "version", "action")
            if isinstance(spec.get(key), str)}


def validate_steps(steps, locks) -> str:
    """"" when every module step is well formed and pinned by the job, else the problem."""
    pinned = {(lock.get("name"), lock.get("version")) for lock in locks or []}
    for number, step in enumerate(steps, start=1):
        if not is_module_step(step):
            continue
        spec = step[STEP_KEY]
        where = f"step {number} ({step.get('name') or 'unnamed'})"
        if "run" in step:
            return f"{where}: a step has either module or run, not both"
        if not isinstance(spec, dict):
            return f"{where}: module must be a mapping"
        for key in ("name", "version", "action"):
            if not isinstance(spec.get(key), str) or not spec[key]:
                return f"{where}: module.{key} is required"
        if not isinstance(spec.get("inputs", {}), dict):
            return f"{where}: module.inputs must be a mapping"
        auth = spec.get("auth")
        if auth is not None and not (isinstance(auth, dict) and isinstance(auth.get("type"), str)):
            return f"{where}: module.auth must be a mapping with a type"
        if (spec["name"], spec["version"]) not in pinned:
            return (f"{where}: {spec['name']} {spec['version']} is not pinned by this "
                    "workflow version")
    return ""


def step_timeout(step: dict, action: dict, manifest: dict, ceiling: float) -> float:
    """Seconds this action may run: the step's, else the action's, else the module's
    default, never above ``ceiling`` (the runner's step timeout and what is left of the
    run's)."""
    minutes = step.get("timeout_minutes")
    if isinstance(minutes, int) and not isinstance(minutes, bool) and minutes > 0:
        wanted = min(minutes, MAX_TIMEOUT_MINUTES) * 60
    else:
        wanted = action.get("timeout_seconds") or (manifest.get("defaults") or {}).get(
            "timeout_seconds") or ceiling
    return max(1.0, min(float(wanted), float(ceiling)))


def resolve_auth(spec, inputs_context: dict, variables: dict, manifest) -> dict | None:
    """The step's ``auth`` with its expressions resolved. None when the step passes none.

    The fields the module marks secret are masked for the rest of the job; plain fields are
    not (masking is job-wide substring replacement). When the manifest doesn't declare the
    method, every value is masked."""
    if spec is None:
        return None
    resolved = module_expressions.resolve(spec, {"inputs": inputs_context, "vars": variables})
    secret = module_auth.secret_fields(manifest, resolved.get("type"))
    masking.add_active(str(value) for key, value in resolved.items()
                       if key != "type" and value not in (None, "")
                       and (secret is None or key in secret))
    return resolved


class ModuleSteps:
    """A job's module steps: the prepared packages and the outputs collected so far."""

    def __init__(self, manager, job: dict, packages_dir: str):
        self._manager = manager
        self._job = job
        self._packages_dir = packages_dir
        self._prepared: dict = {}
        self.outputs: dict = {}  # step id -> outputs

    def prepare(self, log, build=None) -> str:
        """Fetch, verify and ready every pinned package (``build``: what the job gives
        their environment builds). "" or the reason it can't run."""
        try:
            for lock in self._job.get("modules") or []:
                self._prepared[(lock["name"], lock["version"])] = self._manager.prepare(
                    str(self._job["job_id"]), lock, self._packages_dir, log=log, build=build)
        except ModuleError as exc:
            return str(exc)
        except KeyError as exc:
            return f"The job's module list is missing {exc}."
        return ""

    def execute(self, step: dict, index: int, ceiling: float, inputs_context: dict,
                variables: dict, publish_line) -> dict:
        """Run one module step and return its step result (never raises)."""
        spec = step[STEP_KEY]
        name = step.get("name") or "Unnamed step"
        result = {
            "name": name, "index": index, "status": "failed", "exit_code": -1,
            "started_at": datetime.now(timezone.utc).isoformat(), "completed_at": None,
            "stdout": "", "stderr": "", "checks": [], "outputs": {},
            "continue_on_error": bool(step.get("continue_on_error", False)),
        }
        lines = {"stdout": [], "stderr": []}

        def on_line(stream: str, text: str) -> None:
            lines[stream].append(text)
            publish_line(stream, text)

        error = self._run(step, spec, index, ceiling, inputs_context, variables, on_line,
                          result)
        if error:
            on_line("stderr", error)
        result["stdout"] = "\n".join(lines["stdout"])[:10000]
        result["stderr"] = "\n".join(lines["stderr"])[:10000]
        result["completed_at"] = datetime.now(timezone.utc).isoformat()
        return result

    def _run(self, step, spec, index, ceiling, inputs_context, variables, on_line,
             result) -> str:
        module = self._prepared.get((spec["name"], spec["version"]))
        if module is None:
            return f"{spec['name']} {spec['version']} was not prepared for this run."
        action = module.action(spec["action"])
        if action is None:
            return f"{spec['name']} {spec['version']} has no action '{spec['action']}'."
        try:
            inputs = module_expressions.resolve(spec.get("inputs") or {}, {
                "steps": self.outputs, "inputs": inputs_context, "vars": variables,
            })
        except module_expressions.ExpressionError as exc:
            return str(exc)
        problem = module_contract.validate_inputs(action, inputs)
        if problem:
            return problem
        try:
            auth = resolve_auth(spec.get("auth"), inputs_context, variables, module.manifest)
        except module_expressions.ExpressionError as exc:
            return f"auth: {exc}"
        outcome = module_contract.run_action(
            module, action, inputs, auth, self._context(step, spec, index),
            step_timeout(step, action, module.manifest, ceiling), on_line,
            step_outputs=self.outputs,
        )
        result["status"], result["exit_code"] = outcome.status, outcome.exit_code
        if outcome.status != "success":
            return outcome.error
        masking.add_active(module_contract.secret_output_values(action, outcome.outputs))
        result["outputs"] = masking.mask_value(outcome.outputs, masking.active())
        if isinstance(step.get("id"), str):
            self.outputs[step["id"]] = outcome.outputs
        return ""

    def _context(self, step, spec, index) -> dict:
        job = self._job
        return {
            "run_id": job.get("run_id"),
            "job_id": job.get("job_id"),
            "workflow_id": job.get("workflow_id"),
            "step": {"id": step.get("id"), "name": step.get("name"), "index": index},
            "module": {"name": spec["name"], "version": spec["version"],
                       "action": spec["action"]},
        }
