"""Step ``if:`` conditions: GitHub Actions syntax, strict rules."""
import sys
from pathlib import Path

import pytest

RUNNERS_DIR = Path(__file__).resolve().parents[1]
if str(RUNNERS_DIR) not in sys.path:
    sys.path.insert(0, str(RUNNERS_DIR))

import conditions  # noqa: E402
from conditions import ConditionError  # noqa: E402

CONTEXT = {
    "inputs": {
        "environment": "production", "count": 5, "ratio": 1.5, "enabled": True,
        "regions": ["us-east-1", "eu-west-1"], "tags": {"team": "core"}, "empty": "",
        "password": "hunter2!",
    },
    "vars": {"REGION": "us-east-1", "LIMIT": 10, "API_KEY": "s3cr3t-value"},
    "steps": {
        "lookup": {
            "outputs": {"exists": True, "status": 404, "name": "bucket-a",
                        "nested": {"items": ["a", "b"]}},
            "outcome": "success", "conclusion": "success",
        },
        "flaky": {"outputs": {}, "outcome": "failure", "conclusion": "success"},
    },
    "secret_inputs": {"password"},
    "secret_vars": {"API_KEY"},
}


def result(expression, context=CONTEXT):
    return conditions.evaluate(expression, context)["result"]


@pytest.mark.parametrize("expression, expected", [
    ("inputs.environment == 'production'", True),
    ("inputs.environment == 'Production'", False),  # case-sensitive
    ("inputs.environment != 'staging'", True),
    ("inputs.count > 3", True),
    ("inputs.count >= 5 && inputs.count <= 5", True),
    ("inputs.count < 5", False),
    ("inputs.ratio > 1", True),
    ("inputs.count == 5.0", True),
    ("inputs.count == '5'", False),  # no conversion
    ("inputs.enabled == true", True),
    ("inputs.enabled", True),
    ("!inputs.enabled", False),
    ("inputs.enabled == 1", False),
    ("inputs.missing == null", True),
    ("inputs.missing != null", False),
    ("inputs.empty == ''", True),
    ("inputs.empty == null", False),
    ("vars.REGION == 'us-east-1'", True),
    ("vars.region == 'us-east-1'", True),  # variables are looked up by env name
    ("vars.LIMIT > inputs.count", True),
    ("steps.lookup.outputs.exists == true", True),
    ("steps.lookup.outputs.exists != true", False),
    ("steps.lookup.outputs.status == 404", True),
    ("steps.lookup.outputs.nested.items[1] == 'b'", True),
    ("steps.lookup.outputs.nested.items[9] == null", True),
    ("steps.lookup.outputs.nope == null", True),
    ("steps.lookup.outcome == 'success'", True),
    ("steps.flaky.outcome == 'failure' && steps.flaky.conclusion == 'success'", True),
    ("inputs.tags.team == 'core'", True),
    ("inputs.tags['team'] == 'core'", True),
    ("contains(inputs.regions, 'us-east-1')", True),
    ("contains(inputs.regions, 'ap-south-1')", False),
    ("contains(inputs.environment, 'prod')", True),
    ("contains(inputs.missing, 'x')", False),
    ("startsWith(inputs.environment, 'prod')", True),
    ("endsWith(steps.lookup.outputs.name, '-b')", False),
    ("inputs.environment == 'production' || inputs.count > 100", True),
    ("inputs.environment == 'staging' || inputs.count > 100", False),
    ("inputs.environment == 'staging' && inputs.count > 3 || inputs.enabled", True),
    ("inputs.environment == 'staging' && (inputs.count > 3 || inputs.enabled)", False),
    ("!(inputs.count > 3)", False),
    ("${{ inputs.count > 3 }}", True),
    ("inputs.environment == 'it''s'", False),
    ("true", True),
    ("inputs.count > -1", True),
])
def test_results(expression, expected):
    assert result(expression) is expected


def test_short_circuit_skips_the_right_side():
    # The right side would be a type error; it is never evaluated.
    assert result("inputs.count > 100 && inputs.environment > 3") is False
    assert result("inputs.enabled || inputs.environment > 3") is True


@pytest.mark.parametrize("expression, message", [
    ("inputs.environment", "true or false"),
    ("inputs.count", "true or false"),
    ("inputs.missing", "true or false"),
    ("inputs.environment > 3", "numbers"),
    ("inputs.missing < 3", "numbers"),
    ("inputs.environment && inputs.enabled", "true or false"),
    ("!inputs.environment", "true or false"),
    ("contains(inputs.count, 'x')", "contains"),
    ("startsWith(inputs.count, 'x')", "startsWith"),
    ("vars.API_KEY == 'x'", "secret"),
    ("vars.api_key == 'x'", "secret"),
    ("inputs.password != null", "secret"),
])
def test_evaluation_errors(expression, message):
    with pytest.raises(ConditionError) as error:
        conditions.evaluate(expression, CONTEXT)
    assert message in str(error.value)


@pytest.mark.parametrize("expression", [
    "", "   ", "inputs.environment ==", "== 'x'", "inputs.environment = 'x'",
    "inputs.environment == 'x", "(inputs.count > 3", "inputs.count > 3)",
    "env.HOME == 'x'", "github.ref == 'x'", "inputs", "vars", "steps.lookup",
    "steps.lookup.result == 'x'", "steps.lookup.outputs == null", "vars.A.B == 1",
    "unknown(inputs.count)", "contains(inputs.regions)", "inputs.count > 3 inputs.enabled",
    "inputs.count + 1 > 3", "${{ inputs.count > 3", "inputs..count > 3",
    "success(1)", "failure('apply')", "always(true)", "cancelled()",
    "x" * 1001,
])
def test_syntax_errors(expression):
    with pytest.raises(ConditionError):
        conditions.parse(expression)


def test_nesting_is_limited():
    with pytest.raises(ConditionError):
        conditions.parse("(" * 30 + "true" + ")" * 30)


def test_decision_records_the_values_read():
    decision = conditions.evaluate(
        "steps.lookup.outputs.exists == true && inputs.count > 3", CONTEXT)
    assert decision == {
        "expression": "steps.lookup.outputs.exists == true && inputs.count > 3",
        "result": True,
        "values": {"steps.lookup.outputs.exists": True, "inputs.count": 5},
    }


def test_decision_keeps_the_expression_without_the_wrapper():
    assert conditions.evaluate("${{ inputs.enabled }}", CONTEXT)["expression"] == "inputs.enabled"


def test_long_and_structured_values_are_shortened():
    context = {"inputs": {"text": "a" * 500, "data": {"k": "v" * 500}}}
    values = conditions.evaluate(
        "inputs.text != null && inputs.data != null", context)["values"]
    assert len(values["inputs.text"]) <= 201
    assert isinstance(values["inputs.data"], str) and len(values["inputs.data"]) <= 201


def test_step_references_lists_the_step_ids_an_expression_reads():
    node = conditions.parse("steps.a.outputs.x == 1 || steps.b.outcome == 'success'")
    assert conditions.step_references(node) == {"a", "b"}


def test_a_step_that_did_not_run_reads_as_null():
    assert result("steps.other.outputs.x == null", {"steps": {}}) is True


FAILED = {**CONTEXT, "failed": True, "failed_step": "Apply"}


@pytest.mark.parametrize("expression, clean, after_failure", [
    ("success()", True, False),
    ("failure()", False, True),
    ("always()", True, True),
    ("!failure()", True, False),
    ("failure() && inputs.environment == 'production'", False, True),
    ("always() && inputs.count > 100", False, False),
    ("success() || inputs.count > 3", True, True),
])
def test_status_functions(expression, clean, after_failure):
    assert result(expression) is clean
    assert result(expression, FAILED) is after_failure


def test_failure_records_which_step_failed():
    decision = conditions.evaluate("failure()", FAILED)
    assert decision["values"] == {"failure()": True, "failed step": "Apply"}
    assert conditions.evaluate("failure()", CONTEXT)["values"] == {"failure()": False}
    assert conditions.evaluate("always()", FAILED)["values"] == {"always()": True}


@pytest.mark.parametrize("expression, expected", [
    ("failure()", True),
    ("always()", True),
    ("always() && inputs.count > 3", True),
    ("!failure()", True),
    ("steps.apply.outcome == 'failure'", True),
    ("'failure' == steps.apply.conclusion", True),
    ("inputs.environment == 'production' && (steps.apply.outcome == 'failure')", True),
    ("contains(inputs.regions, 'x') || steps.apply.outcome == 'failure'", True),
    ("success()", False),
    ("steps.apply.outcome == 'success'", False),
    ("steps.apply.outcome != 'failure'", False),
    ("steps.apply.outputs.state == 'failure'", False),
    ("inputs.result == 'failure'", False),
    ("inputs.environment == 'production'", False),
    ("true", False),
])
def test_runs_after_failure(expression, expected):
    assert conditions.runs_after_failure(conditions.parse(expression)) is expected



def test_shared_vectors_match_bentos_copy():
    """conditions_vectors.json is also run by Bentra's checker (a copy of conditions.py)."""
    import json
    vectors = json.loads((Path(__file__).parent / "conditions_vectors.json").read_text())
    for expression, expected in vectors["results"]:
        assert conditions.evaluate(expression, vectors["context"])["result"] is expected
    for expression in vectors["syntax_errors"]:
        with pytest.raises(ConditionError):
            conditions.parse(expression)
    for expression, expected in vectors["runs_after_failure"]:
        assert conditions.runs_after_failure(conditions.parse(expression)) is expected
