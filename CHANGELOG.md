# Changelog

All notable changes to the bentra-runner image and Helm chart are documented here.

Format follows [Keep a Changelog](https://keepachangelog.com/en/1.0.0/).
Versioning follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]
- Licensed under Apache-2.0, with contributing guide (DCO sign-off), code of conduct, support
  page, issue forms and third-party notices. The images carry `org.opencontainers.image.licenses`.
- The sample workflow moved to `examples/github-smoke-test/`; the dev scripts to `scripts/dev/`.

## [0.27.0] - 2026-12-22

### Added
- **`stack` step: create a stack from a workflow** (`stack_step.py`). Bentra validates the
  block when the version is published and keeps everything but its templated values; the
  runner fills in `name`, `description`, `tags` and `variables` holding `${{ }}` from the
  run's inputs and earlier steps' outputs (never `vars`), posts them to
  `runs/<job>/stacks/` with the attempt token, and pauses the run until the stack's first
  run ends (`resume.kind: child_run`, like a waiting `trigger_workflow`). The step's outputs
  are `run_id`, `url`, `conclusion` and `stack` (`id`, `name`, `status`, `url`, and the
  stack's outputs that are not sensitive), so a later step can read
  `${{ steps.<id>.outputs.stack.outputs.<name> }}`. A first run that does not succeed fails
  the step. A workflow may have any number of `stack` steps.
- Plan step kind `stack`; needs a Bentra build with that kind and the stack step endpoint.

### Security
- The image scan ignores 21 more node-tar CVEs in the tar bundled inside npm: every npm
  release still bundles tar 7.5.22 and the fixes are in tar 8, which npm can't use yet. Reasons
  in `.trivyignore`.

0.26.0 was never published: this is the first release with its changes.

## [0.26.0] - 2026-12-20

### Added
- **Infrastructure steps.** A step with `infrastructure: validate | plan | apply` (or the
  mapping form with `destroy`, `refresh_only`, `plan`) runs the Stack's OpenTofu or Terraform
  in the workflow's working directory joined with the Stack's directory. For an operation
  started on a Stack, the steps Bentra sends with the job run in place of `workflow.yml`.
  `if:`, `approval:` and step outputs work as on any step: an apply with `approval:` pauses,
  and the attempt that resumes applies the plan the earlier attempt saved. Bentra hands
  Infrastructure runs only to runners at 0.26.0 or later.
  [docs/infrastructure-steps.md](docs/infrastructure-steps.md)
- **Verified engines.** The exact pinned release (OpenTofu 1.6.0+, Terraform up to 1.5.7) is
  downloaded for the runner's platform, its `SHA256SUMS` signature checked with gpg against
  publisher keys shipped in `runners/iac/keys/`, and the archive's sha256 checked, on every
  use. Cached under `BENTRA_IAC_CACHE` (chart: `/cache/iac`). The image sets
  `RUNNER_IAC_REQUIRE_SIGNATURE=true`. Mirrors for air-gapped pools:
  `RUNNER_IAC_MIRROR_OPENTOFU`, `RUNNER_IAC_MIRROR_TERRAFORM`.
- **State, plans, inventory.** Bentra-managed state through the engine's `http` backend
  (`backend_override.tf.json` with an empty block, settings through `TF_HTTP_*`); a Stack on
  your own `azurerm` / `s3` / `gcs` backend gets its settings written as sent, with no
  credentials. Saved plans are uploaded with a summary that holds no values, and for a Stack
  on your own backend encrypted first with `RUNNER_PLAN_KEY`. The Stack's resources and
  outputs are reported after every apply.
- **Secretless cloud sign-in.** For each of the Stack's identities in mode `bentra`, plan and
  apply steps fetch the run's Bentra-issued OIDC token, keep it in a 0600 file refreshed at
  two thirds of its lifetime while the engine runs, and set the cloud's variables for the
  engine only (azure `ARM_USE_OIDC` / `ARM_OIDC_TOKEN_FILE_PATH`, aws
  `AWS_WEB_IDENTITY_TOKEN_FILE` / `AWS_ROLE_ARN`, gcp an `external_account` file in
  `GOOGLE_APPLICATION_CREDENTIALS`, oidc `BENTRA_OIDC_TOKEN_FILE`). Mode `runner` leaves the
  platform's own identity. [docs/cloud-authentication.md](docs/cloud-authentication.md)
- **Stack variables** from the secrets call: Terraform variables in `bentra.auto.tfvars.json`
  (0600), HCL values as `TF_VAR_*`, environment variables for the engine only.
- An engine that reaches its time limit gets SIGINT and 120 seconds before SIGKILL, so it
  can write its state. `timeout_minutes` (1 to 360) per infrastructure step.
- Chart: `infrastructure.mirror.opentofu` / `.terraform` and `infrastructure.planKeySecret`.
  The Docker orchestrator passes the mirror settings to its workers, and the plan key as a
  read-once file (`/handoff/plan.key`, never the container's environment).
- `RUNNER_PLAN_KEY_FILE`: the plan key from a file (a mounted secret).
- [docs/cloud-authentication.md](docs/cloud-authentication.md): how Infrastructure runs
  authenticate to Azure, AWS and Google Cloud. Runner-native identity is the recommended way.
- **`trigger_workflow` step: start another Bentra workflow** (`trigger_workflow.py`,
  `workflow_trigger_client.py`). Keys: `workflow` (the target's UUID), optional `inputs`
  (up to 50 names; text, numbers or true/false; `${{ inputs.x }}`, `${{ vars.X }}` and
  `${{ steps.id.outputs.k }}` are filled in), `wait` (default false), `timeout_minutes`
  (1-1440, default 60), `fail_on_child_failure` (default true) and `auto_approve` (default
  false: a form workflow's request is approved at once when Bentra allows it).
  - The runner asks Bentra (`POST /api/v1/runner/runs/<job>/workflow-triggers/`); Bentra
    decides whether the workflow may trigger the target and creates the child run or request.
    A refusal fails the step with Bentra's reason; a 5xx or network error is retried three
    times (Bentra creates one child per run and step, so a retry never starts a second one).
  - Without `wait` the step passes once Bentra accepts; its outputs are `run_id`,
    `request_id`, `url`, `status` and `conclusion` (empty). A "Bentra workflow" check links
    the child.
  - With `wait` the run pauses like an approval (`paused.kind: child_run`) and lets go of the
    runner. When the child finishes, Bentra queues the run again with
    `resume.kind: child_run`; the runner completes the step from the child's conclusion
    without triggering again, and fails it unless the child succeeded or
    `fail_on_child_failure` is false.
  - Plan step kind `trigger_workflow`; invalid steps fail the run before any step executes.
- **`github_workflow_dispatch` can use the workflow's own GitHub credentials**
  (`github_auth.py`). A `GITHUB_TOKEN` variable, or `GITHUB_APP_ID`,
  `GITHUB_APP_INSTALLATION_ID` and `GITHUB_APP_PRIVATE_KEY` (the runner mints an installation
  token for the one repository with Actions: write), replaces the connector; with neither the
  connector is used as before. `GITHUB_API_URL` points explicit credentials at GitHub
  Enterprise Server, for hosts the operator allows in `BENTRA_GITHUB_API_HOSTS`
  (api.github.com always). Explicit credentials never fall back to the connector; a partial or
  ambiguous set fails the run. The step log says which credentials were used.

### Changed
- `RUNNER_PLAN_KEY` is never part of a step's environment.
- The Linux VM installer copies the `iac` package.
- **Upgrade note:** a workflow that already has a `GITHUB_TOKEN` variable (for its scripts)
  and a `github_workflow_dispatch` step now dispatches with that token instead of the
  connector; one that also has any `GITHUB_APP_*` variable fails "Set up job" as ambiguous.
  Rename the variable to keep using the connector.
- A workflow with a `github_workflow_dispatch` step and no connector now fails in "Set up
  job" (after the run's variables are fetched), not before the plan, and only when it has no
  GitHub variables either.
- A run resumed after a pause keeps the failure path of a step that failed before it: later
  steps run only when their condition asks about the failure.

### Security
- Secret variables, the GitHub credential variables and password answers are never passed to
  a triggered workflow: an input that reads one, or contains a masked secret value, fails the
  step without showing the value.
- `GITHUB_TOKEN`, every line of `GITHUB_APP_PRIVATE_KEY` and minted installation tokens are
  masked, whether or not the variables are marked secret.

### Runner compatibility
- Needs a Bentra build with the `trigger_workflow` step kind, the workflow-triggers endpoint
  and `child_run` pauses and resumes. That build hands any run only to runners at 0.26.0 or
  later (`RUNNER_MIN_VERSION`), and Infrastructure runs only to 0.26.0 or later
  (`RUNNER_MIN_IAC_VERSION`).

## [0.25.2] - 2026-12-02

### Changed
- **CI and publishing run on GitHub-hosted runners** (`ubuntu-24.04`). The repository is
  public, and the organization's self-hosted runners don't serve public repositories, so the
  0.25.0 and 0.25.1 builds never ran. 0.25.2 is the first release whose images, chart and
  orchestrator are published; it contains everything in 0.25.0 and 0.25.1.

## [0.25.1] - 2026-12-02

### Fixed
- **The Linux VM installer works again.** `runners/install.sh` was pinned to release 0.1.0
  and to a hand-kept file list, so every release's script downloaded 0.1.0 files and failed
  with a 404. It now installs its own release (or `--version X.Y.Z`) from the tag's source
  archive, copying every module in `runners/`; `--source DIR` installs from a local checkout.
  CI fails when the script's version and `VERSION` differ.
- **VM runners have the image's tools.** The installer adds uv, Node.js, kubectl, and
  tfenv / tofuenv with the image's default Terraform and OpenTofu versions, all pinned and
  checksummed as in the Dockerfile. Each instance gets a state directory
  (`/var/lib/bentra-runner/<instance>`) for its home, workspaces and caches, the only place
  besides its logs the service can write; code and venv belong to root, and Python
  dependencies install with `--require-hashes`.

## [0.25.0] - 2026-11-25

A production-readiness pass: the Docker orchestrator now confines each job's container, a
claimed job is never lost without Bentra hearing about it, and the image and release pipeline
are pinned and checked. See SECURITY.md for what the runner enforces and what the host must.

### Added
- **The Docker orchestrator is published** as `ghcr.io/bentrallc/orchestrator`, with the
  runner's tags (`X.Y.Z`, `X.Y`, `X`, `stable`, `edge`, `sha-*`), for amd64 and arm64, scanned
  on both, signed with cosign, with SBOM and provenance. Before, it had to be built from
  source, and the `docker pull` Bentra showed for Docker runners failed.

### Security
- **Docker orchestrator: job containers are confined.** No capabilities, `no-new-privileges`,
  read-only root filesystem, memory / CPU / process limits (`BENTRA_WORKER_MEMORY`,
  `BENTRA_WORKER_CPUS`, `BENTRA_WORKER_PIDS`, `BENTRA_WORKER_TMP_SIZE`,
  `BENTRA_WORKER_READ_ONLY`), an init process, and writable space only in the container's own
  volumes. Before, they ran with Docker's defaults and no limits.
- **Docker orchestrator: the job is handed over as a file**, read once and deleted, not in the
  `BENTRA_PREFETCHED_JOB` environment variable, where `docker inspect` showed password
  answers and the attempt token. (The variable is still read, for older orchestrators. It also
  failed outright for a job larger than the kernel's 128 KB limit on one variable.)
- **Plain `http://` to Bentra is refused** unless `BENTRA_TLS_VERIFY=false`. A warning is
  logged whenever verification is off.
- **Run variables named `BASH_ENV`, `ENV`, `LD_PRELOAD`, `LD_AUDIT`, `PS4`, `PROMPT_COMMAND`,
  `SHELLOPTS`, `BASHOPTS` or `BASH_FUNC_*` are not exported to steps** (bash or the loader runs
  code because of them). They stay in `bento_variables.json`, and "Set up job" says so.
- Check messages and details are masked in the completion report; the attempt token is masked
  in the runner's log; job credentials are dropped when a redirect leaves Bentra's host.
- Archives (snapshots, module packages) are refused past 4 GiB or 200,000 entries unpacked
  (`BENTRA_MAX_EXTRACT_BYTES`, `BENTRA_MAX_EXTRACT_ENTRIES`); a module entrypoint must be inside
  its package; dataset names must be plain names.
- Image: runner code is owned by root and read-only to every runner user; base images pinned
  by digest; kubectl checked against its published sha256; Python dependencies installed with
  `--require-hashes`.
- Chart: `image.digest`, `runner.existingSecret`, optional `networkPolicy`.
- Pipeline: per-job token permissions, actions pinned by commit, the arm64 image is scanned
  too, the Helm chart is signed, a weekly scan of the released image, and CI runs ruff, bandit,
  pip-audit, gitleaks, shellcheck and kubeconform.

### Fixed
- **Docker orchestrator hung on shutdown** when a job was running: the thread that notices
  finished containers stopped with the signal, and running jobs lost their heartbeat.
- **A claimed job could vanish**: with a full queue, a missing image or a Docker error the
  orchestrator only logged it and the run stayed "running" until Bentra's reaper. It is now
  reported as failed at once. The same for a job container or job process that is killed (out
  of memory): the orchestrator, or the executor's supervisor, reports it.
- **KEDA scaler sent no credentials**: the `metrics-api` trigger lacked `authMode: "bearer"`,
  so the queue-depth call was anonymous and a `ScaledJob` never scaled up.
- A step that printed without end, or one endless line, grew the runner's memory without
  bound. Output is now read in pieces of at most 16 KB, 10 KB is kept, and log lines Bentra
  can't take fast enough are dropped and counted.
- A bash step could run past the job's time limit; it now gets at most what is left of it.
- `run:` that isn't text, or `continue_on_error` that isn't `true`/`false` (the text "false"
  counted as true), is refused when the run is planned rather than crashing or misbehaving.
- Polling retries back off (5 s to 60 s, jittered) rather than every 5 s; a malformed job
  response no longer crashes a one-job runner; a worker container stopped with SIGTERM
  finishes its job.
- Plain `terraform` / `tofu` (no version asked for) works when the tools' config lives in the
  job's home: the image's default version is carried over.
- `BENTRA_TLS_VERIFY=false` now applies to the log stream as well.

### Changed
- Log lines go to Bentra over one kept-alive connection, 100 per request by default (was a new
  connection per 10): `config.logBatchSize`.
- Image: about 0.4 GB smaller (a `chown -R` layer stored the Terraform and OpenTofu trees
  twice). OpenTofu's default is pinned (1.13.10) rather than "latest at build time".
- A log line now starts with `[job <id>]` while a job runs. `/health` reports the runner's
  real version.
- The chart's default `image.tag` is stamped from the release tag by the pipeline.

### Removed
- `metrics.py` and `prometheus_client`: nothing imported them. `pushgateway.url` is ignored.
- The workflow `retry:` policy class, which nothing used: steps were never retried.
- `runners/kubernetes_deployment/secret.yaml` (a placeholder that looked like a token).

## [0.24.1] - 2026-11-15

0.23.0 and 0.24.0 were never published: their image failed the publish scan. This is the
first release with everything listed under them.

### Fixed
- The Python 3.13 and 3.14 interpreters in the image shipped a pip whose vendored certifi
  has a critical advisory. That pip is removed: packages go into those interpreters'
  virtual environments with `uv pip install`. The base image's Python 3.12 keeps its pip.

## [0.24.0] - 2026-11-15

### Added
- **Module environments are kept across jobs, in a cache steps can't write** (`sealing.py`,
  `env_prepare.py`). A third container in a Deployment pod, `cache` (uid 1002, no token,
  runs no workflow or module code), is the only writer of `/sealed`; the executor mounts it
  read-only. Before a job's own process starts, the executor's supervisor works out each
  pinned module's environment key in a child that runs no module code, builds a missing one
  in another child, kills everything that build left running, and asks the cache container
  to copy the result under that key. It then wipes the executor's directories. The job
  finds the environment in the cache ("using its cached environment") and links to it at
  the path it was built at; later jobs skip the build.
- The cache container acts on a request only when the supervisor is running and has let go
  of its `quiet` lock on purpose, which it does only after killing every other process. The
  supervisor takes both locks when its container starts, before any job, and exits if it
  can't (the cache container never started, or a lock is never released): a step never
  finds them free. The lock files are on a volume of the pod's own (`/seal-ctl`). A request
  a step writes, or one left by a container that died, is ignored. It copies
  directories, files and links only (links as links), refuses an environment whose metadata
  is for another key or that is over `BENTRA_SEALED_ENV_MAX_BYTES`, and drops the oldest
  environments past `BENTRA_SEALED_CACHE_BYTES` (6 GiB), never one a job has open. The
  executor uses a sealed environment only from a directory it cannot write.
- Chart values `cache.enabled`, `cache.epoch` (`BENTRA_CACHE_EPOCH`: change it to rebuild
  every environment), `cache.sealedSize`, `cache.sealedBytes`, `cache.existingClaim` (a
  ReadWriteMany PVC shared by the release's pods; the first pod to seal a key wins) and
  `cache.resources`.

### Notes
- The cache is optional. A KEDA one-job pod has no cache container and builds per job, as
  do the Docker orchestrator and local modes; so does any job when the cache is empty, the
  cache container is not answering, or a copy is refused.
- An environment built with `dependencies.env` is cached for its workflow only, and is
  never stored when a secret it was given is found in its files.
- Terraform / OpenTofu versions outside the image are still downloaded per job.

## [0.23.0] - 2026-11-15

### Removed
- **The runner no longer installs a workflow's dependencies.** `requirements.txt` and
  `package.json` in the working directory are not installed any more (they used to run
  `pip install -r requirements.txt` and `npm install --production` before the first step,
  and again after an approval). The "Install Python dependencies" / "Install Node.js
  dependencies" steps are gone from the plan. A workflow installs what it needs in a step:
  `uv venv && uv pip install -r requirements.txt`, `npm ci`. When one of those files is
  there and no step mentions it, "Set up job" prints a line saying so.

### Added
- **uv in the image**, with Python 3.13 and 3.14 beside the base image's 3.12, all on
  `PATH`. `uv venv --python 3.13` uses the image's interpreter without a download; any
  other version is downloaded by uv when a step asks for it.
- **Steps can install tools without root.** A step's `PATH` starts with `$HOME/.local/bin`
  and `$HOME/.npm-global/bin`, npm's global prefix is `$HOME/.npm-global`, and
  `UV_LINK_MODE=copy`. `uv tool install`, `uv pip install`, `npm install -g` and installers
  that take a user prefix work on the read-only image; what they install is gone after the
  job, like everything else in the home directory.
- **Module environments are built with uv** (`module_env.py`). A Python module's
  `runtime.version` no longer has to match a Python in the image: uv installs it into the
  module's environment. `dependencies.file` is installed with `uv pip install` (Node:
  `npm ci`, as before).
- **`setup` in module.yaml.** A bash script run once, after the dependency install, when the
  environment is built: in the module's directory, with the environment active. What it
  installs into the environment (`$BENTRA_ENV_DIR/bin`, the virtual environment's `bin`) is
  on the action's `PATH`. Bash and binary modules can have one.
- **`dependencies.env` in module.yaml.** The names of the run's variables and secrets the
  build receives (a private package index, a token). The build gets nothing else from the
  run: its environment is an allowlist plus those names, with its own home and temp
  directories that are deleted afterwards. If a secret it was given is found in the
  environment's files, the build fails and the environment is discarded. Actions never
  receive these variables.
- **Environment fingerprints.** An environment is identified by the package digest, the
  runtime, the platform, the runner version, `BENTRA_CACHE_EPOCH` and its scope: every
  workflow on the runner for a module without `dependencies.env`, one workflow for a module
  with it. It is ready once its `metadata.json` (names only, never values) is written; a
  failed build leaves nothing. In a claimer/executor pod environments are still built per
  job (the workspace is wiped); the build is what changed, not yet where it is kept.

### Changed
- Job directories are created under `BENTRA_WORKSPACE_DIR` (the chart sets `/workspace`),
  not the temp directory, so a step's `.venv` or `node_modules` uses the workspace volume.
- The Terraform and OpenTofu versions shipped in the image are usable in a claimer/executor
  pod again: they are linked into the job's tfenv / tofuenv directories at the start of each
  job instead of being downloaded every time (`image_tools.py`).
- A step whose `tools:` version can't be installed or selected now fails; it used to run
  with whatever version was active. A version counts as installed only on an exact match.
- tfenv and tofuenv are pinned (v3.2.2, v1.0.7).
- Module build output reaches the run's log line by line, not as the last 200 lines after
  the install ends.

### Fixed
- A bash module that declared `dependencies.file` ran `npm ci`.

## [0.22.0] - 2026-11-14

### Changed
- **Objects and nested lists reach a step as JSON.** An input or form answer that is an
  object, or a list holding objects or lists, is exported to its environment variable as
  compact JSON text (`{"region":"eu","replicas":2}`). Before, an object was exported as an
  empty string. A list of plain values is still comma-joined (booleans as `true` / `false`),
  and an object of only booleans still exports its true keys. `bento_inputs.json` is
  unchanged: it always holds the typed value. Used by JSON inputs on a job run.

## [0.21.0] - 2026-11-14

### Added
- **Approval steps.** A step with `approval: true` or `approval: {message: ...}` (and a true
  `if:`) stops the run: the runner completes with `status: "paused"` and
  `paused: {step_index, step_name, message}`, closes the log stream with `paused`, and lets go
  of the run. `${{ }}` in the message is filled in from step outputs, inputs and variables.
  Once approved, Bentra queues the run again and the claimed job carries
  `resume: {step_index, steps: [{index, status, outputs, continue_on_error}]}`: the runner
  takes the earlier steps' results and outputs from it (no events for them), treats the
  approval as given, and continues at that step. The workspace is new, so files written
  before the pause are gone. No approval is asked once a step has failed. Needs Bentra with
  approval steps.

## [0.20.0] - 2026-11-14

### Added
- **Failure handlers.** After a step fails (without `continue_on_error`) the run no longer
  stops at once: later steps are skipped unless their `if:` asks about the failure, and the
  run is still reported failed. A condition asks about a failure when it uses `failure()` or
  `always()`, or compares a step's `outcome` or `conclusion` to `'failure'`
  (`if: steps.apply.outcome == 'failure'`). `success()` is also available. Steps that are
  not reached get no events; Bentra marks them skipped when the run completes. The decision
  of a `failure()` step names the step that failed. A timeout still ends the run at once, and
  a failing handler does not stop the handlers after it.

### Changed
- A failed step with `continue_on_error` does not count as a failure for `failure()`: the
  run carries on as before and `steps.<id>.outcome` reads `failure`.

## [0.19.1] - 2026-11-13

### Fixed
- The image build reused a cached OS package layer, so `apt-get upgrade` missed fixes
  released after the layer was first built and the publish scan failed (0.19.0 was never
  published). The layer is now rebuilt at least once a day.

## [0.19.0] - 2026-11-13

### Added
- **`if:` on steps**, GitHub Actions syntax: a step runs only when its condition is true.
  `==  !=  <  <=  >  >=  &&  ||  !`, `'text'`, numbers, `true`/`false`/`null`,
  `inputs.<field>`, `vars.<NAME>`, `steps.<id>.outputs.<name>`, `steps.<id>.outcome` /
  `.conclusion`, `contains()`, `startsWith()`, `endsWith()`; `${{ }}` is optional. Stricter
  than GitHub: the result must be true or false, values are never converted (`'3' == 3` is
  false), text compares case-sensitively, `<` `>` need numbers. A reference with no value is
  `null`. Secret variables and password fields are refused.
  Every `if:` is checked when the run starts: a syntax error, a reference to a step that is
  not earlier, or a duplicate step `id` fails "Set up job" before any step runs. A condition
  that cannot be decided fails its step. A skipped step is reported `skipped` with its
  `decision` (`{expression, result, values}`, masked) on `step_end`; a step that ran carries
  the decision too.
- **Outputs for bash steps**: a step writes to `$BENTRA_OUTPUT_FILE`, either one JSON object
  or `name=value` lines (a value keeps its type when it reads as JSON). With an `id`, later
  steps read them as `steps.<id>.outputs.<name>` in `if:`, in a module step's inputs and in
  `$BENTRA_STEP_OUTPUTS`. Reported on `step_end.outputs`, masked. A file that can't be read
  fails the step.

### Changed
- `$BENTRA_STEP_OUTPUTS` is set for every bash step, not only in workflows with module steps.
- A workflow whose steps were all skipped by their conditions succeeds.

## [0.18.1] - 2026-11-13

### Fixed
- A module step's `auth` masks only the fields the module marks secret (from the pinned
  package's module.yaml: `token`, `password`, `key`, `client_secret`, or a custom field with
  `secret: true`). 0.18.0 masked every auth value, and since masking covers the whole job, a
  plain value such as a warehouse name showed as `***` in every log line and output of the
  run. A method the manifest doesn't declare still masks every value.

## [0.18.0] - 2026-11-12

### Changed
- **Breaking:** module connections are gone. A module step passes its credentials in
  `module.auth` (`type` plus that method's fields, from `${{ vars.NAME }}` or
  `${{ inputs.field }}`); the runner resolves them against the run's own variables and
  inputs, masks every value, and writes them to `$BENTRA_AUTH_FILE` (mode 0600, removed when
  the action exits). `BENTRA_CONNECTION_FILE` and the `runs/<job>/connections/<name>/`
  fetch are removed. Needs Bento with module auth (its `RUNNER_MIN_VERSION` is 0.18.0).

## [0.17.1] - 2026-11-11

### Fixed
- `helm upgrade --reuse-values` from a chart before 0.17 failed ("nil pointer evaluating
  interface {}.uid"): the pod template now defaults `claimer.uid`, `claimer.resources`,
  `executor.uid` and the new `workspace` sizes itself.
- A refused snapshot request reports Bentra's reason (e.g. a version that predates
  snapshot encryption), not just the HTTP status.
- The claimer no longer logs that the snapshot cache is off (it never downloads one).

## [0.17.0] - 2026-11-11

### Security
- The runner token never reaches a workflow step (Bentra audit H2). The Helm chart runs two
  containers per pod: a **claimer** (`--claimer`) that holds the token, claims jobs and
  heartbeats them, and an **executor** (`--executor`, uid 1001, no token, read-only root
  filesystem) that runs each job with its attempt token only. After every job the
  executor's PID-1 supervisor kills every leftover process and wipes `/workspace`, `/tmp`
  and the home directory before the claimer may claim again (`runners/handoff.py`).
- The Docker orchestrator no longer passes the runner token to worker containers; it
  heartbeats their jobs itself.
- Pods no longer mount a Kubernetes service account token; workflows that ran in-cluster
  `kubectl` with the runner's service account need their own credentials now.
- The executor's supervisor is not dumpable (a step can't ptrace it or read its memory or
  fds, whatever `ptrace_scope` is), reaps orphaned processes during a job, and fails closed:
  if leftovers survive the kill or the wipe (`/workspace`, `/tmp`, home, `/dev/shm`, its
  state), it exits instead of taking another job. The claimer reads the executor's state
  files without following links or blocking, and gives up on an executor that never starts
  or dies mid-job; one-job pods have `activeDeadlineSeconds`.
- The raw single-container manifests (`runners/kubernetes_deployment/deployment.yaml`,
  `scaledjob.yaml`) are removed; runners deploy only with the Helm chart.

### Changed
- Chart: `claimer.uid`, `claimer.resources`, `executor.uid`; `resources` are the
  executor's. `workspace.existingClaim` now backs the snapshot cache (`/cache`), not the
  job workspace, which is wiped after every job; new `workspace.tmpSize`, `homeSize`,
  `cacheSize`.
- Module packages and Terraform/OpenTofu versions are installed per job (they live in the
  wiped directories). Snapshot archives stay cached.
- Needs Bentra with attempt-token authentication on job endpoints (`RUNNER_MIN_VERSION`
  0.17.0).

## [0.16.0] - 2026-11-11

### Security
- Every call about a job (log stream, completion, secrets, snapshot, modules, connections,
  datasets, connector token, heartbeat) sends the claim's `attempt_token` as
  `X-Attempt-Token`. Bentra serves an attempt only to the runner that claimed it, so a pool
  token alone no longer reaches another runner's or a finished job's secrets. Needs Bentra
  with `RUNNER_MIN_VERSION` 0.16.0; older runners get 426 there.

### Fixed
- Upgrading with `helm upgrade --reuse-values` (the documented upgrade) from a release before
  0.14 left `BENTRA_SNAPSHOT_CACHE_BYTES` empty, and the runner exited at start. The chart now
  falls back to the default size and the runner treats an empty value as unset.

## [0.15.0] - 2026-11-11

### Security
- Form answers and runtime variables become step env vars only under a plain identifier that
  no shell, loader, interpreter, package manager or the runner reads. A submitter could
  previously send `bash_env`, `ld_preload`, `pythonpath` or `pip_index_url` and run code in
  every step. Refused inputs stay in `bento_inputs.json`; the step log lists them.
- `bento.env` single-quotes every value (`$()` and backticks in an answer used to run when a
  step sourced it), and it and `bento_inputs.json` are written mode 0600.

## [0.14.1] - 2026-11-10

The first published 0.14 release: 0.14.0 failed its tests on Linux and was never published.

### Fixed
- A module action's environment keeps `LD_LIBRARY_PATH`, so a Python or Node installed
  outside the system paths can still start.

### Added
- Module steps: a workflow step with `module: {name, version, action, connection, inputs}`
  runs one action of a published Bentra module. Before any step runs, a "Prepare modules"
  step asks Bentra about every package the workflow version pins (a revoked version stops the
  run there), downloads it, verifies its size and sha256, and checks its runtime is installed.
  Packages are cached by digest in `BENTRA_MODULE_CACHE` (default `/workspace/modules`) and
  re-hashed on every use; Python and Node dependencies are installed once per digest into
  their own directory, never into the runner's interpreter.
- Action contract (`module_contract` 1): one process per action, inputs, outputs, connection
  and context as JSON files named in `BENTRA_INPUT_FILE`, `BENTRA_OUTPUT_FILE`,
  `BENTRA_CONNECTION_FILE` and `BENTRA_CONTEXT_FILE`. The connection file is mode 0600 and
  removed when the action exits; an action's environment is an allowlist, not the runner's.
- `${{ steps.<id>.outputs.<name> }}`, `${{ inputs.<field> }}` and `${{ vars.<NAME> }}` in a
  module step's inputs. Bash steps read earlier module outputs from `$BENTRA_STEP_OUTPUTS`.
- The runner reports its platform and installed runtimes (`capabilities`) with each health
  report.
- The image ships Node.js 22 alongside Python.
- Repository snapshots are encrypted (AES-256-GCM, one key per version). The runner verifies
  the downloaded file's size and sha256, then decrypts it with the key and AAD Bentra returns
  from `runs/<job>/snapshot/` for the attempt it holds, and only then extracts. A wrong key,
  wrong AAD or tampered file stops the job before anything is written.
- Snapshot cache: verified archives are kept as downloaded (encrypted) in
  `BENTRA_SNAPSHOT_CACHE` (default `/workspace/snapshots`) and re-hashed on every use; least
  recently used ones are dropped past `BENTRA_SNAPSHOT_CACHE_BYTES` (default 1 GiB). A repeat
  of a version skips the download but still asks Bentra for the key.
- Chart: `workspace.existingClaim` mounts a ReadWriteMany PVC at `/workspace` instead of the
  emptyDir, so ScaledJob pods (one job each) share the snapshot and module caches;
  `workspace.snapshotCacheBytes` sets the cache cap.

### Changed
- The image is built on `python:3.12-slim` (was 3.11). Workflows that `pip install` packages
  without 3.12 wheels need updating.
- A step that times out now stops every process it started (its whole process group), not
  only the shell.
- Helm chart: the runner container drops all Linux capabilities and disallows privilege
  escalation.

## [0.13.2] - 2026-11-09

The first published 0.13 release: 0.13.0 and 0.13.1 failed the image scan and were never
published.

### Security
- Both images (runner and orchestrator) upgrade their Debian packages at build time, picking
  up the zlib1g fix for CVE-2026-76844 and CVE-2026-85091 that the `python:3.11-slim` base
  image doesn't carry yet.

## [0.13.1] - 2026-11-09

Never published: the orchestrator image still failed the scan. Use 0.13.2.

## [0.13.0] - 2026-11-09

Never published (image scan failed); use 0.13.1. Needs a Bentra control plane with working
directories; Bentra requires 0.13.0 and answers older runners with 426.

### Changed
- Steps start in the version's working directory (`source.working_directory` in the job
  payload) instead of the workspace root. A repository snapshot holds the whole repository, so
  a step reaches other folders with relative paths (`../tools/build.sh`). `bento.env`,
  `bento_inputs.json`, the variables file and the `requirements.txt` / `package.json` install
  are all in the working directory too.
- The workflow file is the one Bentra found in the working directory (`workflow.yml`,
  `workflow.yaml`, `WORKFLOW.yml` or `WORKFLOW.yaml`), still sent as `workflow_file_path`.
  Without one the runner reads `workflow.yml`; `.bento/workflow/workflow.yml` is gone.
- A job whose working directory is missing from its files, or resolves outside the workspace,
  fails before any step runs.

## [0.12.0] - 2026-11-09

Never published on its own: these changes ship in 0.13.0.

### Changed
- Repository workflows no longer clone. Each job runs one published version: the runner asks
  Bentra for the snapshot's download URL (`GET /api/v1/runner/runs/<job>/snapshot/`), refuses
  more bytes than announced or a sha256 mismatch, and extracts the archive only if every entry
  is a regular file or folder at a plain relative path. The runner token is sent only to Bentra's
  own host. Bentra-stored workflows still get their files inline.
- The completion no longer carries `commit_sha`; Bentra records the commit from the version.

### Removed
- Cloning and GitPython; the `repo` block of the job payload is gone.

### Security
- `load_workflow` refuses a workflow file path outside the workspace.

## [0.11.1] - 2026-11-03

First published release of the 0.11 line. `v0.11.0` was tagged on the wrong commit and
never published.

## [0.11.0] - 2026-10-30 (not published)

### Added
- `github_workflow_dispatch` step: triggers a GitHub Actions workflow with the REST API, waits for
  the run, and passes only when it concludes `success`. Keys: `repo`, `workflow`, `ref`, optional
  `inputs` (`bentra.form_payload` for the whole form as one JSON input `bentra_form_payload`, or a
  list of form field ids sent as same-name inputs), `wait` (default true) and `timeout_minutes`.
  - Uses the workflow's own GitHub connector, with a token narrowed to the target repo.
  - Reports a "GitHub run" check with the run link as soon as GitHub returns it, and a final
    passed/failed check with the conclusion.
  - A dispatch is retried only when the request never reached GitHub or was rate-limited; a read
    timeout or 5xx fails the step instead of risking a duplicate run.
  - On timeout the GitHub run is cancelled (best effort).
  - Invalid steps fail the run at plan time, before any step executes.

### Security
- Password form fields (the job's `secret_fields`) are masked in logs and never sent to GitHub.
- `step_check` messages and details are masked like log lines.

### Runner compatibility
- Needs a Bentra build with the `github_dispatch` step kind, `secret_fields` in the job payload
  and `repo=` on the connector token endpoint. That Bento also rejects the step plan of an older
  runner when a step has no `run` command, so a `github_workflow_dispatch` step fails the run
  there instead of being skipped.

## [0.10.4] - 2026-10-28

### Security
- The runner refuses to clone when the job's repository URL isn't http(s), or contains `$`,
  backticks, backslashes or whitespace, or when the branch/tag is empty, starts with `-`, or
  contains whitespace or control characters. It records a `git_clone_rejected` audit event.
  This adds a second layer on top of GitPython's own option guards.
- The Docker-mode orchestrator image moves to `requests` 2.33.0 (from 2.31.0, which had three
  known advisories) and upgrades pip, setuptools and wheel. CI now builds it, and Publish
  scans it with the same Trivy gate as the worker image.
- Dependabot config for pip, the Dockerfiles and GitHub Actions. The 41 open GitPython and
  requests alerts came from the repository's first commit (GitPython 3.1.40, requests 2.31.0).
  The image has shipped GitPython 3.2.1 and requests 2.33.0 since 0.10.x.

## [0.10.3] - 2026-10-27

0.10.2 was tagged but never published (its image scan stopped on the msgpack finding below).

### Security
- CVE-2026-114613 (msgpack 1.1.2, HIGH) is in `.trivyignore`: it is the copy vendored inside pip,
  and the latest pip (26.2.2) still ships it. pip only uses it for its own local HTTP cache.
- `requests` 2.33.0 and `GitPython` 3.2.1 (known CVEs in the previous pins); pip, setuptools
  and wheel are upgraded in the image.
- Published images are scanned with Trivy before push (fixable HIGH/CRITICAL fail the release;
  the bundled Terraform/OpenTofu/kubectl binaries are reported, not blocking), carry an SBOM and
  provenance, and are signed with keyless cosign.

### Runner compatibility
- Bento now refuses runners below its minimum version (426 Upgrade Required, with the minimum
  and latest versions in the response) and marks older-than-latest runners as Outdated.

## [0.10.1] - 2026-10-22

### Fixed
- **Secrets no longer reach the runner's own log.** 0.10.0 masked what it sent to Bentra,
  but step output, exceptions and audit records went to the pod log unmasked. A logging
  filter now masks the job's secret values (and its clone token) in every console record.
- **Graceful shutdown.** On SIGTERM (rolling update, scale-down, node drain) the runner stops
  claiming jobs, finishes the one in progress (including one its last poll claimed) and
  exits 0, instead of claiming new work until it was killed mid-run. The orchestrator starts
  every claimed job and waits for its workers.
- The Helm chart sets `terminationGracePeriodSeconds` (default
  `config.executionTimeout + config.stepTimeout + 300`, override with
  `terminationGracePeriodSeconds`).

## [0.10.0] - 2026-10-22

### Added
- **Secret values are masked.** Values Bentra marks as secret are replaced with `***` in
  streamed log lines and in the completion's `steps[]` and `error`. Values shorter than 4
  characters aren't masked; each line of a multi-line secret is. Bentra masks again on
  ingestion.
- **JSON variables.** A variable marked "Treat as JSON" (a list, object, number, bool or null)
  reaches the step env as compact one-line JSON, and every variable is written to
  `bento_variables.json` (owner-only, path in `BENTRA_VARIABLES`) with JSON ones as real
  values. A JSON variable that doesn't parse fails setup.
- **Job runtime variables reach steps.** `runtime_variables` from a job trigger are now
  exported like form values (env vars and `bento_inputs.json`); `form_data` wins on a clash.

### Fixed
- **Setup calls retry.** The VCS token, secrets, `stream_start` and step-plan calls retry
  connection errors and 5xx with backoff (1+2+4s, `SETUP_ATTEMPTS`), so one transient 500
  no longer fails the run.
- **Timestamps are UTC.** Step and run `started_at` / `completed_at` carry a UTC offset.
- GitPython 3.1.60 (PYSEC-2024-4, PYSEC-2026-3984).
- Runner startup/health reliability: `worker.py` (continuous mode) and `orchestrator.py`
  no longer retry control-plane poll failures forever with no terminal failure state. A
  new `control_plane_health.ConnectivityTracker` classifies each failure as fatal
  (4xx — a client/protocol error retrying won't fix, e.g. the `instance_id` validation
  error behind the `Unexpected status 400` loop) or transient (network errors, 5xx). Before
  the first successful poll, either kind exits non-zero after 3 attempts (~35s) — "fail on
  start" instead of "start successfully and log forever." After a successful poll, fatal
  failures still exit fast (3 consecutive) while transient failures get up to 30 minutes of
  retries before giving up. Every non-2xx response now logs its response body, not just the
  status code. The Helm chart's `/ready` probe (previously hardcoded to always report ready)
  now reflects real connectivity state.

### Removed
- `runner.wsUrl` / `BENTRA_WS_URL` in the Helm chart: runners only long-poll over HTTPS.

## [0.9.1] - 2026-10-11

### Fixed
- **Run completion is retried.** A completion lost to a network error or a 5xx (a Bentra
  deploy or reload) left the run stuck `running`. The runner now retries up to 5 times with
  backoff (2+4+8+16s); a 4xx is final. Bentra's completion endpoint is idempotent per attempt.

## [0.9.0] - 2026-10-03

### Added
- **Commit SHA on completion.** After cloning a VCS workflow the runner reads the checked-out
  `HEAD` and sends it as `commit_sha` in the completion payload (`""` for Bento-managed local
  sources or when it cannot be read). Bentra uses it to attribute each attempt to the exact
  code that ran, which drives per-version success rates. Older Bentra builds ignore the field.

### Fixed
- **Tag-tracking workflows now run the tag.** The runner always cloned `repo.branch`, so a
  workflow pinned to a tag silently ran the branch head. It now clones `repo.tag` when
  `tracking_mode` is `tag` (falling back to the branch if no tag is set).

## [0.8.0] - 2026-09-27

### Removed
- **Process jobs.** Bentra retired processes in favour of job workflows (job datasets plan,
  Phase 6). `process_worker.py` is gone, along with the `kind == "process"` dispatch, the
  `/processes/runs/<id>/secrets/` route in `SecretsClient` and the `kind` parameter on the
  connector-token request (Bentra now scopes it by `job_id` alone). Every job is a workflow
  attempt (`kind: "run"`).
- Deploy together with a Bentra build that has processes removed; older Bentra builds keep
  working with 0.8.0 as long as they never dispatch a process job.

## [0.7.0] - 2026-09-27

### Added
- **Job datasets.** A job can publish tables for Bentra forms and other jobs to read.
  Declare them in `workflow.yml`:
  ```yaml
  outputs:
    datasets:
      teams:
        columns: [slug, display_name, region]
        max_rows: 500
  ```
  - The declarations travel with `steps_planned` (`outputs`), and Bentra vetoes an invalid one.
  - Steps write `$BENTRA_DATASETS/<name>.json` (a JSON array of objects). The variable is set
    after secrets, so a secret can't redirect it.
  - After every workflow step succeeds, a **"Publish datasets"** step (`kind: outputs`) uploads
    each declared file to `POST /api/v1/runner/runs/<job_id>/datasets/<name>/`. Uploads retry
    network errors and 5xx up to 3 times; 4xx is final.
  - A missing file, invalid JSON, a non-array, more than 1 MB across the run, or a rejected upload
    fails the step and the run. Undeclared files are ignored.
  - Nothing is uploaded when a step fails.
- **Dataset inputs.** A job can read other jobs' datasets:
  ```yaml
  inputs:
    datasets:
      - job: sync-teams
        dataset: teams
  ```
  - The inputs are sent with `steps_planned`, and Bentra vetoes the plan unless each one is a
    published dataset this workflow has a read grant on.
  - During "Set up job", after secrets, the runner downloads each from
    `GET /api/v1/runner/runs/<job_id>/inputs/<job>/<dataset>/` and writes the rows to
    `$BENTRA_INPUTS/<job>/<dataset>.json`. Like `BENTRA_DATASETS`, the variable is set after
    secrets.
  - A refused or failed download fails setup, so no step runs.

### Compatibility
- Needs a Bentra control plane with job datasets (the `datasets` app). Workflows that declare no
  `outputs` behave exactly as on 0.6.0, so this release is safe to roll out before any workflow
  uses datasets.

## [0.6.0] - 2026-09-27

### Changed (breaking — deploy together with the matching Bentra control plane)
- Bentra renamed Deployments to **Runs** (one submission/trigger) and their executions to
  **Attempts**. The wire protocol follows, with no compatibility window:
  - job payload and completion body: `deployment_id` → `run_id` (the Run); `job_id` still
    identifies the Attempt being executed;
  - job kind: `"deployment"` → `"run"` (`"process"` unchanged);
  - `GET /api/v1/runner/connectors/{id}/token/`: query params are now `job_id` (was
    `run_id`, which always carried the held job id) and `kind=run|process`;
  - structured logs carry `run_id` instead of `deployment_id`; the health report's `job_id`
    is now the job id for workflow jobs too.
- A 0.5.x runner against a renamed control plane (or the reverse) will run jobs but report
  completion without the run id and request connector tokens with the old parameter name,
  so upgrade both sides in the same window, with no run queued or running.

## [0.5.0] - 2026-09-19

### Added
- Step lifecycle reporting. The runner now tells Bentra what it is about to do and
  how it is going, so the run page can show a live step pipeline:
  - `step_start` for a synthetic **"Set up job"** step (index 0) as soon as the job
    is picked up, covering credentials, clone / local source, YAML parse, tool
    setup and the run-secrets fetch;
  - `steps_planned` with the full plan (setup, dependency installs, one entry per
    `workflow.yml` step with its `run:` command) right after the YAML is parsed;
  - `step_start` / `step_end` (status, exit code, timestamps, tool versions)
    around every step, and `step_index` on every streamed log line.
- **Plan acknowledgement.** The `steps_planned` response is Bentra's proceed/veto
  signal: `200 {"proceed": true}` continues, anything else (or `proceed: false`)
  fails the run with the reason before any step executes.
- **Checks.** A step can report an annotation by printing
  `::bentra-check status=<passed|failed|warning|info>,name=<name>[,key=value…]::<message>`
  on stdout (escape `,` as `%2C` and `::` as `%3A%3A` inside values). Checks are
  forwarded as `step_check` events and included in the completion payload. A
  `status=failed` check fails the step even when the command exits 0.
- Per-step `continue_on_error: true` in `workflow.yml`: the step is still reported
  failed and the run result is failed, but later steps keep running.
- Bento-managed (local) workflows: the `source.files` block in the job payload is
  now materialized into the workspace instead of being ignored. Paths that escape
  the workspace are rejected.

### Changed (breaking)
- **Strict shell.** Steps run under `bash --noprofile --norc -eo pipefail` instead of
  `bash -c`, so any failing command — including inside a pipeline — fails the step.
  Scripts that relied on lenient bash (e.g. `grep` returning 1 on no match) must
  handle that explicitly (`|| true`).
- Run secrets are fetched during "Set up job", before dependency installs (they
  used to be fetched after). Secret-fetch failures therefore stop the run before
  `pip`/`npm` run.
- **Requires a Bentra control plane that accepts the step messages** on
  `POST /api/v1/runner/runs/<id>/logs/`.
- `LogPublisher` moved to `runners/log_publisher.py`; events and lines share one
  ordered queue.

## [0.4.0] - 2026-09-19

### Changed (breaking)
- Runners no longer contact OpenBao. Variable collections and workflow/process
  variables are resolved by the Bentra control plane and fetched per run via
  `GET /api/v1/runner/runs/<job_id>/secrets/` (and
  `/processes/runs/<run_id>/secrets/`), scoped to a RUNNING run held by the
  runner's pool. **Requires a Bentra control plane that serves these endpoints.**
- VCS connector token requests now carry `?run_id=&kind=` so Bentra can scope
  the token to the run being executed.
- Chart: `openbao.*` values are deprecated and ignored; `OPENBAO_*` env vars are
  no longer rendered into the ConfigMap. Default `image.tag` is now `0.4.0`.

### Security
- Runner credentials (`BENTRA_RUNNER_TOKEN`) and any `OPENBAO_*`/`BAO_*`/`VAULT_*`
  variables are stripped from the environment passed to user-authored workflow
  steps and process entrypoints. Previously every step inherited the runner token.

### Fixed
- Collection secrets were flattened into an env var literally named `VALUE`;
  non-secret collection variables never reached the runner; a collection with only
  non-secret variables failed the job. All fixed by server-side resolution.
- `process_worker.py` was missing from the Docker image and `install.sh`, so
  process jobs failed to import.
- Runner-level failure reasons (secret fetch, tool setup, etc.) are now always
  published to the run log, not only when no step had run yet.

### Removed
- `runners/openbao_auth.py` and the `hvac` dependency.

## [0.3.2] - 2026-09-16

### Fixed
- Worker ignored `repo.workflow_file_path` from the Bento job payload and always
  looked for `.bento/WORKFLOW/workflow.yml` (wrong case), so every VCS-backed run
  failed with "Failed to load or parse workflow YAML file" on a case-sensitive
  filesystem. Now reads the nested path, falls back to the legacy top-level key,
  and defaults to the canonical `.bento/workflow/workflow.yml`.
- Failures before the first step (credentials, clone, YAML load, tool setup) are
  now published to the run log stream so the Bento UI no longer shows an empty
  log for an instantly-failed run.
- Chart's default `image.tag` was still pinned to `0.1.0`, which predates
  the `/api/v1/runner/health/` endpoint fix (shipped in 0.2.0+). Any
  install/upgrade that didn't explicitly override `image.tag` silently
  pulled the broken pre-fix image and never reported healthy. Bumped the
  default to `0.3.1`.

## [0.3.1] - 2026-07-19

Re-cut of 0.3.0 — the original v0.3.0 tag's CI runs got stuck queued behind a GitHub Actions
self-hosted runner service disruption and were cancelled before ever building/publishing;
no 0.3.0 artifacts were ever published. Same content, new tag.

## [0.3.0] - 2026-07-19

### Added
- Lease-based runner health via Redis TTLs — presence heartbeat replaces the old
  polling-only health reporting so runners register and stay visible in the Bentra UI
- Docker orchestrator (`orchestrator.py`, `Dockerfile.orchestrator`) — lightweight container
  that polls the Bentra API and spawns a fresh ephemeral worker container per job
- `BENTRA_PREFETCHED_JOB` env var support in `worker.py` — allows the orchestrator to pass
  a pre-claimed job directly to a worker container, bypassing the polling step
- `docker-compose.yml` for local Docker-based runner setup
- Configurable concurrency via `BENTRA_MAX_REPLICAS` (default: 5, hard cap: 10)
- Internal job queue in orchestrator buffers jobs when all worker slots are occupied
- Worker containers automatically join a shared Docker network and are labelled
  `bentra.managed=orchestrator` for easy `docker ps` filtering
- Worker containers are auto-removed by Docker on exit (`--rm`)
- Generalized VCS clone-auth to support GitLab (and future connector types), not just GitHub
- ANSI startup banner with BENTRA logo and bento box art
- `dev-deploy.sh` local dev deploy script with configurable `CONTROL_PLANE` and TLS verify
  override

### Fixed
- Corrected default `CONTROL_PLANE` for local dev (previously resolved to the wrong host
  when the Kind cluster runs on a separate machine from the control plane)
- CI/publish workflow hadolint invocation and image tag fixes

## [0.1.0] - TBD

### Added
- Initial release of bentra-runner image
- Multi-arch build support (linux/amd64, linux/arm64)
- Helm chart for Kubernetes deployment via KEDA ScaledJob
- Version reporting in job completion payload
- Continuous mode (`--continuous`) with health server (`:8080/health`, `:8080/ready`)
- Ephemeral mode (default) with structured exit codes (0/1/2/3)
- Real-time log streaming to Bentra API
- OpenBao/Vault integration for secret injection
- VCS credentials RPC for GitHub repository cloning
- ANSI startup banner
