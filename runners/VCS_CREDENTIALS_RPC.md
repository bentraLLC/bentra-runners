# Runner VCS Credentials Fetch

This runner fetches clone credentials synchronously over REST at execution time.

## Why

- Job payloads (`GET /api/v1/runner/jobs/next/`) carry connector metadata only
  (`id`, `vcs_type`, `auth_type`, `owner`, `client_id`) — no secrets.
- Sensitive credentials are resolved on demand via a dedicated endpoint, scoped
  to the runner's organization.

## Runner Files

- HTTP client: `runners/vcs_credentials_client.py`
- Worker integration: `runners/worker.py` (`WorkflowRunner.process_job`)
- Clone-URL credential injection: `worker.py::_inject_clone_credentials` /
  `_CLONE_USERINFO_BUILDERS`

## Runtime Behavior

1. Worker receives a job with `vcs_connector` metadata (`null` for public repos).
2. If present, worker calls `VCSCredentialsClient.fetch_token(connector_id)`, a
   synchronous `GET {BENTRA_API_URL}/api/v1/runner/connectors/<connector_id>/token/`
   authenticated with the runner's bearer token.
3. Worker clones the repo, injecting the returned token into the clone URL per
   `vcs_connector.vcs_type` (see `_CLONE_USERINFO_BUILDERS` in `worker.py`) —
   e.g. `x-access-token:<token>@` for GitHub, `oauth2:<token>@` for GitLab.
   Unregistered `vcs_type`s are cloned without credential injection.
4. Worker never logs raw token values (`_sanitize_secret` redacts them from
   audit entries on both success and failure paths).

## Request

`GET /api/v1/runner/connectors/<connector_id>/token/`, Bearer-authenticated
with `BENTRA_RUNNER_TOKEN`. No request body — the connector's `vcs_type` and
`auth_type` are looked up server-side from the connector id.

## Response Contract (Bentra API -> runner)

Success:

```json
{
  "ok": true,
  "token": "<string>",
  "auth_type": "pat | github_app | app_password",
  "vcs_type": "github | gitlab | ..."
}
```

Error:

```json
{
  "ok": false,
  "error": "<string>"
}
```

Failure behavior (`VCSCredentialsClient.fetch_token`):

- 404 raises a clear "connector not found" error.
- 502 raises the upstream error message from the response body.
- Other non-2xx raises a generic HTTP error.
- Missing/empty/non-string `token` raises a contract error.
- Errors include safe context (e.g. `connector_id`, `auth_type`) and never leak the token itself.

## Adding a New Connector Type

Two registries need an entry, both keyed by `vcs_type`:

1. **`bento` repo** — `vcs_connectors/provider.py::_TOKEN_FETCHERS`, mapping
   `vcs_type` to that provider's `get_*_token_for_connector` function. This is
   what `ConnectorTokenView` dispatches through.
2. **`bentra-runners` repo** — `worker.py::_CLONE_USERINFO_BUILDERS`, mapping
   `vcs_type` to a function building the clone URL's HTTP Basic auth userinfo
   (e.g. `lambda token: f"oauth2:{token}"`).

Without an entry in (1), the token endpoint returns a 502 for that connector
type. Without an entry in (2), the clone proceeds unauthenticated (the token
is silently not injected into the URL) rather than guessing an auth scheme.

## Run-scoped access (0.4.0+)

From 0.4.0 the runner scopes the connector-token request to the job it holds
(0.8.0: `?job_id=<attempt id>`; the `kind` param went away with process jobs).
Bentra verifies the run is RUNNING, belongs to the
runner's org and pool, and that the connector is the one attached to that run's
workflow; otherwise it returns 404. Unscoped requests are still accepted
by Bentra for one release (logged as legacy) and will then be rejected.

## Repository-scoped tokens (0.11.0+)

`github_workflow_dispatch` steps add `&repo=<owner>/<name>`. Bentra returns 400
for a malformed repo and 403 when its owner isn't the connector's `owner`. For
GitHub App connectors it mints an uncached token limited to that repository with
`actions: write` and `metadata: read`; PAT connectors get the same PAT. The
runner re-fetches after a 401 and once a token is 30 minutes old.

# Run Variables (Secrets) Fetch

Variable collections and workflow variables follow the same model as
VCS credentials: the job payload carries **no values and no secret-store paths**
The runner never contacts the secret store (Azure Key Vault); Bentra resolves
the values server-side.

- HTTP client: `runners/secrets_client.py` (`SecretsClient.fetch_run_secrets`)
- Called once per job, after dependency install and before the first step
  (`worker.py::process_job`).

## Request

`GET /api/v1/runner/runs/<job_id>/secrets/`,
Bearer-authenticated with `BENTRA_RUNNER_TOKEN`.

## Response

```json
{"ok": true, "run_id": "…", "variables": [
  {"key": "DB_PASS", "value": "…", "is_secret": true, "treat_as_json": false}
]}
```

Bentra resolves collections in their attached order (higher order wins), then
workflow variables override on key collision. Any unreadable secret
fails the whole request with `502 {"ok": false, "error": "…"}` — partial
results are never returned. A run that is not RUNNING, or not held by the
caller's pool, returns `404`.

## Runner behaviour

- Keys are upper-cased and injected into the step environment.
- The runner's own credentials (`BENTRA_RUNNER_TOKEN`) and any legacy secret-store
  variables a host may still set (`OPENBAO_*`/`BAO_*`/`VAULT_*`) are stripped from
  the environment handed to user steps (`worker.py::child_env_base`).
- A failed fetch fails the job with `Secret fetch failed: …`, published to the
  run log as a `Runner` stderr line.
