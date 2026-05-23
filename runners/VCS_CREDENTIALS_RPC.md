# Runner VCS Credentials RPC

This runner uses RabbitMQ RPC to fetch clone credentials at execution time.

## Why

- Workflow messages on `bento-main` carry connector metadata only.
- Sensitive credentials are resolved on demand through a dedicated queue.

## Queue

- `RABBITMQ_VCS_CREDENTIALS_QUEUE`
- Default: `bento-vcs-credentials-requests`

Set in:
- `runners/kubernetes_deployment/configmap.yaml`

## Runner Files

- RPC client: `runners/vcs_credentials_client.py`
- Worker integration: `runners/worker.py`

## Runtime Behavior

1. Worker receives execution message with `vcs_connector` metadata.
2. Worker validates connector metadata (`id`, `vcs_type`, `auth_type`) and allowlists `auth_type` (`pat`, `github_app`).
3. Worker requests token via RPC using validated connector metadata.
4. Worker waits for reply with timeout.
5. Worker clones repo with returned token as an opaque credential.
6. Worker never logs raw token values.

## Request Contract (runner -> credential service)

Queue: `RABBITMQ_VCS_CREDENTIALS_QUEUE`

Payload:

```json
{
  "connector_id": "<string>",
  "vcs_type": "<string>",
  "auth_type": "pat | github_app"
}
```

Notes:

- Runner is token-source agnostic: it only passes connector metadata and consumes the returned token.
- For `github_app`, installation token minting is performed upstream by the credential service (for example, Django consumer). The runner never mints GitHub App installation tokens.

## Response Contract (credential service -> runner)

Success:

```json
{
  "ok": true,
  "token": "<string>"
}
```

Error:

```json
{
  "ok": false,
  "error": "<string>"
}
```

Failure behavior:

- Unknown `auth_type` fails fast before RPC.
- RPC timeout raises a clear credential fetch timeout error.
- `ok=false` response raises service error.
- Missing/empty/non-string `token` raises a contract error.
- Errors include safe context (for example `auth_type`) and avoid secret leakage.

## Operational Requirement

Django must run the VCS credential consumer:

```bash
cd /Users/connorryan/repositories/bento
python bento/manage.py consume_vcs_credentials
```

If that consumer is down, runner clone will fail with a credential fetch timeout/error.
