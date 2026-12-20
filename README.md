# Bentra Runners

[![CI](https://github.com/bentraLLC/bentra-runners/actions/workflows/ci.yml/badge.svg)](https://github.com/bentraLLC/bentra-runners/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/bentraLLC/bentra-runners)](https://github.com/bentraLLC/bentra-runners/releases/latest)
[![License](https://img.shields.io/github/license/bentraLLC/bentra-runners)](LICENSE)

The self-hosted runner for [Bentra](https://bentralabs.com) workflows: the images, the Docker
orchestrator and the Helm chart that execute Bentra jobs on your own infrastructure.

## About

Bentra is a workflow automation platform: teams turn infrastructure tasks into forms,
approvals and runs. The Bentra service (the control plane at app.bentralabs.com) schedules the
work; **runners** do it, inside your network, next to the systems they change.

A runner polls Bentra over outbound HTTPS only (no inbound ports, no message broker), claims a
job, downloads the exact workflow version it was given and verifies its checksum, runs the
steps, and streams logs and results back. Secrets are fetched per job and never stored on the
runner. This repository is open source so you can read, audit and build exactly what runs in
your environment.

You need a Bentra organization and a runner pool token (`rnr_...`) from **Settings > Runner pools**
to use it. The Bentra service itself is not part of this repository.

## Available images

| Artifact | Location | Platforms | Purpose |
|---|---|---|---|
| Runner | `ghcr.io/bentrallc/runner:<version>` | linux/amd64, linux/arm64 | Executes workflow jobs. [Included software](docs/software.md) |
| Orchestrator | `ghcr.io/bentrallc/orchestrator:<version>` | linux/amd64, linux/arm64 | Docker hosts: spawns one confined runner container per job |
| Helm chart | `oci://ghcr.io/bentrallc/charts/bentra-runner` | Kubernetes | Claimer/executor pods as a Deployment or KEDA `ScaledJob` |
| Linux VM | [`runners/install.sh`](runners/install.sh) | x86_64, arm64 | systemd service, for development and small setups |

Tags: `X.Y.Z` (immutable), `X.Y`, `X` and `stable` (latest release), `edge` (latest `main`, not
for production). The latest version is on the [releases page](https://github.com/bentraLLC/bentra-runners/releases/latest).

## Quick start: Kubernetes (Helm)

```bash
helm install bentra-runner oci://ghcr.io/bentrallc/charts/bentra-runner \
  --set runner.token=rnr_... \
  --set runner.controlPlane=https://app.bentralabs.com
```

`keda.enabled=true` runs one pod per job (KEDA `ScaledJob`) instead of a Deployment. Every
setting is in [`charts/bentra-runner/values.yaml`](charts/bentra-runner/values.yaml).

## Quick start: Docker

The orchestrator needs the Docker socket, so give it a host of its own. Read
[SECURITY.md](SECURITY.md) before running it for real workloads.

```bash
docker network create bentra-runners
docker run -d \
  --name bentra-orchestrator \
  --network bentra-runners \
  --restart unless-stopped \
  -v /var/run/docker.sock:/var/run/docker.sock \
  --read-only --cap-drop ALL --security-opt no-new-privileges \
  --stop-timeout 2400 \
  -e BENTRA_API_URL=https://app.bentralabs.com \
  -e BENTRA_RUNNER_TOKEN=rnr_... \
  -e BENTRA_MAX_REPLICAS=5 \
  -e BENTRA_RUNNER_IMAGE=ghcr.io/bentrallc/runner:<version> \
  -e DOCKER_NETWORK=bentra-runners \
  ghcr.io/bentrallc/orchestrator:<version>
```

Use the same version for both images. Orchestrator settings, isolation details and the
Kubernetes pod layout: [docs/deployment-modes.md](docs/deployment-modes.md).

## Software and image support

The runner image ships Python 3.12–3.14 with uv, Node.js 22 with npm, git, curl, jq, kubectl,
and Terraform / OpenTofu (any version through `tools:` in workflow.yml). The full list, with
versions, is in [docs/software.md](docs/software.md).

The runner installs nothing else for a workflow: steps install what they need themselves
(`uv`, `npm`, user-prefix installers), and anything every job needs can go in
[your own image built from ours](docs/software.md#building-your-own-image).

**Infrastructure steps.** A step with `infrastructure: validate | plan | apply` runs the
exact OpenTofu or Terraform release its Stack pins, downloaded and signature-verified by the
runner, with state, saved plans and approval handled through Bentra:
[docs/infrastructure-steps.md](docs/infrastructure-steps.md). How those runs authenticate to
Azure, AWS or Google Cloud: [docs/cloud-authentication.md](docs/cloud-authentication.md).

**Adding a tool to the image.** We add a tool when many workflows need it, it needs root to
install, or installing it per job is slow, and when it has a license that allows
redistribution. Ask with a [tool request](https://github.com/bentraLLC/bentra-runners/issues/new?template=tool-request.yml).
Preinstalled versions are bumped on a regular basis; old versions are removed with a note in
the [changelog](CHANGELOG.md) at least one minor release ahead.

## Releases and support policy

- Versions follow [Semantic Versioning](https://semver.org). [CHANGELOG.md](CHANGELOG.md) lists
  every release; the GitHub Release carries the same notes.
- Images are rebuilt only at release; a weekly scan watches the released `stable` image.
- **Supported versions**: fixes, including security fixes, go into the latest release. Bentra
  enforces a minimum runner version: a runner below it is refused jobs, and the runner pool
  page in Bentra shows when an upgrade is due. Upgrade regularly.
- Every image is signed with Sigstore cosign (keyless, from this repository's release workflow)
  and ships an SBOM and provenance. Verify before you run it:

```bash
cosign verify ghcr.io/bentrallc/runner:<version> \
  --certificate-identity-regexp '^https://github.com/bentraLLC/bentra-runners/' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

## How to interact with the repository

- **Bug**: [open a bug report](https://github.com/bentraLLC/bentra-runners/issues/new?template=bug-report.yml) with the version and deployment mode. Never paste tokens or secrets.
- **Tool request**: [ask for a tool in the image](https://github.com/bentraLLC/bentra-runners/issues/new?template=tool-request.yml).
- **Feature request**: [suggest a change](https://github.com/bentraLLC/bentra-runners/issues/new?template=feature-request.yml).
- **Question**: [Discussions](https://github.com/bentraLLC/bentra-runners/discussions).
- **Security vulnerability**: report it privately, see [SECURITY.md](SECURITY.md).
- **Contributing**: pull requests are welcome, see [CONTRIBUTING.md](CONTRIBUTING.md). Commits need a DCO sign-off.
- **Help with your Bentra account or workflows**: see [SUPPORT.md](SUPPORT.md).

## FAQ

**Which deployment mode should I use?** Helm on Kubernetes for production; the Docker
orchestrator on a dedicated Docker host; `install.sh` and `worker.py` for development only
(steps there share a process with the runner token). See [SECURITY.md](SECURITY.md).

**How do I pin a version?** Use an `X.Y.Z` tag, or better, the image digest you verified with
cosign. Avoid `edge` in production.

**What does the runner need from the network?** Outbound HTTPS to your Bentra URL, plus
whatever your steps reach (package indexes, cloud APIs, Git hosts). Nothing connects in.

**We use a proxy or a private CA.** Build your own image with the CA added
([example](docs/software.md#building-your-own-image)); proxy variables can be set on the
chart's `extraEnv` or as workflow variables for the steps.

**Can a workflow step read the runner token?** No. In both production modes steps run in a
different container from the token, under a different user. [SECURITY.md](SECURITY.md)
explains what is and isn't protected.

**Where is the Bentra server code?** Bentra is a hosted service and its control plane is not
open source. The protocol the runner speaks is implemented in [`runners/worker.py`](runners/worker.py).

## Repository layout

```
runners/            Runner and orchestrator source, Dockerfiles, install.sh, tests
charts/             Helm chart (bentra-runner)
docs/               Included software, deployment modes, infrastructure steps, cloud authentication
examples/           Sample workflows
scripts/dev/        Local development (Kind, Docker)
```

## License

Apache License 2.0, see [LICENSE](LICENSE) and [NOTICE](NOTICE). "Bentra" and the Bentra logo
are trademarks of Bentra LLC and are not covered by the license.
