# Software in the runner image

`ghcr.io/bentrallc/runner`, built from [`runners/Dockerfile`](../runners/Dockerfile) for
`linux/amd64` and `linux/arm64`. The Dockerfile is the source of truth; this page is updated
with it. Licenses: [THIRD_PARTY_NOTICES.md](../THIRD_PARTY_NOTICES.md).

| Category | Software | Version |
|---|---|---|
| OS | Debian (`python:3.12-slim`, pinned by digest) | Debian 13 (trixie), security updates applied at build |
| Python | CPython | 3.12 (default `python3`), 3.13, 3.14 |
| Python tooling | uv, pip | uv 0.12.9; pip current at build |
| Node.js | Node.js, npm | 22.x |
| Kubernetes | kubectl | 1.31.0 (checksum-verified) |
| Infrastructure as code | tfenv / Terraform | tfenv 3.2.2; Terraform 1.5.5 preinstalled |
| Infrastructure as code | tofuenv / OpenTofu | tofuenv 1.0.7; OpenTofu 1.6.0, 1.7.0, 1.13.10 (default) preinstalled |
| Command-line tools | git, curl, wget, jq, unzip, gnupg, ca-certificates, build-essential | Debian packages |

Other Terraform and OpenTofu versions are installed on demand when a workflow asks for them
with `tools:` in workflow.yml. Infrastructure steps (`infrastructure: plan`) do not use these:
the runner downloads the exact release the Stack pins and verifies its signature with gnupg
([infrastructure-steps.md](infrastructure-steps.md)).

## Installing more in a step

The runner installs nothing for a workflow: its steps do, as the non-root step user, into the
job's own directories.

```yaml
steps:
  - name: Set up Python
    run: |
      uv venv --python 3.13
      uv pip install -r requirements.txt
  - name: Run
    run: .venv/bin/python main.py
```

`uv tool install <tool>`, `npm install -g <package>` and installers that take a user prefix
put commands on the step's `PATH` (`$HOME/.local/bin`, `$HOME/.npm-global/bin`). Variables
and secrets are in every step's environment, so a private index is
`UV_INDEX_URL` / `NPM_CONFIG_REGISTRY` set as a workflow variable.

## Building your own image

For system packages, certificates or tools every job needs, build your own image from this
one and set `image.repository` / `image.tag` in the chart (or `BENTRA_RUNNER_IMAGE` for the
Docker orchestrator):

```dockerfile
FROM ghcr.io/bentrallc/runner:<version>
USER root
RUN apt-get update && apt-get install -y --no-install-recommends libpq5 \
    && rm -rf /var/lib/apt/lists/*
COPY corp-root-ca.crt /usr/local/share/ca-certificates/
RUN update-ca-certificates
USER appuser
```

Keep the users (uid 1000, 1001 and 1002), `/app` and the entrypoint as they are.
