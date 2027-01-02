"""The plan's attribute changes for Bentra's review page (iac/plan_diff.py).

plan_json/ holds real ``show -json`` output of the same change made with Terraform 1.10 and
OpenTofu 1.11 (terraform_data resources; local state): an in-place update with a sensitive
attribute and unknown values, a replacement forced by ``triggers_replace``, a create, a delete
of a resource no longer configured, and an update inside a nested module."""
import copy
import gzip
import json
from pathlib import Path

import pytest

from iac import plan_diff

FIXTURES = Path(__file__).parent / "plan_json"
ENGINES = ("terraform-1.10.json", "opentofu-1.11.json")


def load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


def by_address(document: dict) -> dict:
    return {r["address"]: r for r in document["resources"]}


def attrs(resource: dict) -> dict:
    return {a["path"]: a for a in resource["attributes"]}


@pytest.fixture(params=ENGINES)
def doc(request):
    return plan_diff.build(load(request.param))


def test_every_changed_resource_in_the_plans_order(doc):
    assert doc["format"] == 1 and doc["truncated"] is False
    assert [r["address"] for r in doc["resources"]] == [
        "terraform_data.db", "terraform_data.new", "terraform_data.old", "terraform_data.web",
        "module.network.terraform_data.subnet[0]"]
    db = by_address(doc)["terraform_data.db"]
    assert db["actions"] == ["delete", "create"]
    assert db["action_reason"] == "replace_because_cannot_update"


def test_update_lists_changed_added_removed_and_unchanged(doc):
    web = attrs(by_address(doc)["terraform_data.web"])
    assert (web["input.instance_type"]["status"], web["input.instance_type"]["before"],
            web["input.instance_type"]["after"]) == ("changed", "t3.small", "t3.medium")
    assert web["input.monitoring"]["before"] is False and web["input.monitoring"]["after"] is True
    assert web["input.ami"]["status"] == "unchanged"
    assert web["input.tags.team"]["status"] == "added"
    assert web["input.tags.env"]["status"] == "removed"


def test_sensitive_values_never_leave_the_runner(doc):
    web = attrs(by_address(doc)["terraform_data.web"])
    password = web["input.password"]
    assert password["before"] is None and password["after"] is None
    assert password["before_sensitive"] and password["after_sensitive"]
    assert password["status"] == "changed"
    sent = gzip.decompress(plan_diff.encode(doc)).decode()
    assert "masked-value-two" not in sent


def test_unknown_values_are_flagged(doc):
    web = attrs(by_address(doc)["terraform_data.web"])
    size = web["output.instance_type"]
    assert size["unknown"] is True and size["after"] is None and size["status"] == "changed"
    new = attrs(by_address(doc)["terraform_data.new"])
    assert new["id"]["status"] == "added" and new["id"]["unknown"] is True
    assert new["input.greeting"] == {
        "path": "input.greeting", "status": "added", "before": None, "after": "hello",
        "before_sensitive": False, "after_sensitive": False, "unknown": False,
        "forces_replacement": False, "truncated": False}


def test_replacement_paths_are_marked(doc):
    db = attrs(by_address(doc)["terraform_data.db"])
    assert db["triggers_replace[0]"]["forces_replacement"] is True
    assert (db["triggers_replace[0]"]["before"], db["triggers_replace[0]"]["after"]) == ("v1", "v2")
    assert db["input.size"]["forces_replacement"] is False


def test_delete_lists_what_goes(doc):
    old = by_address(doc)["terraform_data.old"]
    assert old["action_reason"] == "delete_because_no_resource_config"
    assert {a["status"] for a in old["attributes"]} == {"removed"}


def test_nested_module_resource(doc):
    subnet = by_address(doc)["module.network.terraform_data.subnet[0]"]
    assert subnet["module_address"] == "module.network"
    assert (subnet["type"], subnet["name"]) == ("terraform_data", "subnet")
    rows = attrs(subnet)
    assert rows["input.cidr"]["after"] == "10.1.0.0/16"
    assert rows["input.ports[1]"]["status"] == "unchanged"


def test_engines_agree():
    """Same document but for random ids and the provider's registry."""
    def shape(doc):
        return [(r["address"], r["actions"], r["action_reason"], [
            (a["path"], a["status"], a["unknown"], a["before_sensitive"],
             a["after_sensitive"], a["forces_replacement"]) for a in r["attributes"]])
            for r in doc["resources"]]

    terraform, tofu = (plan_diff.build(load(name)) for name in ENGINES)
    assert shape(terraform) == shape(tofu)


def test_older_format_without_optional_keys():
    plan = load(ENGINES[0])
    plan["format_version"] = "0.1"
    for entry in plan["resource_changes"]:
        entry.pop("action_reason", None)
        for key in ("replace_paths", "before_sensitive", "after_sensitive", "importing"):
            entry["change"].pop(key, None)
    doc = plan_diff.build(plan)
    db = by_address(doc)["terraform_data.db"]
    assert db["action_reason"] == "" and db["importing"] is False
    assert not any(a["forces_replacement"] for a in db["attributes"])
    assert doc["engine_format"] == "0.1"


def test_empty_plan():
    assert plan_diff.build({"format_version": "1.2", "resource_changes": []})["resources"] == []
    assert plan_diff.build({"format_version": "1.2"})["resources"] == []


def test_noop_and_read_are_left_out():
    plan = {"resource_changes": [
        {"address": "a.b", "change": {"actions": ["no-op"], "before": {"x": 1}, "after": {"x": 1}}},
        {"address": "data.c.d", "change": {"actions": ["read"], "before": None, "after": {}}},
    ]}
    assert plan_diff.build(plan)["resources"] == []


def test_whole_value_marked_sensitive_or_unknown():
    plan = {"resource_changes": [{"address": "x.y", "type": "x", "name": "y", "change": {
        "actions": ["update"], "before": {"a": "old", "b": {"c": "keep"}},
        "after": {"a": "new", "b": {"c": "keep"}},
        "before_sensitive": True, "after_sensitive": {"b": True}, "after_unknown": {}}}]}
    rows = attrs(plan_diff.build(plan)["resources"][0])
    assert rows["a"]["before"] is None and rows["a"]["after"] == "new"
    assert rows["b.c"]["before"] is None and rows["b.c"]["after"] is None
    assert rows["b.c"]["status"] == "unchanged"


def test_long_values_are_cut_and_flagged():
    long = "x" * (plan_diff.MAX_VALUE_CHARS + 10)
    plan = {"resource_changes": [{"address": "x.y", "change": {
        "actions": ["create"], "before": None, "after": {"user_data": long}}}]}
    row = plan_diff.build(plan)["resources"][0]["attributes"][0]
    assert len(row["after"]) == plan_diff.MAX_VALUE_CHARS and row["truncated"] is True


def test_attributes_are_capped_keeping_what_differs(monkeypatch):
    monkeypatch.setattr(plan_diff, "MAX_ATTRIBUTES", 3)
    before = {f"k{i}": "same" for i in range(5)}
    after = {**before, "k4": "new"}
    plan = {"resource_changes": [{"address": "x.y", "change": {
        "actions": ["update"], "before": before, "after": after}}]}
    resource = plan_diff.build(plan)["resources"][0]
    assert resource["truncated"] is True
    assert [a["path"] for a in resource["attributes"]] == ["k0", "k1", "k4"]


def test_document_is_capped(monkeypatch):
    monkeypatch.setattr(plan_diff, "MAX_DOCUMENT_BYTES", 600)
    plan = load(ENGINES[0])
    doc = plan_diff.build(plan)
    assert doc["truncated"] is True and len(doc["resources"]) < 5


def test_refresh_only_adds_drift():
    plan = copy.deepcopy(load(ENGINES[0]))
    plan["resource_drift"] = [plan["resource_changes"][3]]
    plan["resource_changes"] = []
    doc = plan_diff.build(plan, refresh_only=True)
    assert [r["address"] for r in doc["resources"]] == ["terraform_data.web"]


def update(before: dict, after: dict, **change) -> dict:
    return {"resource_changes": [{"address": "x.y", "change": {
        "actions": ["update"], "before": before, "after": after, **change}}]}


def test_an_unknown_object_is_listed_by_its_children_only(doc):
    web = attrs(by_address(doc)["terraform_data.web"])
    assert "output" not in web and "output.ami" in web
    new = attrs(by_address(doc)["terraform_data.new"])
    assert new["output"]["unknown"] is True  # nothing below it to list


def test_an_unknown_scalar_beside_a_key_with_its_name_and_a_dot_is_kept():
    plan = update({"labels": {"app.io/name": "web"}}, {"labels": {"app.io/name": "web"}},
                  after_unknown={"labels": {"app": True}})
    assert attrs(plan_diff.build(plan)["resources"][0])["labels.app"]["unknown"] is True


def test_values_holding_a_secret_never_leave_the_runner():
    plan = update(
        {"region": "secret-region", "url": "https://old.test", "size": "small", "port": 54321},
        {"region": "secret-region", "url": "https://secret-region.test", "size": "large",
         "port": 54322, "tags": {"secret-region": "x"}})
    doc = plan_diff.build(plan, secrets=("secret-region", "54321"))
    rows = attrs(doc["resources"][0])
    assert rows["region"]["before_sensitive"] and rows["region"]["after_sensitive"]
    assert rows["region"]["status"] == "unchanged"
    # The other side goes too: after a rotation it is the previous secret.
    for path in ("url", "port"):
        assert (rows[path]["before"], rows[path]["after"]) == (None, None)
        assert rows[path]["before_sensitive"] and rows[path]["after_sensitive"]
        assert rows[path]["status"] == "changed"
    assert (rows["size"]["before"], rows["size"]["after"]) == ("small", "large")
    assert rows["tags.***"]["after"] == "x"
    sent = gzip.decompress(plan_diff.encode(doc)).decode()
    assert "secret-region" not in sent and "54321" not in sent


@pytest.mark.parametrize("secret, value", [
    ("Pa55&w<rd", '{"password":"Pa55\\u0026w\\u003crd"}'),
    ('pa"ss\\word', '{"p":"pa\\"ss\\\\word"}'),
    ("hunter2-secret", "aHVudGVyMi1zZWNyZXQ="),
    ("p@ss/w:rd9", "postgres://u:p%40ss%2Fw%3Ard9@h/db"),
])
def test_encoded_copies_of_a_secret_are_masked(secret, value):
    row = plan_diff.build(update({"a": None}, {"a": value}), secrets=(secret,))[
        "resources"][0]["attributes"][0]
    assert row["after"] is None and row["after_sensitive"] and not row["before_sensitive"]


def test_a_secret_past_the_cut_is_still_masked():
    secret = "s" * (plan_diff.MAX_VALUE_CHARS + 50)
    row = plan_diff.build(update({"a": "x"}, {"a": secret}), secrets=(secret,))[
        "resources"][0]["attributes"][0]
    assert row["after"] is None and row["after_sensitive"] is True and row["truncated"] is False
