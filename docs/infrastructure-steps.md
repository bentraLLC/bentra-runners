# Infrastructure steps (OpenTofu and Terraform)

A step with `infrastructure:` runs a Stack's engine in place of a script.

```yaml
steps:
  - id: plan
    name: Plan
    infrastructure: plan              # validate | plan | apply
  - id: apply
    name: Apply
    if: steps.plan.outputs.has_changes == 'true'
    approval:
      message: "Apply ${{ steps.plan.outputs.add }} to add, ${{ steps.plan.outputs.destroy }} to destroy?"
    infrastructure: apply             # applies the nearest earlier plan step's plan
```

The mapping form takes options: `infrastructure: {operation: plan, destroy: true}`,
`{operation: plan, refresh_only: true}`, `{operation: apply, plan: <plan step id>}`. A step
may set `timeout_minutes` (1 to 360; an hour when unset, and never more than what is left of
the run's own limit). `if:`, `approval:` and `continue_on_error` work as on any step. For an
operation started on a Stack (plan, apply, destroy, refresh, validate) Bentra sends the steps
with the job and they run in place of the version's `workflow.yml`.

The code is in [`runners/iac/`](../runners/iac/).

## What each operation does

All commands run in the workflow's working directory joined with the Stack's directory,
with `-input=false -no-color`.

| Operation | Commands | Result |
|---|---|---|
| `validate` | `init -backend=false`, `validate` | No state is read. |
| `plan` | `init`, `plan -out=plan.tfplan -lock-timeout=60s` (plus `-destroy` or `-refresh-only`), `show -json plan.tfplan`, `state pull` (Bentra-managed state only) | The saved plan is uploaded to Bentra with its counts and the list of changed resources (address, type, name, actions, whether it is imported; never values). Outputs: `has_changes` (the text `true` or `false`; a plan that only imports is `true`), `add`, `change`, `destroy`, `replace`, `plan_id`. |
| `apply` | download the plan, restore `.terraform.lock.hcl`, `init`, `apply -lock-timeout=60s plan.tfplan`, `show -json`, `state pull` | Exactly the saved plan is applied. The Stack's resources and outputs are reported to Bentra after every apply, a failed one included. Outputs: the engine outputs that are not sensitive. |

An apply step with `approval:` pauses the run. The workspace is gone while it waits; the
attempt that resumes downloads the plan the earlier attempt uploaded. Bentra refuses the
download, and the step fails saying why, when the plan was not approved, is stale (the state
changed since), expired or was discarded. The runner downloads a plan only to apply it.

A failure to report the resource list after a successful apply does not fail the step: the
infrastructure changed and the state is stored. The step log says the list was not updated.

## The engine

| Engine | Versions | Downloaded from |
|---|---|---|
| OpenTofu | 1.6.0 and later | `github.com/opentofu/opentofu` releases |
| Terraform | 1.0.0 up to 1.5.7 (its last open-source release) | `releases.hashicorp.com` |

The Stack pins an exact version. The runner downloads that release for its own platform
(linux or darwin, amd64 or arm64) and verifies it before anything runs:

1. The release's `SHA256SUMS` file must carry the publisher's signature. It is checked with
   gpg against the publisher keys shipped in `runners/iac/keys/` (OpenTofu
   `E3E6E43D84CB852EADB0051D0C0AF313E5FD9F80`, HashiCorp
   `C874011F0AB405110D02105534365D9472D7468F`), each in an empty keyring of its own.
2. The archive must have the sha256 that file lists.

The runner image sets `RUNNER_IAC_REQUIRE_SIGNATURE=true`: an engine whose signature can't be
checked is refused. Outside the image, on a machine without gpg, the signature check is
skipped with a warning and only the checksum is verified; set the variable to refuse that
too.

The `tools:` setting of script steps (tfenv / tofuenv) is separate and unchanged. An
infrastructure step never uses a Terraform or OpenTofu that happens to be on `PATH`.

### Cache

`BENTRA_IAC_CACHE` (the chart sets `/cache/iac`; default `/workspace/iac`) keeps, per engine
and version, the checksum file, its signature and the release archive under
`engines/<engine>/<version>/<sha256>/`. Runners that share the directory lock per version.
Nothing in the cache is trusted as found: the signature is checked and the archive hashed
again on every use, then the executable is unpacked into a directory of the job's own, which
is removed when the job ends. With a valid cache a job downloads nothing. Without gpg the
checksum file is fetched again for every job.

### Mirrors for air-gapped pools

`RUNNER_IAC_MIRROR_OPENTOFU` and `RUNNER_IAC_MIRROR_TERRAFORM` (chart:
`infrastructure.mirror.opentofu` / `.terraform`; the Docker orchestrator passes them to its
workers) replace the publisher's base URL. The mirror serves the publisher's files under the
publisher's names:

```
<opentofu mirror>/v1.8.5/tofu_1.8.5_linux_amd64.zip
<opentofu mirror>/v1.8.5/tofu_1.8.5_SHA256SUMS
<opentofu mirror>/v1.8.5/tofu_1.8.5_SHA256SUMS.gpgsig
<terraform mirror>/1.5.7/terraform_1.5.7_linux_amd64.zip
<terraform mirror>/1.5.7/terraform_1.5.7_SHA256SUMS
<terraform mirror>/1.5.7/terraform_1.5.7_SHA256SUMS.sig
```

Signatures and checksums are verified exactly as for a direct download, so the mirror does
not have to be trusted. Providers are downloaded by the engine itself: point it at your
provider mirror with the engine's own settings (a CLI configuration file in your image).

## State

For Bentra-managed state the runner writes `backend_override.tf.json` with an empty `http`
backend block into the Terraform root and gives the engine every setting through its
environment: `TF_HTTP_ADDRESS`, `TF_HTTP_LOCK_ADDRESS`, `TF_HTTP_UNLOCK_ADDRESS`,
`TF_HTTP_LOCK_METHOD`, `TF_HTTP_UNLOCK_METHOD`, `TF_HTTP_RETRY_MAX`, `TF_HTTP_USERNAME`,
`TF_HTTP_PASSWORD`. Your code needs `terraform { backend "http" {} }` or no backend block.
The password opens this attempt's state and nothing else.

The addresses are not in the file on purpose. A saved plan records the backend block it was
made with and `apply plan.tfplan` uses that record. The state URLs belong to one attempt,
and an approved plan is applied by a later attempt, so a URL written into the block would
send the apply to an attempt that no longer runs.

For a Stack on your own backend (`azurerm`, `s3`, `gcs`) the file holds the backend settings
Bentra sent, unchanged, and no credentials: the engine authenticates the way the provider
does ([Cloud authentication](cloud-authentication.md)).

### RUNNER_PLAN_KEY (Stacks on your own backend only)

A saved plan holds every value the plan read. For a Stack on Bentra-managed state the
runner uploads it over TLS and Bentra encrypts it. For a Stack on your own backend the
runner encrypts it first (AES-256-GCM, bound to the Stack and the run), so Bentra stores
ciphertext it cannot open and can't pass off as another run's plan:

```bash
openssl rand -base64 32      # base64 of 32 random bytes
```

Give the same key to every runner of the pool: the attempt that applies is rarely the pod
that planned. With the chart, put it in a Secret and name it in
`infrastructure.planKeySecret` (`name`, `key`). It is set on the claimer only, which hands it to
the process of a job that needs it, out of reach of the job's steps. Without the
key a plan step for such a Stack fails before the engine starts. A plan encrypted with
another key fails to decrypt at apply; run a new plan after changing the key.

The runner removes `RUNNER_PLAN_KEY` from the environment of every step and of the engine.
`RUNNER_PLAN_KEY_FILE` names a file holding the key instead (a mounted secret, for
example); the runner reads it at start and never deletes your file. Steps run as the same user
as the process that runs the job, so a file mounted there can be read by every step: with the
chart use `planKeySecret`, and never mount the key with `extraVolumes` or set it in `extraEnv`,
which reach the executor.

The Docker orchestrator takes the key from its own `RUNNER_PLAN_KEY` or
`RUNNER_PLAN_KEY_FILE` and copies it into each worker container as a file only the worker's
user can read, next to the job file (`/handoff/plan.key`), never in the container's
environment (`docker inspect` shows that). The worker reads it into its own process and
deletes the file before any step runs.

## What the engine process gets

- The environment a script step gets: form inputs and the run's variables (workflow and
  collection variables, secrets included).
- The Stack's variables. Terraform variables go to `bentra.auto.tfvars.json` (mode 0600) in
  the Terraform root; a variable marked HCL (a list, map or number expression) goes as
  `TF_VAR_<name>`; environment variables of the Stack are exported to the engine only,
  never to script steps.
- `TF_IN_AUTOMATION=1`, `TF_INPUT=0`, `CHECKPOINT_DISABLE=1`, and `TF_PLUGIN_CACHE_DIR`
  pointing at a directory that lasts for this job only (providers are not shared between
  jobs).
- The `TF_HTTP_*` settings above for Bentra-managed state.
- In plan and apply steps, the sign-in for each of the Stack's identities (below).
- Never the runner token, the job's attempt token or `RUNNER_PLAN_KEY`.

Engine output streams to the step's log as it is printed. Secret values (variables marked
secret, the state password, identity tokens) are masked in everything the runner sends; the engine masks
values it knows are sensitive itself. `show -json` and `state pull` output holds values and
is parsed in memory, never logged.

When the step ends, what the runner wrote is removed: the override file, the tfvars file,
`plan.tfplan`, `.terraform`, and the identity token and credential files.

## Cloud sign-in: the Stack's identities

The job lists the Stack's identities (`stack.identities`, at most one per cloud: `azure`,
`aws`, `gcp`, `oidc`). For plan and apply steps (validate signs in to nothing):

- **mode `bentra`.** Before the engine starts, the runner fetches the run's token from
  Bentra (`GET <token_path>?audience=<audience>` with the attempt token), writes it to a
  file (mode 0600) in the job's private directory and sets the cloud's variables for the
  engine process only, never for script steps and never in the runner's own environment
  ([Cloud authentication](cloud-authentication.md) lists them per cloud). If Bentra refuses
  the first token, the step fails before the engine runs, naming the cloud and Bentra's
  error code (`audience_not_allowed`, `not_running`, `identity_unavailable` ...).
- **mode `runner`.** Nothing is fetched; the step log says the runner's own identity is
  used and the engine finds it the way the provider does.

Tokens live 10 minutes. While the step runs, a background thread fetches a new token at two
thirds of the current one's lifetime and replaces the file atomically (a reader sees the
old token or the new one). A failed refresh is written to the step log, without the token,
and tried again every 15 seconds. Each engine command (`init`, `plan`, `show`, `apply` ...)
is a new process and reads the current file. Refreshing stops and the files are removed
when the step ends.

An identity's variables take precedence: when the run's variables or the Stack's env
variables set the same names, the identity's values are used, and credentials that the
cloud's own credential chain would prefer over the token (`ARM_CLIENT_SECRET`,
`AWS_ACCESS_KEY_ID`, `GOOGLE_CREDENTIALS` and similar) are removed from the engine's
environment. The step log names what was replaced or removed, never values.

Every token is masked in the step log and in what the runner reports, and is sent nowhere
but the cloud's sign-in.

## Time limits and stopping

A step that reaches its limit is interrupted: the engine gets SIGINT, which both engines
treat as "finish the operation in flight and write the state", then 120 seconds, then
SIGKILL. The resource list is still reported afterwards. Script steps keep SIGTERM and 10
seconds.

### When the state can't be saved

The engine tries a state write to Bentra seven times in about a minute. When it gives up, it fails
the apply and leaves the new state in `errored.tfstate`, the only record of what it created. The
runner then stores that file itself, before the workspace is removed: in Bentra through the state
address, waiting out outages and rate limits for up to ten minutes, or in your own backend with
`state push`. The step stays failed, and its log ends with "The state of this apply is saved." If it
says "THE STATE OF THIS APPLY WAS NOT SAVED", compare the Stack's state with what exists, and import
what is missing, before the next apply.

An apply can run for a long time: Bentra gives a run on a Stack two hours. The chart's
`terminationGracePeriodSeconds` (7800 seconds by default) and the `--stop-timeout` / `stop_grace_period`
of the Docker examples let it finish during an update; keep them above your longest run. What evicts a pod may allow
less: cluster autoscalers and spot instances often give 10 minutes or 30 seconds.

With the chart, an apply still running five minutes before the end of the grace period (or half of
one under ten minutes) is interrupted as above, its state is saved and the run is reported failed:
"The runner was shut down before the run finished". The runner goes by the value the pod was
created with, so it can't see a shorter one given by a drain.

## Running a runner on a laptop

For testing against a local Bentra, run the released image with an env file. This is the
single-process mode: steps can read the runner token, so use it for development only.

```bash
cat > runner.env <<'ENV'
BENTRA_API_URL=http://host.docker.internal:8000
BENTRA_TLS_VERIFY=false
BENTRA_RUNNER_TOKEN=rnr_...
BENTRA_RUNNER_NAME=laptop
BENTRA_IAC_CACHE=/cache/iac
ENV

docker run --rm --env-file runner.env \
  -v bentra-iac-cache:/cache \
  ghcr.io/bentrallc/runner:<version> --continuous
```

`http://` needs `BENTRA_TLS_VERIFY=false`. The named volume keeps downloaded engines between
runs. Cloud credentials for a test Stack are best set as the Stack's environment variables
in Bentra; for a quick local test you can also add the provider's variables to `runner.env`
(the engine inherits the runner's environment), which is not something to do on a shared
pool. Add `RUNNER_PLAN_KEY=<base64 key>` to the file to test a Stack on your own backend;
with the Docker orchestrator set it on the orchestrator, which hands it to each worker.

To run the code from a checkout instead: `cd runners && python worker.py --continuous` with
the same variables exported. Without gpg installed the engine's signature check is skipped
with a warning.

## Tests

`runners/tests/test_iac_*.py`. `test_iac_integration.py` runs a real engine end to end
against a local stand-in for Bentra (state backend, plans, inventory): validate, plan,
approval, apply, a plan with no changes, destroy. It needs `tofu` on `PATH` and is skipped
without it; `IAC_TEST_ENGINE=/path/to/binary` runs it against another release.
