# Runner VCS Credentials Fetch

Runners don't clone: Bentra publishes each workflow version as a snapshot (or inline files)
that the runner downloads. The only provider token a runner asks Bentra for is the one a
`github_workflow_dispatch` step uses when the workflow's connector supplies the GitHub
credentials.

## Why

- Job payloads (`GET /api/v1/runner/jobs/next/`) carry `vcs_connector` (or `null`) without a
  token or secret; the runner reads only its `id`.
- Tokens are minted on demand by a dedicated endpoint, scoped to the attempt the runner holds
  and the one repository the step dispatches to.

## Runner Files

- HTTP client: `runners/vcs_credentials_client.py` (`VCSCredentialsClient.fetch_token`)
- Credential choice: `runners/github_auth.py` (`select`, `token_provider`, `setup_problem`)
- Worker integration: `runners/worker.py` (`WorkflowRunner._execute_dispatch_step`,
  `_github_client`); token refresh: `runners/github_client.py` (`TokenProvider`)

## Request

`GET /api/v1/runner/connectors/<connector_id>/token/?job_id=<attempt id>&repo=<owner>/<name>`

Sent on the runner's session with the claim's attempt token (`X-Attempt-Token`; also the
`Authorization: Bearer <runner token>` header when the process holds the token, which an
executor never does). A redirect to another host drops both. No request body: Bentra looks
up the connector's provider and auth type from its id.

Bentra checks that the attempt is RUNNING, belongs to the runner's organization and pool and
is held under that attempt token, that the connector is the one attached to the run's
workflow, and that `repo`'s owner is the connector's `owner`. `job_id` and `repo` are both
required: a request without them is refused.

## Response Contract (Bentra API -> runner)

Success:

```json
{
  "ok": true,
  "token": "<string>",
  "auth_type": "pat | github_app",
  "vcs_type": "github"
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

- Connection errors and 5xx are retried with backoff (`http_retry.send_with_retry`).
- 400 (malformed `repo`) and 403 (owner isn't the connector's) raise Bentra's `error`.
- 404 (no such held attempt or connector) raises "VCS connector not found".
- 502 raises the upstream error message from the response body.
- Other non-2xx raises a generic HTTP error.
- Missing/empty/non-string `token` raises a contract error.
- The token itself is never logged: `TokenProvider` adds it to the job's masked values.

For GitHub App connectors Bentra mints an uncached installation token limited to that
repository with `actions: write` and `metadata: read`; PAT connectors get the same PAT. The
runner re-fetches after a 401 from GitHub and once a token is 30 minutes old.

## Explicit credentials (0.26.0+)

A `github_workflow_dispatch` step skips the connector when the run's variables (workflow
variables or collections, upper-cased) hold GitHub credentials:

| Variables | Credentials |
|---|---|
| `GITHUB_TOKEN` | that token |
| `GITHUB_APP_ID`, `GITHUB_APP_INSTALLATION_ID`, `GITHUB_APP_PRIVATE_KEY` (all three) | an installation token the runner mints: RS256 JWT (`iat` now-60s, `exp` now+540s, `iss` app id), then `POST /app/installations/<id>/access_tokens` with `{"repositories": ["<name>"], "permissions": {"actions": "write", "metadata": "read"}}` |
| neither | the connector, as above |

- `GITHUB_TOKEN` together with any `GITHUB_APP_*` variable fails ("ambiguous GitHub auth"); a
  partial App set fails naming the missing variables. With a connector or without, explicit
  credentials never fall back to it.
- `GITHUB_API_URL` (https only) replaces `https://api.github.com` for explicit credentials
  (GitHub Enterprise Server).
- The check runs in "Set up job", after the variables are fetched: a dispatch step with
  neither a connector nor variables, or with a bad set, fails the run there.
- The step log says which was used: "GitHub auth: workflow variables (token)", "... (GitHub
  App <app id>)" or "GitHub auth: workflow's connector".
- Masked: the token, every line of the private key, each minted installation token. Minting
  uses its own HTTP session, so Bentra's job credentials never reach GitHub.
- Minting errors: 401 "GitHub App credentials were rejected", 404 "installation not found or
  can't access owner/repo", 422 "can't grant Actions: write on owner/repo". A dispatch
  rejected with 401 for `GITHUB_TOKEN` says "GITHUB_TOKEN was rejected: expired or invalid".

# Run Variables (Secrets) Fetch

Variable collections and workflow variables follow the same model as
VCS credentials: the job payload carries **no values and no secret-store paths**
(the `openbao` block is deprecated and descriptive only). The runner never
contacts OpenBao.

- HTTP client: `runners/secrets_client.py` (`SecretsClient.fetch_run_secrets`)
- Called once per job, after dependency install and before the first step
  (`worker.py::process_job`).

## Request

`GET /api/v1/runner/runs/<job_id>/secrets/`, with the claim's attempt token
(`X-Attempt-Token`).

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
- The runner's own credentials (`BENTRA_RUNNER_TOKEN`, any `OPENBAO_*`/`BAO_*`/
  `VAULT_*`) are stripped from the environment handed to user steps
  (`worker.py::child_env_base`).
- A failed fetch fails the job with `Secret fetch failed: …`, published to the
  run log as a `Runner` stderr line.
