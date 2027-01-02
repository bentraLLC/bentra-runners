"""Stand-ins for the infrastructure step tests: an engine that is a small script, and
Bentra's stack endpoints in memory."""
import gzip
import json
import os
import stat
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from iac.errors import IacError

ENGINE_SCRIPT = r'''#!%(python)s
import json, os, sys, time
args = sys.argv[1:]
home = os.environ["FAKE_ENGINE_HOME"]
command = " ".join(arg for arg in args[:2] if not arg.startswith("-")) if args[0] == "state" else args[0]
def canned(name):
    path = os.path.join(home, name)
    return open(path).read() if os.path.exists(path) else ""
with open(os.path.join(home, "calls.jsonl"), "a") as log:
    log.write(json.dumps({
        "args": args, "cwd": os.getcwd(),
        "env": {k: v for k, v in os.environ.items()
                if k.startswith(("TF_", "STACK_", "RUN_", "CHECKPOINT", "RUNNER_", "BENTRA_",
                                 "ARM_", "AWS_", "GOOGLE_", "MY_"))},
        "files": {name: open(name).read() for name in
                  ("backend_override.tf.json", "bentra.auto.tfvars.json",
                   "~bentra-run.auto.tfvars") if os.path.exists(name)},
        "identity_files": {name: [open(os.environ[name]).read(),
                                  oct(os.stat(os.environ[name]).st_mode & 0o777)]
                           for name in ("ARM_OIDC_TOKEN_FILE_PATH", "AWS_WEB_IDENTITY_TOKEN_FILE",
                                        "BENTRA_OIDC_TOKEN_FILE", "GOOGLE_APPLICATION_CREDENTIALS")
                           if name in os.environ},
        "tfvars_mode": oct(os.stat("bentra.auto.tfvars.json").st_mode & 0o777)
                       if os.path.exists("bentra.auto.tfvars.json") else None,
    }) + "\n")
delay = canned("sleep_" + command)
if delay:
    time.sleep(float(delay))
if command == "apply" and canned("unsaved_state"):
    open("errored.tfstate", "w").write(canned("unsaved_state"))
code = canned("fail_" + command)
if code:
    print("Error: " + command + " went wrong", file=sys.stderr)
    sys.exit(int(code))
if command == "init":
    os.makedirs(".terraform", exist_ok=True)
    print("Initializing the backend...")
elif command == "validate":
    print("Success! The configuration is valid.")
elif command == "plan":
    out = next(arg.split("=", 1)[1] for arg in args if arg.startswith("-out="))
    open(out, "w").write("PLAN:" + ",".join(args))
    if canned("lock"):
        open(".terraform.lock.hcl", "w").write(canned("lock"))
    print("Plan: 1 to add, 0 to change, 0 to destroy.")
    print(canned("plan_stdout"), end="")
elif command == "show":
    sys.stdout.write(canned("show_plan.json" if args[-1].endswith(".tfplan") else "show_state.json"))
elif command == "state pull":
    sys.stdout.write(canned("state_pull.json"))
elif command == "apply":
    if not os.path.exists(args[-1]):
        print("Error: no plan file", file=sys.stderr)
        sys.exit(1)
    open(os.path.join(home, "applied"), "w").write(
        open(args[-1]).read() + "|" + (open(".terraform.lock.hcl").read()
                                       if os.path.exists(".terraform.lock.hcl") else ""))
    print("Apply complete!")
'''


class FakeEngine:
    """A script named ``tofu`` whose answers are files in its home directory."""

    def __init__(self, home: Path):
        self.home = Path(home)
        self.home.mkdir(parents=True, exist_ok=True)
        self.binary = self.home / "tofu"
        self.binary.write_text(ENGINE_SCRIPT % {"python": sys.executable})
        self.binary.chmod(self.binary.stat().st_mode | stat.S_IXUSR)
        self.resolved = []

    def set(self, name: str, content) -> None:
        text = content if isinstance(content, str) else json.dumps(content)
        (self.home / name).write_text(text)

    def calls(self) -> list:
        log = self.home / "calls.jsonl"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def commands(self) -> list:
        return [call["args"] for call in self.calls()]

    def env(self) -> dict:
        """What the engine process inherits besides the fake's own settings."""
        return {"PATH": os.environ.get("PATH", ""), "FAKE_ENGINE_HOME": str(self.home),
                "RUN_VARIABLE": "from-the-run"}

    # the EngineCache interface
    def resolve(self, engine, version, destination, log=None):
        self.resolved.append((engine, version, destination))
        if log:
            log(f"{engine} {version}: test engine")
        return str(self.binary)


class LocalEngines:
    """Hands out an engine already installed on this machine (integration tests)."""

    def __init__(self, binary: str):
        self.binary = binary

    def resolve(self, engine, version, destination, log=None):
        return self.binary


class FakeApi:
    """Bentra's stack endpoints, in memory."""

    def __init__(self):
        self.uploads = []       # (step id, body, sha256, summary)
        self.changes = {}       # plan id -> resources
        self.diffs = {}         # plan id -> the attribute changes document
        self.fail_diff = False
        self.generated = {}     # plan id -> the generated configuration document
        self.bundles = {}       # plan id -> (body, sha256 header)
        self.inventories = []
        self.refuse_download = None
        self.fail_inventory = False
        self.token_calls = []   # (token path, audience)
        self.token_ttl = 600.0
        self.refuse_token = None

    def identity_token(self, token_path, audience):
        if self.refuse_token:
            raise IacError(self.refuse_token)
        self.token_calls.append((token_path, audience))
        expires = datetime.now(timezone.utc) + timedelta(seconds=self.token_ttl)
        return f"eyJ.fake-token-{len(self.token_calls)}.sig", expires.isoformat()

    def upload_plan(self, step_id, body, sha256, summary):
        plan_id = f"plan-{len(self.uploads) + 1}"
        self.uploads.append((step_id, body, sha256, summary))
        self.bundles[plan_id] = (body, sha256)
        return plan_id

    def post_changes(self, plan_id, resources):
        self.changes[plan_id] = resources

    def upload_plan_diff(self, plan_id, body):
        if self.fail_diff:
            raise IacError("Reporting the plan's attribute changes: Bentra answered HTTP 500.")
        self.diffs[plan_id] = json.loads(gzip.decompress(body))

    def upload_generated_config(self, plan_id, body):
        self.generated[plan_id] = json.loads(gzip.decompress(body))

    def download_plan(self, plan_id):
        if self.refuse_download:
            raise IacError(self.refuse_download)
        if plan_id not in self.bundles:
            raise IacError("Bentra no longer has this plan. Run a new plan.")
        return self.bundles[plan_id]

    def post_inventory(self, body):
        if self.fail_inventory:
            raise IacError("Reporting the Stack's resources: Bentra answered HTTP 500.")
        self.inventories.append(body)


def http_stack(job_id="job-1", **extra) -> dict:
    return {
        "id": "stack-1", "name": "dev", "engine": "opentofu", "engine_version": "1.8.5",
        "directory": "infra", "operation": None,
        "backend": {
            "type": "http",
            "address": f"/api/v1/runner/runs/{job_id}/stack/state/",
            "lock_address": f"/api/v1/runner/runs/{job_id}/stack/state/lock/",
            "unlock_address": f"/api/v1/runner/runs/{job_id}/stack/state/lock/",
            "lock_method": "POST", "unlock_method": "DELETE",
            "username": job_id, "password": "state-password-abc",
        },
        "plan_encryption": "bentra",
        **extra,
    }
