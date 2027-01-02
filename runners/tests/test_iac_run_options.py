"""The options of one run started from the engine's CLI: addresses, refresh, variables and
generated configuration."""
import json
import stat

import pytest

import masking
from iac import generated_config, spec, variables
from iac.errors import IacError
from iac.variables import RUN_TFVARS_FILE
from secrets_client import SecretsClient
from test_iac_step import Harness, clean_masks  # noqa: F401

RUN_VARIABLES = [{"key": "location", "value": '"cli-secret-1"', "masks": ['"cli-secret-1"', "cli-secret-1"]},
                 {"key": "tags", "value": '{\n  a = "b"\n}', "masks": []}]


def plan_step(**options):
    return [{"id": "plan", "name": "Plan", "infrastructure": {"operation": "plan", **options}},
            {"id": "apply", "name": "Apply", "infrastructure": "apply"}]


def plan_command(h):
    return next(args for args in h.engine.commands() if args[0] == "plan")


def test_addresses_and_refresh_are_passed_to_the_plan_only(tmp_path):
    h = Harness(tmp_path, steps=plan_step(target=["module.net", 'a.b["k v"]'], replace=["a.c"],
                                          refresh=False))
    assert h.run(0)["status"] == "success"
    assert plan_command(h)[-4:] == ["-refresh=false", "-target=module.net",
                                    '-target=a.b["k v"]', "-replace=a.c"]
    assert h.run(1)["status"] == "success"
    assert not any("target" in arg for args in h.engine.commands() if args[0] == "apply"
                   for arg in args)


@pytest.mark.parametrize("options", [
    {"target": "a.b"}, {"target": [1]}, {"replace": [""]}, {"refresh": "no"},
    {"generate_config": 1}, {"variables": {"a": 1}}, {"unknown": True}])
def test_options_it_cannot_read_are_refused(options):
    with pytest.raises(ValueError):
        spec.read({"operation": "plan", **options})
    with pytest.raises(ValueError):
        spec.read({"operation": "apply", "target": ["a.b"]})


def test_run_variables_are_in_the_file_that_loads_last_for_plan_and_apply(tmp_path):
    h = Harness(tmp_path, steps=plan_step(variables=["location", "tags"]),
                run_variables=RUN_VARIABLES)
    assert h.run(0)["status"] == "success" and h.run(1)["status"] == "success"
    calls = {call["args"][0]: call for call in h.engine.calls()}
    for command in ("init", "plan", "apply"):
        assert calls[command]["files"][RUN_TFVARS_FILE] == (
            'location = "cli-secret-1"\ntags = {\n  a = "b"\n}\n')
        assert "cli-secret-1" not in " ".join(calls[command]["args"])
    assert "cli-secret-1" not in h.text()
    assert RUN_TFVARS_FILE not in h.leftovers()
    assert RUN_TFVARS_FILE > "zzz.auto.tfvars" > variables.TFVARS_FILE


def test_the_file_is_the_owners_alone(tmp_path):
    path = variables.write_run_tfvars(tmp_path, RUN_VARIABLES)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert variables.write_run_tfvars(tmp_path, []) is None


def test_a_variable_that_did_not_arrive_fails_the_plan(tmp_path):
    h = Harness(tmp_path, steps=plan_step(variables=["location", "size"]),
                run_variables=RUN_VARIABLES)
    assert h.run(0)["status"] == "failed"
    assert "did not send the value of this run's variables: size." in h.text("stderr")
    assert h.engine.commands() == []


class Session:
    def __init__(self, **body):
        self.body = {"ok": True, "variables": [], **body}

    def get(self, url, timeout):
        body = self.body

        class Response:
            status_code = 200
            headers = {}

            @staticmethod
            def raise_for_status():
                return None

            @staticmethod
            def json():
                return body
        return Response()


def test_the_secrets_call_brings_them_and_what_to_mask():
    client = SecretsClient("https://bentra.example.com", Session(run_variables=RUN_VARIABLES))
    client.fetch_run_secrets("job-1")
    assert client.run_variables == RUN_VARIABLES
    masking.add_active(client.secret_values)
    assert masking.mask("location is cli-secret-1", masking.active()) == "location is ***"


def test_run_variables_it_cannot_read_are_an_error_without_their_value():
    client = SecretsClient("https://bentra.example.com",
                           Session(run_variables=[{"value": "cli-secret-1"}]))
    with pytest.raises(RuntimeError) as failure:
        client.fetch_run_secrets("job-1")
    assert "cli-secret-1" not in str(failure.value)


GENERATED = {"resource_changes": [
    {"address": "example_bucket.a", "type": "example_bucket", "name": "a", "change": {
        "actions": ["no-op"], "importing": {"id": "bucket-1"},
        "generated_config": 'resource "example_bucket" "a" {\n  key = "generated-secret"\n}'}},
    {"address": "example_bucket.b", "type": "example_bucket", "name": "b",
     "change": {"actions": ["create"]}}]}


def test_generated_configuration_is_sent_and_not_logged(tmp_path):
    h = Harness(tmp_path, steps=plan_step(generate_config=True))
    h.engine.set("show_plan.json", GENERATED)
    assert h.run(0)["status"] == "success"
    flag = plan_command(h)[-1]
    assert flag.startswith("-generate-config-out=" + str(h.scratch))
    assert h.api.generated == {"plan-1": {"format": 1, "resources": [
        {"address": "example_bucket.a", "import_id": "bucket-1",
         "config": 'resource "example_bucket" "a" {\n  key = "generated-secret"\n}'}]}}
    assert "generated-secret" not in h.text()


def test_nothing_is_sent_unless_the_run_asked(tmp_path):
    h = Harness(tmp_path, steps=plan_step())
    h.engine.set("show_plan.json", GENERATED)
    h.run(0)
    assert h.api.generated == {}


def test_a_document_that_is_too_large_is_refused(monkeypatch):
    monkeypatch.setattr(generated_config, "MAX_DOCUMENT_BYTES", 10)
    with pytest.raises(IacError):
        generated_config.encode(json.loads(json.dumps(GENERATED)))
