# Contributing

Thanks for helping improve the Bentra runner. Bug reports, tool requests, docs fixes and pull
requests are all welcome.

## Before you start

- **Bugs and tool requests**: open an issue first, using the forms. For a security problem,
  follow [SECURITY.md](SECURITY.md) instead.
- **Larger changes** (new step kinds, protocol changes, chart restructuring): open an issue
  or a discussion before writing code. The runner speaks a versioned wire protocol with the
  Bentra control plane, so some changes have to land on both sides.
- **Small fixes** (typos, docs, an obvious bug with a test): go straight to a pull request.

## Development setup

```bash
cd runners
python3 -m venv .venv && source .venv/bin/activate
pip install --require-hashes -r requirements.txt && pip install pytest pytest-cov uv
python -m pytest tests/ -v
```

Build the images:

```bash
docker build -t bentra-runner:dev runners/
docker build -t bentra-orchestrator:dev -f runners/Dockerfile.orchestrator runners/
```

Run against a local Bentra: `scripts/dev/dev-docker.sh` (Docker orchestrator) or
`scripts/dev/dev-deploy.sh` (Kind + Helm). Both need `BENTRA_RUNNER_TOKEN`.

Checks CI runs on every pull request:

```bash
helm lint charts/bentra-runner/ --set runner.token=rnr_placeholder
hadolint runners/Dockerfile runners/Dockerfile.orchestrator
uvx ruff check --select E9,F runners/
uvx bandit -q -ll -r runners/ -x runners/tests,runners/.venv
uvx pip-audit --require-hashes -r runners/requirements.txt
```

Good to know:

- Claiming, handing over and heartbeating jobs is in `handoff.py` (Kubernetes) and
  `orchestrator.py` (Docker); `worker.py` runs one job. Infrastructure steps are in `iac/`.
- A new module in `runners/` also goes into the Dockerfile's `COPY`.
- `tests/masking_vectors.json` and `tests/conditions_vectors.json` are also run by Bentra, so
  a change to them has to land on both sides.

Dependencies: edit `runners/requirements.in` (or `requirements-orchestrator.in`) and
regenerate the hashed file with the `uv pip compile` command in its header. Never hand-edit a
`requirements.txt`.

## Pull requests

- One change per pull request, with tests for behaviour changes.
- Add a line under `## [Unreleased]` (add the heading if it isn't there) in [CHANGELOG.md](CHANGELOG.md) for anything a user would
  notice. Maintainers bump `VERSION` at release time; don't change it in your PR.
- Commit messages follow [Conventional Commits](https://www.conventionalcommits.org):
  `fix(worker): ...`, `feat(chart): ...`, `docs: ...`.
- Keep the security model intact: steps must never reach the runner token, another job's
  files or the host. [SECURITY.md](SECURITY.md) says what the runner enforces.

## Releasing (maintainers)

1. Set the new version in `VERSION`, `BENTRA_VERSION` and the URL in `runners/install.sh`,
   `charts/bentra-runner/Chart.yaml` and the image tag in `charts/bentra-runner/values.yaml`,
   and add a dated `## [X.Y.Z]` section to `CHANGELOG.md`.
2. After CI passes on `main`, push a `vX.Y.Z` tag. `publish.yml` scans, signs and publishes both
   images and the chart, then creates the GitHub Release from the changelog section.

## Developer Certificate of Origin

Every commit must be signed off, certifying the
[Developer Certificate of Origin](https://developercertificate.org): that you wrote the change
or otherwise have the right to submit it under this project's license. Add the sign-off with
`git commit -s`, which appends:

```
Signed-off-by: Your Name <you@example.com>
```

The name and email must match the commit author. CI checks every commit of a pull request.
To sign off commits you already made: `git rebase --signoff main`, then force-push.

Contributions are accepted under the [Apache License 2.0](LICENSE), the same license as the
project. There is no separate contributor license agreement.

## Code of conduct

This project follows the [Contributor Covenant](CODE_OF_CONDUCT.md). Report unacceptable
behaviour to contact@bentralabs.com.
