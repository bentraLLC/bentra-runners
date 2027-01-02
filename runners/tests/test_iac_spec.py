"""iac/spec.py: reading and checking the step's ``infrastructure`` value."""
import pytest

from iac import spec
from iac_fakes import http_stack

STACK = http_stack()


def _steps(*values, **extra):
    return [{"id": f"s{n}", "name": f"Step {n}", "infrastructure": value, **extra}
            for n, value in enumerate(values, start=1)]


def test_the_short_and_the_mapping_form():
    assert spec.read("plan") == spec.Spec("plan")
    assert spec.read({"operation": "plan", "destroy": True}) == spec.Spec("plan", destroy=True)
    assert spec.read({"operation": "plan", "refresh_only": True}).refresh_only is True
    assert spec.read({"operation": "apply", "plan": "p"}) == spec.Spec("apply", plan="p")


@pytest.mark.parametrize("value,message", [
    (None, "validate, plan or apply"), (["plan"], "validate, plan or apply"),
    ("destroy", "validate, plan or apply"), ({"destroy": True}, "validate, plan or apply"),
    ({"operation": "plan", "targets": "x"}, "unknown infrastructure key 'targets'"),
    ({"operation": "plan", "destroy": "yes"}, "destroy must be true or false"),
    ({"operation": "apply", "destroy": True}, "applies only to plan"),
    ({"operation": "plan", "destroy": True, "refresh_only": True}, "not both"),
    ({"operation": "plan", "plan": "p"}, "on apply steps only"),
    ({"operation": "apply", "plan": 3}, "on apply steps only"),
])
def test_values_that_are_refused(value, message):
    with pytest.raises(ValueError, match=message):
        spec.read(value)


def test_describe_is_what_the_run_page_shows():
    assert spec.describe({"infrastructure": "validate"}) == "infrastructure: validate"
    assert spec.describe({"infrastructure": {"operation": "plan", "destroy": True}}) == (
        "infrastructure: plan (destroy)")
    assert spec.describe({"infrastructure": {"operation": "plan", "refresh_only": True}}) == (
        "infrastructure: plan (refresh only)")
    assert spec.describe({"infrastructure": 5}) == "infrastructure"


def test_detection():
    assert spec.is_infrastructure_step({"infrastructure": "plan"})
    assert not spec.is_infrastructure_step({"run": "echo"})
    assert spec.uses_infrastructure([{"run": "x"}, "junk", {"infrastructure": "plan"}])
    assert not spec.uses_infrastructure([{"run": "x"}])


def test_an_apply_uses_the_nearest_earlier_plan_or_the_named_one():
    steps = [
        {"run": "echo"},
        {"id": "first", "infrastructure": "plan"},
        {"infrastructure": "plan"},                                   # no id: filed by index
        {"infrastructure": "apply"},
        {"infrastructure": {"operation": "apply", "plan": "first"}},
        {"infrastructure": {"operation": "apply", "plan": "missing"}},
        "not a step",
        {"infrastructure": {"bad": 1}},
    ]
    assert spec.plan_sources(steps, first_index=1) == {4: "3", 5: "first", 6: None}
    assert spec.plan_sources([{"infrastructure": "apply"}], 1) == {1: None}
    assert spec.plan_key({"id": "plan"}, 4) == "plan" and spec.plan_key({}, 4) == "4"


@pytest.mark.parametrize("step,ceiling,expected", [
    ({}, 100000, 3600.0), ({"timeout_minutes": 5}, 100000, 300.0),
    ({"timeout_minutes": 360}, 100000, 21600.0), ({"timeout_minutes": 999}, 100000, 21600.0),
    ({"timeout_minutes": 30}, 60, 60.0), ({"timeout_minutes": True}, 100000, 3600.0),
    ({"timeout_minutes": 5}, 0, 1.0),
])
def test_step_timeout(step, ceiling, expected):
    assert spec.step_timeout(step, ceiling) == expected


def test_valid_steps_pass():
    assert spec.validate_steps(_steps("validate", "plan", "apply"), STACK) == ""
    assert spec.validate_steps([{"run": "echo"}], None) == ""
    assert spec.validate_steps(
        _steps("plan", {"operation": "apply", "plan": "s1"}, timeout_minutes=360), STACK) == ""


@pytest.mark.parametrize("steps,stack,message", [
    (_steps("plan"), None, "step 1 (Step 1): infrastructure steps need a Stack"),
    (_steps("plan"), {**STACK, "engine": "terraform", "engine_version": "1.9.0"}, "up to 1.5.7"),
    (_steps("plan"), {**STACK, "engine_version": "latest"}, "exact release"),
    (_steps("plan", run="echo"), STACK, "either infrastructure or run"),
    (_steps("plan", module={}), STACK, "either infrastructure or module"),
    (_steps("nope"), STACK, "validate, plan or apply"),
    (_steps("apply"), STACK, "needs an earlier plan step"),
    (_steps("plan", {"operation": "apply", "plan": "other"}), STACK, "'other' is not an earlier plan"),
    (_steps("plan", timeout_minutes=0), STACK, "from 1 to 360"),
    (_steps("plan", timeout_minutes=361), STACK, "from 1 to 360"),
    (_steps("plan", timeout_minutes="5"), STACK, "from 1 to 360"),
])
def test_problems_are_reported_with_the_step(steps, stack, message):
    assert message in spec.validate_steps(steps, stack)
