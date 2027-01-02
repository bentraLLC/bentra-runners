"""What a Stack holds after an apply, read from ``<engine> show -json`` (the state):

    resources   address, mode, type, name, provider, module, index. No attribute values.
    outputs     name, type, sensitive, and the value only when it is not sensitive.

Posted to Bentra after every apply, failed ones included: a failed apply has usually
created some of its resources. Values are never logged.
"""
import masking

MAX_RESOURCES = 20000  # Bentra refuses a report above these
MAX_OUTPUTS = 1000
ADDRESS_FIELDS = ("address", "name", "module", "index")


def state_identity(pulled) -> tuple:
    """(serial, lineage) of ``<engine> state pull``; (None, None) when there is no state.
    Always both or neither: Bentra refuses one without the other."""
    if not isinstance(pulled, dict):
        return None, None
    serial, lineage = pulled.get("serial"), pulled.get("lineage")
    if (isinstance(serial, int) and not isinstance(serial, bool)
            and isinstance(lineage, str) and lineage):
        return serial, lineage
    return None, None


def _values(shown) -> dict:
    values = shown.get("values") if isinstance(shown, dict) else None
    return values if isinstance(values, dict) else {}


def resources(shown) -> list:
    """Every resource and data source in the state, modules included."""
    found = []
    _collect(_values(shown).get("root_module"), "", found)
    return found


def _collect(module, address: str, found: list) -> None:
    if not isinstance(module, dict):
        return
    for resource in module.get("resources") or []:
        if isinstance(resource, dict) and all(
                resource.get(key) for key in ("address", "type", "name")):
            found.append({
                "address": str(resource.get("address") or ""),
                "mode": "data" if resource.get("mode") == "data" else "managed",
                "type": str(resource.get("type") or ""),
                "name": str(resource.get("name") or ""),
                "provider": str(resource.get("provider_name") or ""),
                "module": address,
                "index": resource.get("index"),
            })
    for child in module.get("child_modules") or []:
        if isinstance(child, dict):
            _collect(child, str(child.get("address") or ""), found)


def outputs(shown) -> list:
    """The root module's outputs; a sensitive one has no ``value`` key at all."""
    found = []
    for name, output in sorted((_values(shown).get("outputs") or {}).items()):
        if not isinstance(output, dict):
            continue
        sensitive = bool(output.get("sensitive"))
        entry = {"name": str(name), "type": output.get("type"), "sensitive": sensitive}
        if not sensitive:
            entry["value"] = output.get("value")
        found.append(entry)
    return found


def step_outputs(shown) -> dict:
    """What the apply step returns to later steps: the non-sensitive outputs by name."""
    return {entry["name"]: entry["value"] for entry in outputs(shown) if not entry["sensitive"]}


def payload(shown, serial, lineage) -> tuple[dict, bool]:
    """(the body of POST …/stack/inventory/, whether a list was cut to Bentra's limit).
    Addresses and output values pass through the job's masks like everything else sent to
    Bentra: a for_each key can be a secret."""
    listed, named = resources(shown), outputs(shown)
    secrets = masking.with_encoded(masking.active())
    body = {
        "serial": serial,
        "lineage": lineage,
        "resources": [masking.mask_fields(resource, ADDRESS_FIELDS, secrets)
                      for resource in listed[:MAX_RESOURCES]],
        "outputs": masking.mask_value(named[:MAX_OUTPUTS], masking.active()),
    }
    return body, len(listed) > MAX_RESOURCES or len(named) > MAX_OUTPUTS
