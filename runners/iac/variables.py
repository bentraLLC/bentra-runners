"""A Stack's variables, from the secrets call's ``stack_variables``:

    [{"key", "value", "is_secret", "category": "terraform" | "env", "hcl"}]

    terraform         into bentra.auto.tfvars.json (0600), which the engine loads by itself
    terraform + hcl   the value is an HCL expression (a list, map, number ...): JSON can't
                      carry one, so it goes to the engine as TF_VAR_<key>
    env               exported to the engine process only, never to script steps

Secret values are masked for the rest of the job.
"""
import json
import os
from dataclasses import dataclass, field
from pathlib import Path

import masking
from input_env import variable_env_name

from .errors import IacError

TFVARS_FILE = "bentra.auto.tfvars.json"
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
    if not tfvars:
        return None
    path = Path(directory) / TFVARS_FILE
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    os.fchmod(fd, 0o600)  # an existing file keeps its old mode through O_CREAT
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(tfvars, handle)
    return path


def remove_tfvars(directory) -> None:
    Path(directory, TFVARS_FILE).unlink(missing_ok=True)
