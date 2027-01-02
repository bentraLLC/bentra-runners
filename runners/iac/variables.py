"""A Stack's variables, from the secrets call's ``stack_variables``:

    [{"key", "value", "is_secret", "category": "terraform" | "env", "hcl"}]

    terraform         into bentra.auto.tfvars.json (0600), which the engine loads by itself
    terraform + hcl   the value is an HCL expression (a list, map, number ...): JSON can't
                      carry one, so it goes to the engine as TF_VAR_<key>
    env               exported to the engine process only, never to script steps

Secret values are masked for the rest of the job.

A run started from the engine's CLI may have variables of its own (-var, -var-file, TF_VAR_*),
the secrets call's ``run_variables``:

    [{"key", "value", "masks"}]

They hold for that run only and win over the Stack's variables and over every *.auto.tfvars of
the code. Each value is an HCL expression, so they go into a tfvars file of their own, named to
be the last one the engines load. Not -var-file: Terraform and older OpenTofu refuse it when
they apply a saved plan, and newer OpenTofu fails when the plan's values are missing then. Any
of them may be a secret: ``masks`` is what to hide in the output.
"""
import json
import os
from dataclasses import dataclass, field
from pathlib import Path

import masking
from input_env import variable_env_name

from .errors import IacError

TFVARS_FILE = "bentra.auto.tfvars.json"
# Files load in name order; "~" sorts after every ASCII letter.
RUN_TFVARS_FILE = "~bentra-run.auto.tfvars"
TERRAFORM = "terraform"
ENV = "env"
TF_VAR_PREFIX = "TF_VAR_"


@dataclass(frozen=True)
class EngineVariables:
    tfvars: dict = field(default_factory=dict)   # name -> text, for the tfvars file
    env: dict = field(default_factory=dict)      # engine environment additions
    refused: tuple = ()                          # env names that are never exported


def split(entries) -> EngineVariables:
    """Sort the secrets call's entries into file, environment and refused. Registers secret
    values with the masker. Raises IacError for an entry that can't be read."""
    if entries is None:
        return EngineVariables()
    if not isinstance(entries, list):
        raise IacError("The Stack's variables came back in a form this runner can't read.")
    tfvars, env, refused, secrets = {}, {}, [], []
    for entry in entries:
        key = entry.get("key") if isinstance(entry, dict) else None
        if not isinstance(key, str) or not key:
            raise IacError("A Stack variable has no name.")
        value = _text(entry.get("value"))
        if entry.get("is_secret") and value:
            secrets.append(value)
        category = entry.get("category") or TERRAFORM
        if category == ENV:
            if variable_env_name(key) is None:
                refused.append(key)
            else:
                env[key] = value
        elif category != TERRAFORM:
            raise IacError(f"Stack variable '{key}' has an unknown category.")
        elif entry.get("hcl"):
            env[TF_VAR_PREFIX + key] = value
        else:
            tfvars[key] = value
    masking.add_active(secrets)
    return EngineVariables(tfvars, env, tuple(sorted(refused)))


def _text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    return json.dumps(value) if isinstance(value, (dict, list)) else str(value)


def write_tfvars(directory, tfvars: dict) -> Path | None:
    """The tfvars file, owner-only (it can hold secrets). None when there is nothing to
    write."""
    return _write(directory, TFVARS_FILE, json.dumps(tfvars)) if tfvars else None


def run_secrets(entries) -> list[str]:
    """What to mask for the run's own variables."""
    return [text for entry in entries if isinstance(entry, dict)
            for text in (entry.get("masks") or ()) if isinstance(text, str) and text]


def check_run_variables(expected, entries) -> None:
    """Every variable the plan step names must have come with the job's secrets: planning
    without one would plan something else than was asked for."""
    missing = sorted(set(expected) - {entry["key"] for entry in entries})
    if missing:
        raise IacError("Bentra did not send the value of this run's variables: "
                       + ", ".join(missing) + ".")


def write_run_tfvars(directory, entries) -> Path | None:
    if not entries:
        return None
    text = "".join(f"{entry['key']} = {entry['value']}\n" for entry in entries)
    return _write(directory, RUN_TFVARS_FILE, text)


def _write(directory, name: str, text: str) -> Path:
    path = Path(directory) / name
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    os.fchmod(fd, 0o600)  # an existing file keeps its old mode through O_CREAT
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
    return path


def remove_tfvars(directory) -> None:
    for name in (TFVARS_FILE, RUN_TFVARS_FILE):
        Path(directory, name).unlink(missing_ok=True)
