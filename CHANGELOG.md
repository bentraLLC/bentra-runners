# Changelog

All notable changes to the bentra-runner image and Helm chart are documented here.

Format follows [Keep a Changelog](https://keepachangelog.com/en/1.0.0/).
Versioning follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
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
