"""Reading a step's ``infrastructure`` value.

    - id: plan
      infrastructure: plan              # validate | plan | apply
    - infrastructure:
        operation: plan
        destroy: true                   # or refresh_only: true
    - approval: true
      infrastructure:
        operation: apply
        plan: plan                      # the plan step's id; default: the nearest earlier one

Bentra checks all of this when the workflow version is cut (workflows/iac_config.py); the
runner checks again before any step runs, because a step it misread would change real
infrastructure.

A run started from the engine's CLI adds that run's options to the plan step (never written in
a workflow.yml): target and replace (resource addresses), refresh: false, generate_config: true,
and variables, the names of the values that come with the job's secrets (variables.py).
"""
from dataclasses import dataclass

from . import engines

STEP_KEY = "infrastructure"
# The kind reported in the step plan. Bentra's step kinds have no "infrastructure" yet, and
# it refuses a plan with a kind it doesn't know, so these are reported as ordinary workflow
# steps whose command says what they do.
KIND = "workflow"
VALIDATE, PLAN, APPLY = "validate", "plan", "apply"
OPERATIONS = (VALIDATE, PLAN, APPLY)
OPTION_LISTS = ("target", "replace", "variables")
OPTION_FLAGS = ("refresh", "generate_config")
STEP_KEYS = {"operation", "destroy", "refresh_only", "plan", *OPTION_LISTS, *OPTION_FLAGS}
OTHER_KINDS = ("run", "module", "github_workflow_dispatch")
MIN_TIMEOUT_MINUTES, MAX_TIMEOUT_MINUTES = 1, 360
DEFAULT_TIMEOUT_MINUTES = 60


@dataclass(frozen=True)
class Spec:
    operation: str
    destroy: bool = False
    refresh_only: bool = False
    plan: str | None = None
    target: tuple[str, ...] = ()
    replace: tuple[str, ...] = ()
    variables: tuple[str, ...] = ()  # names; the values come with the job's secrets
    refresh: bool = True
    generate_config: bool = False


def is_infrastructure_step(step: dict) -> bool:
    return STEP_KEY in step


def uses_infrastructure(steps) -> bool:
    return any(isinstance(step, dict) and is_infrastructure_step(step) for step in steps)


def read(value) -> Spec:
    """The step's spec. Raises ValueError with what is wrong."""
    if isinstance(value, str):
        value = {"operation": value}
    if not isinstance(value, dict):
        raise ValueError("infrastructure must be validate, plan or apply, or a mapping")
    unknown = sorted(set(value) - STEP_KEYS, key=str)
    if unknown:
        raise ValueError(f"unknown infrastructure key '{unknown[0]}'")
    operation = value.get("operation")
    if operation not in OPERATIONS:
        raise ValueError("infrastructure must be validate, plan or apply")
    for key in ("destroy", "refresh_only"):
        if key in value and not isinstance(value[key], bool):
            raise ValueError(f"infrastructure.{key} must be true or false")
        if value.get(key) and operation != PLAN:
            raise ValueError(f"infrastructure.{key} applies only to plan steps")
    if value.get("destroy") and value.get("refresh_only"):
        raise ValueError("a plan is destroy or refresh_only, not both")
    reference = value.get("plan")
    if reference is not None and (operation != APPLY or not isinstance(reference, str)
                                  or not reference):
        raise ValueError("infrastructure.plan is the id of a plan step, on apply steps only")
    return Spec(operation, bool(value.get("destroy")), bool(value.get("refresh_only")),
                reference, **_options(value, operation))


def _options(value: dict, operation: str) -> dict:
    """The run's options, on plan steps only. Raises ValueError with what is wrong."""
    given = [key for key in (*OPTION_LISTS, *OPTION_FLAGS) if key in value]
    if given and operation != PLAN:
        raise ValueError(f"infrastructure.{given[0]} applies only to plan steps")
    for key in given:
        item = value[key]
        if key in OPTION_FLAGS and not isinstance(item, bool):
            raise ValueError(f"infrastructure.{key} must be true or false")
        if key in OPTION_LISTS and not (isinstance(item, list) and all(
                isinstance(entry, str) and entry for entry in item)):
            raise ValueError(f"infrastructure.{key} must be a list of names")
    return {key: tuple(value[key]) if key in OPTION_LISTS else value[key] for key in given}


def describe(step: dict) -> str:
    """What the run page shows as the step's command."""
    try:
        spec = read(step.get(STEP_KEY))
    except ValueError:
        return STEP_KEY
    detail = " (destroy)" if spec.destroy else " (refresh only)" if spec.refresh_only else ""
    return f"{STEP_KEY}: {spec.operation}{detail}"


def plan_key(step: dict, index: int) -> str:
    """What a plan step's saved plan is filed under: its id, else its index in the run."""
    step_id = step.get("id")
    return step_id if isinstance(step_id, str) and step_id else str(index)


def plan_sources(steps, first_index: int) -> dict:
    """index of each apply step -> the key of the plan it applies (None when there is no
    such plan step). Steps that can't be read are skipped: validate_steps reports them."""
    plans, sources = [], {}
    for offset, step in enumerate(step for step in steps if isinstance(step, dict)):
        if not is_infrastructure_step(step):
            continue
        try:
            spec = read(step[STEP_KEY])
        except ValueError:
            continue
        index = first_index + offset
        if spec.operation == PLAN:
            plans.append(plan_key(step, index))
        elif spec.operation == APPLY:
            if spec.plan is not None:
                sources[index] = spec.plan if spec.plan in plans else None
            else:
                sources[index] = plans[-1] if plans else None
    return sources


def step_timeout(step: dict, ceiling: float) -> float:
    """Seconds the whole step may take: its ``timeout_minutes`` (1-360), else an hour, never
    above ``ceiling`` (what is left of the run's own limit)."""
    minutes = step.get("timeout_minutes")
    if not isinstance(minutes, int) or isinstance(minutes, bool):
        minutes = DEFAULT_TIMEOUT_MINUTES
    minutes = max(MIN_TIMEOUT_MINUTES, min(minutes, MAX_TIMEOUT_MINUTES))
    return max(1.0, min(float(minutes * 60), float(ceiling)))


def _timeout_problem(step: dict) -> str:
    minutes = step.get("timeout_minutes")
    if minutes is None:
        return ""
    valid = (isinstance(minutes, int) and not isinstance(minutes, bool)
             and MIN_TIMEOUT_MINUTES <= minutes <= MAX_TIMEOUT_MINUTES)
    return "" if valid else (f"timeout_minutes must be a whole number from "
                             f"{MIN_TIMEOUT_MINUTES} to {MAX_TIMEOUT_MINUTES}")


def _stack_problem(stack) -> str:
    if not isinstance(stack, dict):
        return "infrastructure steps need a Stack, and this job has none"
    return engines.version_problem(stack.get("engine"), stack.get("engine_version"))


def _step_problem(step: dict, plans: list) -> str:
    """What is wrong with one infrastructure step, given the plan steps before it."""
    other = next((key for key in OTHER_KINDS if key in step), None)
    if other:
        return f"a step has either infrastructure or {other}, not both"
    try:
        spec = read(step[STEP_KEY])
    except ValueError as exc:
        return str(exc)
    problem = _timeout_problem(step)
    if problem:
        return problem
    if spec.operation == PLAN:
        plans.append(step.get("id"))
    elif spec.operation == APPLY:
        if not plans:
            return "apply needs an earlier plan step to apply"
        if spec.plan is not None and spec.plan not in plans:
            return f"plan: '{spec.plan}' is not an earlier plan step"
    return ""


def validate_steps(steps, stack) -> str:
    """"" when every infrastructure step is well formed and the job carries a Stack this
    runner can run, else the problem."""
    plans: list = []
    stack_problem = None  # checked once, at the first infrastructure step
    for number, step in enumerate(steps, start=1):
        if not is_infrastructure_step(step):
            continue
        if stack_problem is None:
            stack_problem = _stack_problem(stack)
        problem = stack_problem or _step_problem(step, plans)
        if problem:
            return f"step {number} ({step.get('name') or 'unnamed'}): {problem}"
    return ""
