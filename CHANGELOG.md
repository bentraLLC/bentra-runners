# Changelog

All notable changes to the Bentra runner images and Helm chart are documented here.

Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
Versioning follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.0.0] - 2027-01-02

The first release. Bentra requires runner 1.0.0 or later. Use the same version for the runner
image, the orchestrator image and the chart.

### Deployment
- Helm chart for Kubernetes: a Deployment, or one pod per job with a KEDA `ScaledJob`. The
  runner token stays in a claimer container; steps run in another one, under another user.
- Docker orchestrator: one confined container per job, without the runner token.
- `install.sh`: a systemd service on a Linux VM, for development.
- Images for linux/amd64 and linux/arm64, signed with cosign, with an SBOM and provenance.

### Workflows
- Script steps with typed inputs, variables, outputs, conditions (`if:`), failure handlers,
  checks, time limits and live logs. The image has Python 3.12 to 3.14, uv, Node.js 22, kubectl,
  Terraform and OpenTofu.
- Approval steps, `trigger_workflow`, `github_workflow_dispatch`, and stacks created with `stack:`
  or `type: bentra.stack.create`.
- Module steps in Python, Node.js, Bash or a binary, each version in its own environment.
- Datasets published by jobs.
- `bentra`, a command that calls Bentra as the workflow's own identity.

### Stacks
- Validate, plan, apply, destroy and refresh with the exact OpenTofu or Terraform release the
  Stack pins, verified by signature and checksum.
- State in Bentra or in your own `azurerm`, `s3` or `gcs` backend, and cloud sign-in with
  short-lived tokens instead of stored credentials.
- Saved plans, with a masked review of attribute changes. With your own state backend, the runner
  encrypts the plan with your key and sends no attribute changes.
- Running plans and applies can be cancelled. The state of an interrupted apply is saved.

### Security
- Workflow snapshots and module packages are verified before use.
- Secrets are masked in logs, results and plans, including the values inside JSON and HCL.
- See [SECURITY.md](SECURITY.md) for what the runner enforces and what the host must provide.
