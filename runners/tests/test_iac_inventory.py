"""iac/inventory.py: resources and outputs from the state, never sensitive values."""
import json

import pytest

import masking
from iac import inventory

STATE = {"format_version": "1.0", "values": {
    "outputs": {
        "endpoint": {"sensitive": False, "type": "string", "value": "https://example.test"},
        "password": {"sensitive": True, "type": "string", "value": "p@ss-sensitive"},
        "zones": {"sensitive": False, "type": ["list", "string"], "value": ["a", "b"]},
    },
    "root_module": {
        "resources": [
            {"address": "example_bucket.logs", "mode": "managed", "type": "example_bucket",
             "name": "logs", "provider_name": "registry.example.org/acme/example",
             "values": {"secret": "attr-secret"}},
            {"address": "example_bucket.many[0]", "mode": "managed", "type": "example_bucket",
             "name": "many", "index": 0, "provider_name": "p", "values": {}},
            {"address": "data.example_zone.z", "mode": "data", "type": "example_zone",
             "name": "z", "provider_name": "p", "values": {}},
        ],
        "child_modules": [{
            "address": "module.net",
            "resources": [{"address": "module.net.example_subnet.a[\"x\"]", "mode": "managed",
                           "type": "example_subnet", "name": "a", "index": "x",
                           "provider_name": "p"}],
            "child_modules": [{"address": "module.net.module.deep", "resources": [
                {"address": "module.net.module.deep.example_rule.r", "mode": "managed",
                 "type": "example_rule", "name": "r", "provider_name": "p"}]}],
        }],
    },
}}


@pytest.fixture(autouse=True)
def clean_masks():
    masking.clear_active()
    yield
    masking.clear_active()


def test_resources_from_every_module_with_no_attribute_values():
    found = inventory.resources(STATE)
    assert [(r["address"], r["module"], r["index"]) for r in found] == [
        ("example_bucket.logs", "", None), ("example_bucket.many[0]", "", 0),
        ("data.example_zone.z", "", None),
        ('module.net.example_subnet.a["x"]', "module.net", "x"),
        ("module.net.module.deep.example_rule.r", "module.net.module.deep", None)]
    assert found[0] == {"address": "example_bucket.logs", "mode": "managed",
                        "type": "example_bucket", "name": "logs",
                        "provider": "registry.example.org/acme/example", "module": "",
                        "index": None}
    assert "attr-secret" not in json.dumps(found)


def test_a_sensitive_output_has_no_value_key():
    found = {entry["name"]: entry for entry in inventory.outputs(STATE)}
    assert found["endpoint"] == {"name": "endpoint", "type": "string", "sensitive": False,
                                 "value": "https://example.test"}
    assert found["password"] == {"name": "password", "type": "string", "sensitive": True}
    assert found["zones"]["type"] == ["list", "string"]
    assert inventory.step_outputs(STATE) == {"endpoint": "https://example.test",
                                             "zones": ["a", "b"]}


def test_the_payload_masks_and_caps(monkeypatch):
    masking.set_active(["example.test"])
    body, cut = inventory.payload(STATE, 4, "lineage")
    assert (body["serial"], body["lineage"], cut) == (4, "lineage", False)
    assert "p@ss-sensitive" not in json.dumps(body)
    assert body["outputs"][0]["value"] == "https://***"
    monkeypatch.setattr(inventory, "MAX_RESOURCES", 2)
    body, cut = inventory.payload(STATE, None, None)
    assert len(body["resources"]) == 2 and cut and body["serial"] is None
    monkeypatch.setattr(inventory, "MAX_RESOURCES", 20000)
    monkeypatch.setattr(inventory, "MAX_OUTPUTS", 1)
    body, cut = inventory.payload(STATE, None, None)
    assert [entry["name"] for entry in body["outputs"]] == ["endpoint"] and cut


def test_a_secret_in_an_address_is_masked_and_nothing_else_of_the_resource():
    masking.set_active(["key-secret-1", 'quo"ted', "managed", "918273"])
    shown = {"values": {"root_module": {"child_modules": [{
        "address": 'module.net["key-secret-1"]', "resources": [
            {"address": 'module.net["key-secret-1"].a.b["quo\\"ted"]', "type": "a", "name": "b",
             "index": 'quo"ted'},
            {"address": "module.net[\"key-secret-1\"].a.c[918273]", "type": "a", "name": "c",
             "index": 918273}]}]}}}
    body, _cut = inventory.payload(shown, 1, "lin")
    assert [(r["address"], r["module"], r["index"], r["mode"]) for r in body["resources"]] == [
        ('module.net["***"].a.b["***"]', 'module.net["***"]', "***", "managed"),
        ('module.net["***"].a.c[***]', 'module.net["***"]', "***", "managed")]


def test_resources_bentra_would_refuse_are_left_out_and_mode_defaults_to_managed():
    shown = {"values": {"root_module": {"resources": [
        {"address": "a.b", "type": "a", "name": "b"}, {"address": "", "type": "a", "name": "b"},
        {"address": "c.d", "type": "c"}]}}}
    assert [(r["address"], r["mode"]) for r in inventory.resources(shown)] == [("a.b", "managed")]


@pytest.mark.parametrize("shown", [None, {}, {"format_version": "1.0"}, {"values": None},
                                   {"values": {"root_module": "x", "outputs": {"a": "b"}}}])
def test_an_empty_or_odd_state_is_an_empty_inventory(shown):
    assert inventory.resources(shown) == [] and inventory.outputs(shown) == []


@pytest.mark.parametrize("pulled,expected", [
    ({"serial": 3, "lineage": "abc"}, (3, "abc")), (None, (None, None)),
    ({"serial": "3", "lineage": ""}, (None, None)), ({"serial": True}, (None, None)),
    ({"serial": 3}, (None, None)), ({"lineage": "abc"}, (None, None)),
])
def test_state_identity(pulled, expected):
    assert inventory.state_identity(pulled) == expected
