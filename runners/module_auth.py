"""Which fields of a module step's ``auth`` are secret, read from the pinned package's
module.yaml (``auth.methods``). Only those are masked: masking is job-wide substring
replacement, so masking a plain value like a warehouse name would hide it in every log line
of the run.

The built-in types mirror Bentra's ``modules/auth.py``.
"""

BUILTIN_SECRET_FIELDS = {
    "token": {"token"},
    "basic": {"password"},
    "api_key": {"key"},
    "oauth2_client_credentials": {"client_secret"},
}
CUSTOM = "custom"


def secret_fields(manifest, method_id) -> set | None:
    """The secret field names of the method a step names, or None when the manifest doesn't
    declare it (the caller then masks every value)."""
    auth = manifest.get("auth") if isinstance(manifest, dict) else None
    methods = auth.get("methods") if isinstance(auth, dict) else None
    if not isinstance(methods, list):
        return None
    for method in methods:
        if not isinstance(method, dict):
            continue
        kind = method.get("type")
        if kind == CUSTOM and method.get("name") == method_id:
            fields = method.get("fields")
            if not isinstance(fields, dict):
                return None
            return {name for name, spec in fields.items()
                    if isinstance(spec, dict) and spec.get("secret")}
        if kind != CUSTOM and kind == method_id and kind in BUILTIN_SECRET_FIELDS:
            return set(BUILTIN_SECRET_FIELDS[kind])
    return None
