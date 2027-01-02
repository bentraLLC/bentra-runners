"""Real OpenTofu, end to end, through WorkflowRunner.process_job against a local Bentra
(fake_bentra.py): validate, plan, approval pause, apply on the resumed attempt, a plan with
no changes, then a destroy plan and its apply. The configuration uses only the built-in
``terraform_data`` resource, so no provider is downloaded.

Skipped when ``tofu`` is not on PATH. The engine is the installed binary (the resolver is
replaced on the runner), not a download. IAC_TEST_ENGINE=/path/to/binary runs the same test
against another OpenTofu or Terraform release."""
import json
import os
import shutil
import threading
import time

import pytest

import worker
from fake_bentra import FakeBentra
from iac import backend as iac_backend, unsaved_state
from iac_fakes import LocalEngines

TOFU = os.environ.get("IAC_TEST_ENGINE") or shutil.which("tofu")
pytestmark = pytest.mark.skipif(TOFU is None, reason="no tofu binary on PATH")

SECRET = "integration-secret-value-42"
MAIN_TF = '''
terraform {
  backend "http" {}
}

variable "label" {
  type = string
}

variable "tags" {
  type    = list(string)
  default = []
}

variable "token" {
  type      = string
  sensitive = true
}

resource "terraform_data" "example" {
  input = { label = var.label, tags = var.tags }
}

resource "terraform_data" "copies" {
  count = 2
  input = "${var.label}-${count.index}"
}

resource "terraform_data" "secret" {
  input = var.token
}

output "label" {
  value = terraform_data.example.output.label
}

output "tag_count" {
  value = length(var.tags)
}

output "token" {
  value     = var.token
  sensitive = true
}
'''
OPERATIONS = {
    "validate": [{"id": "validate", "name": "Validate", "infrastructure": "validate"}],
    "plan": [{"id": "plan", "name": "Plan", "infrastructure": "plan"}],
    "apply": [
        {"id": "plan", "name": "Plan", "infrastructure": "plan"},
        {"id": "apply", "name": "Apply", "if": "steps.plan.outputs.has_changes == 'true'",
         "approval": {"message": "Apply this plan: ${{ steps.plan.outputs.add }} to add, "
                                 "${{ steps.plan.outputs.destroy }} to destroy."},
         "infrastructure": "apply"}],
    "destroy": [
        {"id": "plan", "name": "Plan destroy",
         "infrastructure": {"operation": "plan", "destroy": True}},
        {"id": "apply", "name": "Destroy", "if": "steps.plan.outputs.has_changes == 'true'",
         "approval": {"message": "Destroy ${{ steps.plan.outputs.destroy }} resources."},
         "infrastructure": "apply"}],
}


class Stack:
    """Drives one Stack's runs the way Bentra would: a job per attempt."""

    def __init__(self, bentra, runner):
        self.bentra, self.runner, self.count = bentra, runner, 0

    def attempt(self, operation, resume=None, plans=None):
        self.count += 1
        job_id = f"job-{self.count}"
        attempt = self.bentra.add_attempt(job_id)
        base = f"/api/v1/runner/runs/{job_id}/stack/state/"
        stack = {
            "id": "stack-1", "name": "dev", "engine": "opentofu", "engine_version": "1.11.2",
            "directory": "infra", "operation": operation, "plan_encryption": "bentra",
            "backend": {"type": "http", "address": base, "lock_address": base + "lock/",
                        "unlock_address": base + "lock/", "lock_method": "POST",
                        "unlock_method": "DELETE", "username": job_id,
                        "password": attempt["password"]}}
        if plans is not None:
            stack["plans"] = plans
        job = {
            "job_id": job_id, "run_id": f"run-{operation}", "execution_id": job_id,
            "workflow_id": "wf-1", "workflow_slug": "infra", "attempt_token": attempt["token"],
            "form_data": {}, "runtime_variables": {}, "stack": stack,
            "steps": OPERATIONS[operation],
            "source": {"workflow_file_path": "workflow.yml", "files": [
                {"path": "workflow.yml", "content": "name: Infra\nsteps: []\n"},
                {"path": "infra/main.tf", "content": MAIN_TF}]},
        }
        if resume is not None:
            job["resume"] = resume
        self.runner.process_job(job)
        return self.bentra.completions[job_id]

    def resume_after_approval(self, operation, paused, approve=True):
        """What Bentra sends once the paused run is approved: the finished steps and the
        run's newest plan for each plan step."""
        plan_step = next(step for step in paused["steps"] if step["name"].startswith("Plan"))
        plan_id, plan = list(self.bentra.plans.items())[-1]
        if approve:
            plan["status"] = "approved"
        return self.attempt(
            operation,
            resume={"step_index": paused["paused"]["step_index"], "approved_by": "someone",
                    "steps": [{"index": plan_step["index"], "status": "success",
                               "outputs": plan_step["outputs"], "continue_on_error": False}]},
            plans={"plan": {"id": plan_id, "sha256": plan["sha256"], "size": len(plan["body"])}})


@pytest.fixture
def stack(monkeypatch, tmp_path):
    bentra = FakeBentra()
    bentra.stack_variables = [
        {"key": "label", "value": "dev", "is_secret": False, "category": "terraform", "hcl": False},
        {"key": "tags", "value": '["a", "b"]', "is_secret": False, "category": "terraform", "hcl": True},
        {"key": "token", "value": SECRET, "is_secret": True, "category": "terraform", "hcl": False},
    ]
    monkeypatch.setattr(worker, "BENTRA_API_URL", bentra.url)
    monkeypatch.setattr(worker, "BENTRA_RUNNER_TOKEN", "")
    monkeypatch.setattr(worker, "LOG_STREAMING_ENABLED", True)
    monkeypatch.setattr(worker, "WORKSPACE_ROOT", str(tmp_path))
    runner = worker.WorkflowRunner()
    runner._engine_cache = LocalEngines(TOFU)
    yield Stack(bentra, runner)
    bentra.close()
    assert list(tmp_path.iterdir()) == []  # workspace and engine scratch are gone


def _step(completion, name):
    return next(step for step in completion["steps"] if step["name"] == name)


def test_validate_plan_approve_apply_then_destroy(stack):
    bentra = stack.bentra

    # validate: no backend, no state touched
    done = stack.attempt("validate")
    assert done["status"] == "success", done
    assert "Success! The configuration is valid." in _step(done, "Validate")["stdout"]
    assert bentra.state is None and bentra.plans == {}

    # plan + apply, attempt 1: the plan is uploaded and the run pauses for approval
    paused = stack.attempt("apply")
    assert paused["status"] == "paused", paused
    assert paused["paused"] == {"step_index": 2, "step_name": "Apply",
                                "message": "Apply this plan: 4 to add, 0 to destroy."}
    (plan_id, plan), = bentra.plans.items()
    assert _step(paused, "Plan")["outputs"] == {
        "has_changes": "true", "add": 4, "change": 0, "destroy": 0, "replace": 0,
        "plan_id": plan_id}
    assert plan["step"] == "plan" and plan["summary"] == {
        "add": 4, "change": 0, "destroy": 0, "replace": 0, "has_changes": True,
        "destroy_plan": False, "refresh_only": False, "base_serial": None, "base_lineage": None,
        "prior_state_empty": True}
    assert sorted(change["address"] for change in plan["changes"]) == [
        "terraform_data.copies[0]", "terraform_data.copies[1]", "terraform_data.example",
        "terraform_data.secret"]
    assert all(set(change) == {"address", "type", "name", "actions"} and
               change["actions"] == ["create"] for change in plan["changes"])
    assert [r["address"] for r in plan["diff"]["resources"]] == [
        change["address"] for change in plan["changes"]]
    assert bentra.state is None and bentra.lock is None and plan["downloads"] == 0

    # resumed before anyone approved: Bentra refuses the download and the step says why
    refused = stack.resume_after_approval("apply", paused, approve=False)
    assert refused["status"] == "failed"
    assert "has not been approved" in _step(refused, "Apply")["stderr"]
    assert bentra.state is None and bentra.inventories == []

    # approved: the next attempt applies exactly that plan and reports the inventory
    applied = stack.resume_after_approval("apply", paused)
    assert applied["status"] == "success", applied
    assert [step["name"] for step in applied["steps"]] == ["Apply"]
    assert _step(applied, "Apply")["outputs"] == {"label": "dev", "tag_count": 2}
    assert "Apply complete! Resources: 4 added, 0 changed, 0 destroyed." in _step(
        applied, "Apply")["stdout"]
    assert bentra.state["serial"] >= 1 and bentra.lock is None and plan["downloads"] == 1
    inventory = bentra.inventories[-1]
    assert (inventory["serial"], inventory["lineage"]) == bentra.identity()
    assert sorted((r["address"], r["mode"], r["type"], r["name"], r["module"], r["index"])
                  for r in inventory["resources"]) == [
        ("terraform_data.copies[0]", "managed", "terraform_data", "copies", "", 0),
        ("terraform_data.copies[1]", "managed", "terraform_data", "copies", "", 1),
        ("terraform_data.example", "managed", "terraform_data", "example", "", None),
        ("terraform_data.secret", "managed", "terraform_data", "secret", "", None)]
    assert all("builtin/terraform" in r["provider"] for r in inventory["resources"])
    assert {o["name"]: o for o in inventory["outputs"]} == {
        "label": {"name": "label", "type": "string", "sensitive": False, "value": "dev"},
        "tag_count": {"name": "tag_count", "type": "number", "sensitive": False, "value": 2},
        "token": {"name": "token", "type": "string", "sensitive": True}}

    # the same configuration again: no changes, so the apply step is skipped, nobody is asked
    writes = bentra.state_writes
    unchanged = stack.attempt("apply")
    assert unchanged["status"] == "success", unchanged
    assert _step(unchanged, "Plan")["outputs"]["has_changes"] == "false"
    assert _step(unchanged, "Apply")["status"] == "skipped"
    assert list(bentra.plans.values())[-1]["summary"]["base_serial"] == bentra.state["serial"]
    assert bentra.state_writes == writes

    # destroy: plan -destroy, pause, approve, apply
    paused = stack.attempt("destroy")
    assert paused["status"] == "paused", paused
    assert paused["paused"]["message"] == "Destroy 4 resources."
    destroy_plan = list(bentra.plans.values())[-1]
    assert destroy_plan["summary"]["destroy_plan"] is True
    assert destroy_plan["summary"]["destroy"] == 4
    assert destroy_plan["summary"]["prior_state_empty"] is False
    assert (destroy_plan["summary"]["base_serial"], destroy_plan["summary"]["base_lineage"]) == (
        bentra.identity())
    destroyed = stack.resume_after_approval("destroy", paused)
    assert destroyed["status"] == "success", destroyed
    assert "Resources: 0 added, 0 changed, 4 destroyed." in _step(destroyed, "Destroy")["stdout"]
    assert bentra.inventories[-1]["resources"] == [] and bentra.inventories[-1]["outputs"] == []
    assert bentra.state["resources"] == [] and bentra.lock is None

    # the secret reached the engine (it is in the state) and nothing the runner sent
    assert SECRET in json.dumps([v for v in bentra.stack_variables])
    sent = bentra.log_text() + json.dumps(bentra.completions) + json.dumps(bentra.inventories)
    sent += json.dumps([plan["changes"] for plan in bentra.plans.values()])
    assert SECRET not in sent
    assert not any(token["token"] in sent or token["password"] in sent
                   for token in bentra.attempts.values())
    # every refusal was the one the test asked for
    assert [(method, status) for method, _, status in bentra.refused] == [("GET", 403)]


def test_a_plan_made_before_the_state_changed_is_refused_as_stale(stack):
    bentra = stack.bentra
    first = stack.attempt("apply")
    stale_id, stale = list(bentra.plans.items())[-1]
    second = stack.attempt("apply")
    assert stack.resume_after_approval("apply", second)["status"] == "success"

    stale["status"] = "approved"
    plan_step = _step(first, "Plan")
    job = stack.attempt("apply", resume={
        "step_index": 2, "approved_by": "someone",
        "steps": [{"index": 1, "status": "success", "outputs": plan_step["outputs"],
                   "continue_on_error": False}]},
        plans={"plan": {"id": stale_id, "sha256": stale["sha256"], "size": len(stale["body"])}})
    assert job["status"] == "failed"
    assert "the plan is stale" in _step(job, "Apply")["stderr"]
    assert stale["downloads"] == 0


SLOW_TF = "\n".join([
    'terraform {\n  backend "http" {}\n}',
    'variable "label" {}\nvariable "token" {}\nvariable "tags" {}',
    *(f"""resource "terraform_data" "r{n}" {{
  {f"depends_on = [terraform_data.r{n - 1}]" if n else ""}
  provisioner "local-exec" {{
    command = "trap '' INT; sleep 2"
  }}
}}""" for n in range(6))])


def test_cancelled_while_applying_keeps_what_was_done(stack, monkeypatch):
    """The real engine: it stops after the resource in flight and writes the state, and the
    job reports the inventory before it completes as cancelled. OpenTofu 1.11 gives up its own
    unlock call when interrupted; the lock then ends with the attempt, as in Bentra."""
    monkeypatch.setattr("test_iac_integration.MAIN_TF", SLOW_TF)
    paused = stack.attempt("apply")
    assert paused["status"] == "paused"
    job_id = f"job-{stack.count + 1}"

    def cancel_once_it_applies():
        for _ in range(600):
            if "Creating..." in stack.bentra.log_text():
                stack.bentra.cancelled.add(job_id)
                return
            time.sleep(0.05)

    threading.Thread(target=cancel_once_it_applies, daemon=True).start()
    done = stack.resume_after_approval("apply", paused)
    assert done["status"] == "cancelled", done
    # Terraform 1.5 also writes an entry, without instances, for what it never started.
    created = sum(1 for resource in stack.bentra.state["resources"] if resource["instances"])
    assert 1 <= created < 6
    assert len(stack.bentra.inventories[-1]["resources"]) == created
    assert stack.bentra.inventories[-1]["serial"] == stack.bentra.state["serial"]
    assert stack.attempt("plan")["status"] == "success"  # the stack is usable


def test_a_state_the_engine_could_not_save_is_saved_by_the_runner(stack, monkeypatch):
    """The real engine: Bentra goes down while it applies, and comes back after it gave up."""
    monkeypatch.setattr(iac_backend, "HTTP_RETRY_MAX", 0)

    def go_down_once_it_applies():
        for _ in range(600):
            if "Creating..." in stack.bentra.log_text():
                stack.bentra.state_down = True
                return
            time.sleep(0.02)

    def come_back(_seconds):
        stack.bentra.state_down = False

    monkeypatch.setattr("test_iac_integration.MAIN_TF", SLOW_TF)
    monkeypatch.setattr(unsaved_state, "_sleep", come_back)
    paused = stack.attempt("apply")
    threading.Thread(target=go_down_once_it_applies, daemon=True).start()
    done = stack.resume_after_approval("apply", paused)
    assert done["status"] == "failed", done
    assert "The state of this apply is saved." in stack.bentra.log_text()
    created = [r for r in stack.bentra.state["resources"] if r["instances"]]
    assert created and len(stack.bentra.inventories[-1]["resources"]) == len(created)
    assert stack.attempt("plan")["status"] == "success"
