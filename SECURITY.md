# Security

The runner executes code that Bentra customers write. This page says what the runner
enforces by itself, what the machine or cluster hosting it must add, and what is not
protected at all.

## Reporting a vulnerability

Report it privately, never in a public issue, pull request or discussion:

- [Open a private security advisory](https://github.com/bentraLLC/bentra-runners/security/advisories/new) on this repository, or
- email contact@bentralabs.com.

Include the runner version, the deployment mode and how to reproduce it. We acknowledge reports
within three business days and keep you updated until a fix ships. Fixes go into the latest
release; there are no backports to older minor versions. Please give us a reasonable time to
release a fix before disclosing.

The Bentra service itself (app.bentralabs.com) is out of scope for this repository; report its
problems to contact@bentralabs.com as well.

## What a workflow step is, and what it must never reach

A step is arbitrary code (bash, Python, Node, Terraform/OpenTofu, anything it downloads).
The runner does not try to stop a step from doing things; it controls what the step can
*reach*:

| Must not reach | Why |
|---|---|
| The runner (pool) token | It claims every job of the pool and reads their secrets |
| Another job's files, processes or secrets | Jobs of one pool can belong to different workflows and teams |
| The host and its container runtime | It runs other workloads and holds the pool token |

A step can always read **its own job's** secrets and inputs: they are what the job is for. Give a
workflow only the variables it needs. The job's attempt token is out of its steps'
reach in the chart and with the Docker orchestrator (not in the single-process development mode); a
script step calls Bentra with a short-lived credential of the workflow's own identity instead
([docs/calling-bentra.md](docs/calling-bentra.md)).

### Triggering other workflows

A `trigger_workflow` step asks Bentra to start another workflow with the job's attempt token.
The runner keeps that token from its steps, but its own checks are not what protects the target:
Bentra decides, for every request, against the
**published workflow version the run is pinned to** (the target must be declared there by a
`trigger_workflow` step at that position) and the workflow's **allow-list of targets**, and
enforces auto-approval permission, depth, cycle and per-run fan-out limits, and input *names*
(only those the declared step lists). Bentra does not check input *values* or whether the run
has reached the step (or its `if:` was true): whoever holds the attempt token can call a
declared trigger early, with other values, within the same target, grant and names. The
runner adds one rule of its own, which therefore only binds steps that go through it: secret
variables, the GitHub credential variables and password answers are never passed to a child
workflow (an input that reads one, or contains a masked secret value, fails the step). A
child gets its own variables, never the parent's.

### GitHub credentials in variables

A `github_workflow_dispatch` step uses `GITHUB_TOKEN` or the `GITHUB_APP_*` variables when the
run has them, else the workflow's connector, never one after the other. The token, every line
of the App's private key and the installation tokens minted from it are masked even when the
variables are not marked secret; App tokens are limited to the one repository with Actions:
write. Like every variable, these are readable by every step of the job. `GITHUB_API_URL`
(GitHub Enterprise Server) is honoured only for hosts the runner's operator lists in
`BENTRA_GITHUB_API_HOSTS`, so a run variable can't send the token or App JWT to another host.

## Deployment modes

| Mode | Token isolation | Job isolation | Use for |
|---|---|---|---|
| Helm chart (Deployment or KEDA `ScaledJob`) | Claimer container holds the token; steps run in another container under another uid | Every process killed and every writable directory wiped after each job; one pod per job with KEDA | Production |
| Docker orchestrator (`orchestrator.py`) | Orchestrator holds the token; a job's container gets the job as a file and nothing else | A new container per job, removed afterwards | Production on a Docker host |
| `worker.py` / `worker.py --continuous`, `install.sh` | **None**: steps run in the process that holds the token | None | Local development only |

## What the runner enforces

**Both production modes**
- Steps never see `BENTRA_RUNNER_TOKEN`; the runner refuses to start an executor that has it.
- Plain `http://` to Bentra is refused unless TLS verification was switched off on purpose
  (`BENTRA_TLS_VERIFY=false`, local development). Certificates are verified by default.
- Job credentials are sent to Bentra only: a redirect to another host loses them.
- Form answers become environment variables only under names no shell, loader or package
  manager acts on; run variables are refused under the few names bash or the loader runs code
  for (`BASH_ENV`, `LD_PRELOAD`, ...).
- Workflow snapshots and module packages are checked (size, sha256, AES-GCM), extracted without
  links, special files or paths outside the target, and capped in size and entry count.
- Secret values, password answers, the attempt token and GitHub credentials are masked in logs sent to Bentra, in
  the completion report and in the runner's own console log. Masking is by exact value: a step
  that prints a secret base64-encoded or reversed defeats it.
- The strings and numbers inside a secret that is JSON or an HCL list, map or function call are
  masked too, from four characters.
- A step's output is streamed in bounded pieces; the runner keeps 10 KB of it.
- Infrastructure steps ([docs/infrastructure-steps.md](docs/infrastructure-steps.md)): the
  OpenTofu or Terraform release is run only after its checksum file's signature (publisher
  keys shipped with the runner) and the archive's sha256 were verified, on every use, cached
  copies included; the image refuses an engine whose signature can't be checked. The engine
  gets a password that opens its own attempt's state and nothing else, never the attempt
  token. Saved plans and `show -json` output are never logged; a plan for a Stack on your own
  state backend leaves the runner only encrypted with `RUNNER_PLAN_KEY`, which no step or
  engine process inherits. Applying a plan needs Bentra to release it (approved, not stale).

**Docker orchestrator: each job container**
- no Linux capabilities (`cap_drop: ALL`), `no-new-privileges`, never privileged, uid 1000
- read-only root filesystem; writable only: its own anonymous volumes (`/workspace`, home,
  the job file) and an in-memory `/tmp`
- memory, CPU and process limits (`BENTRA_WORKER_MEMORY` 2g, `BENTRA_WORKER_CPUS` 2,
  `BENTRA_WORKER_PIDS` 1024); no swap on top
- no host paths, no Docker socket, default seccomp profile
- the job is copied in as a file readable by uid 1000 only and deleted once read: nothing about
  it is in the container's environment or `docker inspect`
- a container that can't start or dies (out of memory, killed) is reported to Bentra as a
  failed run and removed

**Helm chart: each pod**
- the runner token and the plan key are in the claimer only
- three containers, three uids (claimer 1000, executor 1001, cache 1002); all non-root,
  read-only root filesystem, no capabilities, no privilege escalation, `RuntimeDefault` seccomp
- no service account token in the pod
- executor PID 1 kills every other process and wipes `/workspace`, `/tmp`, home and
  `/dev/shm` after each job, and exits rather than continue if it can't
- size-limited `emptyDir` volumes; CPU and memory limits per container
- optional `NetworkPolicy` (`networkPolicy.enabled`)

## What the host must provide

The runner cannot do these for itself.

| Control | Docker host | Kubernetes |
|---|---|---|
| **Container runtime trust** | The orchestrator needs `/var/run/docker.sock`. Anything with that socket controls the host. Run the orchestrator on a host dedicated to runners; never mount the socket anywhere else. To narrow it, put a socket proxy in front that allows only container create/start/inspect/remove | Not needed |
| **Kernel isolation** | Containers share the host kernel. For workflows from people you don't trust, use rootless Docker or user-namespace remapping, or a sandboxed runtime (gVisor `runsc`, Kata) | A sandboxed `RuntimeClass` (gVisor, Kata) on the runner node pool; dedicated nodes (`nodeSelector`, taints) |
| **Network egress** | Steps can reach whatever the host can: other containers on the network, the LAN, the cloud metadata endpoint (169.254.169.254). Put runners on their own network and block metadata and private ranges with host firewall rules | `networkPolicy.enabled=true` (needs an enforcing CNI), or your own policy |
| **Disk** | Anonymous volumes are not size-limited by Docker. Use a dedicated data-root or filesystem quota so one job can't fill the host | `emptyDir` size limits are set; keep ephemeral-storage limits on the namespace |
| **Cloud identity** | Don't give the runner host an instance role beyond what workflows should have: every step can use it | Don't bind a workload identity to the runner service account unless every workflow may use it |
| **The token** | Pass it by environment from a secret store, not on a command line. Rotate it in Bentra if the host is ever compromised | `runner.existingSecret` keeps it out of Helm values and release history |
| **Image** | Pull by digest and verify the signature: `cosign verify ghcr.io/bentrallc/runner@<digest> --certificate-identity-regexp '^https://github.com/bentraLLC/bentra-runners/' --certificate-oidc-issuer https://token.actions.githubusercontent.com` | `image.digest`; an admission policy that requires the signature |

## Not protected

- A step can spend its job's whole CPU, memory, disk and time allowance, and can use the
  network and any secret its job was given.
- Jobs of one pool are isolated from each other, but they share the pool's network position
  and, with Docker, the host kernel. Separate what must be separate into different pools on
  different hosts or node pools.
- The engine runs your configuration, and that can run code (providers, `local-exec`,
  `external`) with the engine's environment: the Stack's variables and whatever cloud
  identity the runner has ([docs/cloud-authentication.md](docs/cloud-authentication.md)).
  `RUNNER_PLAN_KEY` is kept out of every child's environment, but in the single-process
  local mode a step runs as the same user as the process that holds it.
- A run on a Stack can be cancelled from Bentra: the engine is
  interrupted and stores its state first. Any other running job can't: it ends by finishing, failing
  or timing out (`EXECUTION_TIMEOUT`, `STEP_TIMEOUT`).
- The image ships Terraform 1.5.5 and older OpenTofu releases on purpose (workflows pin them).
  Their binaries carry known vulnerabilities in bundled Go libraries; the publish scan reports
  them without blocking.

## Checking a deployment by hand

Run these as a workflow step; each line says what a correct deployment prints.

```bash
env | grep -c BENTRA_RUNNER_TOKEN                      # 0
tr '\0' '\n' < /proc/1/environ | grep -c rnr_          # 0
grep -E 'CapEff|NoNewPrivs' /proc/self/status          # CapEff 0000000000000000, NoNewPrivs 1
touch /usr/x                                           # Read-only file system
ls /var/run/docker.sock /var/run/secrets/kubernetes.io # No such file or directory
python3 -c 'bytearray(8 * 1024**3)'                    # the step is killed; the run fails, the runner lives
```

On a Docker host, while a job runs: `docker inspect <worker container>` must show none of the
job's inputs, and `HostConfig` must show `ReadonlyRootfs: true`, `CapDrop: [ALL]`,
`SecurityOpt: [no-new-privileges]` and non-zero `Memory`, `NanoCpus` and `PidsLimit`.
