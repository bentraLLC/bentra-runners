# Runner VCS Credentials Fetch

This runner fetches clone credentials synchronously over REST at execution time.
(Historical note: an earlier design used RabbitMQ RPC for this; that was replaced
by the REST job-poll API migration, and credential fetch moved to REST alongside it.)

## Why

- Job payloads (`GET /api/v1/runner/jobs/next/`) carry connector metadata only
  (`id`, `vcs_type`, `auth_type`, `owner`, `client_id`) — no secrets.
- Sensitive credentials are resolved on demand via a dedicated endpoint, scoped
  to the runner's organization.

## Runner Files

- HTTP client: `runners/vcs_credentials_client.py`
- Worker integration: `runners/worker.py` (`WorkflowRunner.process_job`,
  `process_worker.py::run_process_job`)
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
