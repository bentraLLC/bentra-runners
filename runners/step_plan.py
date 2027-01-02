"""Build the step plan a runner reports to Bentra before executing a workflow.

Index 0 is always the synthetic "Set up job" step (credentials, clone or local
source, YAML parse, tool setup, secrets), then "Prepare modules" when a step calls a
module, then one entry per ``workflow.yml`` step (or per step Bentra sent for a Stack
operation). The runner installs nothing for the workflow itself: its steps do.
"""
import github_dispatch
import module_step
import stack_step
import trigger_workflow
from iac import spec as iac_spec

SETUP_STEP_NAME = "Set up job"
KIND_SETUP = "setup"
KIND_DEPENDENCY = "dependency"
KIND_WORKFLOW = "workflow"
KIND_OUTPUTS = "outputs"
KIND_GITHUB_DISPATCH = "github_dispatch"
KIND_MODULE = module_step.KIND
KIND_TRIGGER_WORKFLOW = trigger_workflow.KIND
KIND_STACK = stack_step.KIND
PUBLISH_DATASETS_STEP_NAME = "Publish datasets"
UNNAMED_STEP = "Unnamed step"


def _planned(index: int, name: str, kind: str, command: str = "", continue_on_error: bool = False) -> dict:
    return {
        "index": index,
        "name": name,
        "kind": kind,
        "command": command,
        "continue_on_error": bool(continue_on_error),
    }


def build_step_plan(workflow: dict, publish_datasets: bool = False) -> list[dict]:
    plan = [_planned(0, SETUP_STEP_NAME, KIND_SETUP)]
    steps = [step for step in workflow.get("steps") or [] if isinstance(step, dict)]
    if module_step.uses_modules(steps):
        plan.append(_planned(len(plan), module_step.PREPARE_STEP_NAME, KIND_DEPENDENCY))
    for step in steps:
        if module_step.is_module_step(step):
            plan.append({
                **_planned(len(plan), step.get("name") or UNNAMED_STEP, KIND_MODULE,
                           command=module_step.describe(step),
                           continue_on_error=step.get("continue_on_error", False)),
                "module": module_step.plan_info(step),
            })
            continue
        if iac_spec.is_infrastructure_step(step):
            plan.append(_planned(len(plan), step.get("name") or UNNAMED_STEP, iac_spec.KIND,
                                 command=iac_spec.describe(step),
                                 continue_on_error=step.get("continue_on_error", False)))
            continue
        if trigger_workflow.is_trigger_step(step):
            plan.append(_planned(len(plan), step.get("name") or UNNAMED_STEP, KIND_TRIGGER_WORKFLOW,
                                 command=trigger_workflow.describe(step),
                                 continue_on_error=step.get("continue_on_error", False)))
            continue
        if stack_step.is_stack_step(step):
            plan.append(_planned(len(plan), step.get("name") or UNNAMED_STEP, KIND_STACK,
                                 command=stack_step.describe(step),
                                 continue_on_error=step.get("continue_on_error", False)))
            continue
        dispatch = github_dispatch.is_dispatch_step(step)
        plan.append(
            _planned(
                len(plan),
                step.get("name") or UNNAMED_STEP,
                KIND_GITHUB_DISPATCH if dispatch else KIND_WORKFLOW,
                command=github_dispatch.describe(step) if dispatch else step.get("run") or "",
                continue_on_error=step.get("continue_on_error", False),
            )
        )
    if publish_datasets:
        plan.append(_planned(len(plan), PUBLISH_DATASETS_STEP_NAME, KIND_OUTPUTS))
    return plan


def first_workflow_index(plan: list[dict]) -> int:
    """Index of the first workflow-kind step (== number of setup + dependency steps)."""
    return sum(1 for step in plan if step["kind"] in (KIND_SETUP, KIND_DEPENDENCY))
