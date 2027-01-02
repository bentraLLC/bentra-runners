"""iac/variables.py: where each Stack variable goes."""
import json

import pytest

import masking
from iac import variables
from iac.errors import IacError


@pytest.fixture(autouse=True)
def clean_masks():
    masking.clear_active()
    yield
    masking.clear_active()


ENTRIES = [
    {"key": "location", "value": "westeurope", "is_secret": False, "category": "terraform", "hcl": False},
    {"key": "zones", "value": '["1", "2"]', "is_secret": False, "category": "terraform", "hcl": True},
    {"key": "db_password", "value": "hunter2-secret", "is_secret": True, "category": "terraform", "hcl": False},
    {"key": "ARM_CLIENT_SECRET", "value": "client-secret-value", "is_secret": True, "category": "env", "hcl": False},
    {"key": "ARM_TENANT_ID", "value": "tenant", "is_secret": False, "category": "env", "hcl": False},
]


def test_terraform_variables_go_to_the_file_hcl_to_tf_var_env_to_the_environment():
    found = variables.split(ENTRIES)
    assert found.tfvars == {"location": "westeurope", "db_password": "hunter2-secret"}
    assert found.env == {"TF_VAR_zones": '["1", "2"]', "ARM_CLIENT_SECRET": "client-secret-value",
                         "ARM_TENANT_ID": "tenant"}
    assert found.refused == ()


def test_secret_values_are_masked_and_plain_ones_are_not():
    variables.split(ENTRIES)
    line = "password hunter2-secret client-secret-value in westeurope"
    assert masking.mask(line, masking.active()) == "password *** *** in westeurope"


def test_the_tfvars_file_is_owner_only_json(tmp_path):
    (tmp_path / variables.TFVARS_FILE).write_text("{}")
    (tmp_path / variables.TFVARS_FILE).chmod(0o644)
    path = variables.write_tfvars(tmp_path, {"location": "westeurope"})
    assert json.loads(path.read_text()) == {"location": "westeurope"}
    assert path.stat().st_mode & 0o777 == 0o600
    variables.remove_tfvars(tmp_path)
    variables.remove_tfvars(tmp_path)
    assert not path.exists()


def test_no_terraform_variables_means_no_file(tmp_path):
    assert variables.write_tfvars(tmp_path, {}) is None
    assert list(tmp_path.iterdir()) == []


def test_env_names_a_shell_or_loader_acts_on_are_refused():
    found = variables.split([
        {"key": "LD_PRELOAD", "value": "/x.so", "category": "env"},
        {"key": "bad name", "value": "x", "category": "env"},
        {"key": "AWS_REGION", "value": "eu-west-1", "category": "env"},
    ])
    assert found.env == {"AWS_REGION": "eu-west-1"}
    assert found.refused == ("LD_PRELOAD", "bad name")


def test_values_that_are_not_text_are_rendered():
    found = variables.split([
        {"key": "count", "value": 3}, {"key": "enabled", "value": True},
        {"key": "empty", "value": None}, {"key": "tags", "value": ["a"], "hcl": True},
    ])
    assert found.tfvars == {"count": "3", "enabled": "true", "empty": ""}
    assert found.env == {"TF_VAR_tags": '["a"]'}


@pytest.mark.parametrize("entries,message", [
    ("nope", "can't read"),
    ([{"value": "x"}], "has no name"),
    (["x"], "has no name"),
    ([{"key": "a", "value": "x", "category": "other"}], "unknown category"),
])
def test_entries_that_cannot_be_read_fail(entries, message):
    with pytest.raises(IacError, match=message):
        variables.split(entries)


def test_a_run_without_stack_variables():
    assert variables.split(None) == variables.EngineVariables()
    assert variables.split([]) == variables.EngineVariables()
