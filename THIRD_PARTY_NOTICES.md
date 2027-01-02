# Third-party software in the images

The source in this repository is Apache-2.0 (see [LICENSE](LICENSE)). The container images
built from it also contain the software below, each under its own license. Python packages are
pinned with hashes in [`runners/requirements.txt`](runners/requirements.txt) and
[`runners/requirements-orchestrator.txt`](runners/requirements-orchestrator.txt); each release
also publishes an SBOM with the image.

| Software | Where | License |
|---|---|---|
| Debian (via `python:3.12-slim`) packages: git, curl, wget, jq, unzip, build-essential and their dependencies | runner, orchestrator | Various (mostly GPL/LGPL/MIT/BSD; `/usr/share/doc/*/copyright` in the image) |
| CPython 3.12, 3.13, 3.14 | runner | PSF-2.0 |
| uv | runner | Apache-2.0 OR MIT |
| Node.js 22 and npm | runner | MIT (Node.js), Artistic-2.0 (npm) |
| kubectl | runner | Apache-2.0 |
| tfenv | runner | MIT |
| Terraform 1.5.5 (preinstalled) | runner | MPL-2.0 |
| tofuenv | runner | MIT |
| OpenTofu (preinstalled versions) | runner | MPL-2.0 |
| requests, PyYAML, docker SDK and their dependencies | runner, orchestrator | See each package's metadata |

Terraform and OpenTofu versions that a workflow asks for with `tools:` and that are not
preinstalled are downloaded at run time from their publishers, under the license of that
version. Terraform releases after 1.5.x use the Business Source License 1.1; using them is
between you and HashiCorp.
