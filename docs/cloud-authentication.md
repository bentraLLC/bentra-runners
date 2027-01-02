# Cloud authentication for Infrastructure runs

An infrastructure step runs OpenTofu or Terraform on your runner, and the engine's providers
(and your own state backend, if the Stack uses one) need credentials for your cloud. There
are three ways to give them, in order of preference:

1. **A Bentra-issued token (recommended).** The Stack has an identity for the cloud in mode
   `bentra`. Bentra is an OpenID Connect issuer: each run gets a short-lived token that says
   "this Stack of this organization", and the cloud, which you told once to trust that
   subject, exchanges it for its own short-lived credentials. Works from any runner (a
   laptop, a VM, any cluster) and scopes the trust to one Stack. Nothing secret is stored
   anywhere.
2. **The runner's own identity.** The runner pod or VM has a cloud identity of its own (the
   Stack's identity in mode `runner`, or none at all). Nothing is stored, but the identity
   belongs to the whole runner pool.
3. **Stored credentials as variables (not recommended).** A client secret or access key is
   kept in Bentra as secret variables and handed to the engine as environment variables.

## Bentra-issued tokens

The cloud-side trust (Entra federated credential, IAM OIDC provider and role, workload
identity pool) and the token's subject and claims are shown in Bentra with the
identity provider. Add the identity to the Stack in Bentra; the runner does the rest.

For each identity in mode `bentra`, before a plan or apply step's engine starts, the runner
fetches the run's token from Bentra, writes it to a file (mode 0600) in the job's private
directory and sets these variables for the engine process only:

| Cloud | Engine environment |
|---|---|
| `azure` | `ARM_USE_OIDC=true`, `ARM_OIDC_TOKEN_FILE_PATH=<token file>`, `ARM_CLIENT_ID`, `ARM_TENANT_ID`, `ARM_SUBSCRIPTION_ID` (when the identity has one), `ARM_USE_AZUREAD=true` (the `azurerm` state backend uses Entra ID for blob access, not storage keys). No client secret. |
| `aws` | `AWS_ROLE_ARN`, `AWS_WEB_IDENTITY_TOKEN_FILE=<token file>`, `AWS_ROLE_SESSION_NAME` (the identity's `session_name`, else `bentra-<first 8 characters of the run id>`), `AWS_REGION` (when the identity has one) |
| `gcp` | `GOOGLE_APPLICATION_CREDENTIALS=<credential file>`: an `external_account` configuration (audience `//iam.googleapis.com/<workload_identity_provider>`, subject token type `urn:ietf:params:oauth:token-type:jwt`, token URL `https://sts.googleapis.com/v1/token`, the token file as `credential_source`, and `service_account_impersonation_url` when the identity names a service account) |
| `oidc` | `BENTRA_OIDC_TOKEN_FILE=<token file>`, and the token itself under the identity's `env` name when it has one |

Tokens live 10 minutes; the runner replaces the file with a fresh one at two thirds of
each token's lifetime for as long as the step runs, and every engine command is a new
process that reads the current file. Two limits to know:

- A value exported as an environment variable (the `oidc` identity's `env`) can't change
  in a running process: it is the token as it was when that command started.
- The `azurerm` provider reads the token file once per engine command and does not read
  it again when the Entra access token it got expires (about an hour). A single `plan` or
  `apply` command that runs longer than that can fail to authenticate. Split very long
  Stacks, or use the runner's own identity for them.

The identity's variables take precedence over the same names from the run's variables or
the Stack's env variables, and credentials the cloud's credential chain would prefer over
the token are removed from the engine's environment (azure: `ARM_CLIENT_SECRET`,
`ARM_CLIENT_CERTIFICATE*`, `ARM_CLIENT_ID_FILE_PATH`, `ARM_CLIENT_SECRET_FILE_PATH`,
`ARM_OIDC_TOKEN`, `ARM_ACCESS_KEY`, `ARM_SAS_TOKEN`, `ARM_USE_MSI`,
`ARM_USE_AKS_WORKLOAD_IDENTITY`; aws: `AWS_ACCESS_KEY_ID`, `AWS_ACCESS_KEY`,
`AWS_SECRET_ACCESS_KEY`, `AWS_SECRET_KEY`,
`AWS_SESSION_TOKEN`, `AWS_PROFILE`; gcp: `GOOGLE_CREDENTIALS`, `GOOGLE_BACKEND_CREDENTIALS`,
`GOOGLE_CLOUD_KEYFILE_JSON`, `GOOGLE_OAUTH_ACCESS_TOKEN`). The step log names what was
replaced or removed.

The token exchange goes from the runner to the cloud's sign-in endpoint over 443 (Entra
ID, AWS STS, Google STS and IAM Credentials), which the chart's NetworkPolicy allows. If
Bentra refuses the token (for example `audience_not_allowed`: the Stack has no `bentra`
identity with that audience), the step fails before the engine runs and says which cloud
and which error.

## Your own state backend

A Stack can keep its state in your Azure Storage, S3 or Google Cloud Storage. The engine signs in
to it from the same environment as the providers. The first of these that is there is used:

1. The Stack's identity for the backend's cloud (`azurerm`: azure, `s3`: aws, `gcs`: gcp). With
   separate plan and apply identities, a plan step uses the plan's and an apply step the apply's.
   When its sign-in fails the step fails: nothing else is tried.
2. The Stack's environment variables, then variables of attached collections.
3. The runner's own identity.

| Backend | Variables it reads when the Stack has no identity for the cloud |
|---|---|
| `azurerm` | `ARM_TENANT_ID`, `ARM_SUBSCRIPTION_ID`, and one of: `ARM_CLIENT_ID` + `ARM_CLIENT_SECRET`; `ARM_USE_OIDC=true` + `ARM_CLIENT_ID` + `ARM_OIDC_TOKEN_FILE_PATH`; `ARM_USE_MSI=true`; `ARM_ACCESS_KEY` or `ARM_SAS_TOKEN` |
| `s3` | `AWS_ACCESS_KEY_ID` + `AWS_SECRET_ACCESS_KEY` (+ `AWS_SESSION_TOKEN`), or `AWS_ROLE_ARN` + `AWS_WEB_IDENTITY_TOKEN_FILE` |
| `gcs` | `GOOGLE_BACKEND_CREDENTIALS`, then `GOOGLE_CREDENTIALS`, then `GOOGLE_OAUTH_ACCESS_TOKEN`, then `GOOGLE_APPLICATION_CREDENTIALS` |

The step log says which one was used. The identity needs to read **and write** the state, for a
plan too: taking the state lock writes a lease or a lock file.

Checked with Terraform 1.5.0 and 1.5.7 and OpenTofu 1.6, 1.8 and 1.11
(`tests/test_iac_backend_auth.py`). One difference: Terraform's `s3` backend prefers access keys in
the default profile of the runner's shared credentials file (`~/.aws/credentials` or
`AWS_SHARED_CREDENTIALS_FILE`) to the Stack's identity. The step then fails and says so: remove
that profile, or use OpenTofu.

## The runner's own identity

Use it when the runner already runs on the cloud with an identity every run of its pool
may use. Give the Stack an identity in mode `runner` (the step log then says that the
runner's own identity is used), or none.

### The identity belongs to the pool

A runner-native identity is available to every process on that runner: every Infrastructure
run, and every script step of any workflow routed to the pool. Bentra does not narrow it per
Stack. So:

- Give each trust boundary its own runner pool and identity (for example one pool for
  production, one for everything else), and route workflows to pools accordingly.
- Grant the identity only what the Stacks of that pool manage.
- Use one Helm release per pool; each has its own service account.

The same identity is used for the Stack's state when it lives in your own backend
(`azurerm`, `s3`, `gcs`): grant it access to the state container or bucket too.

Settings that are not secrets (subscription, region, project, the switches below) go in the
Stack's environment variables in Bentra, or in a variable collection.

The chart turns the Kubernetes API token off (`automountServiceAccountToken: false`). The
identity mechanisms below do not need it: each cloud's webhook adds its own token volume.

## Azure

### Runner-native: AKS workload identity

1. Enable the OIDC issuer and workload identity on the cluster.
2. Create a user-assigned managed identity and grant it roles on what the Stacks manage.
3. Add a federated credential on the identity for the runner's service account: issuer = the
   cluster's OIDC issuer URL, subject =
   `system:serviceaccount:<namespace>:<service account name>`.
4. Helm values:

```yaml
serviceAccount:
  annotations:
    azure.workload.identity/client-id: "<managed identity client id>"
podLabels:
  azure.workload.identity/use: "true"
```

5. Stack environment variables (none is a secret):

| Variable | Value |
|---|---|
| `ARM_USE_AKS_WORKLOAD_IDENTITY` | `true` |
| `ARM_SUBSCRIPTION_ID` | the subscription the Stack manages |

The webhook sets `AZURE_CLIENT_ID`, `AZURE_TENANT_ID` and `AZURE_FEDERATED_TOKEN_FILE` in the
pod, and the provider reads them. Older provider versions use `ARM_USE_OIDC=true` with
`ARM_OIDC_TOKEN_FILE_PATH`, `ARM_CLIENT_ID` and `ARM_TENANT_ID` instead: check the
documentation of the provider version you pin. An `azurerm` state backend takes the same
switch from the same environment variables; Bentra always turns on Entra ID access to the blobs
(`use_azuread_auth`), so no storage key is needed.

Token exchange goes to the Microsoft Entra endpoint over 443, which the chart's
NetworkPolicy allows.

### Runner-native: managed identity on a VM

For a runner installed on an Azure VM (`runners/install.sh`), assign the VM a managed
identity and set `ARM_USE_MSI=true`, `ARM_SUBSCRIPTION_ID` and `ARM_TENANT_ID` (and
`ARM_CLIENT_ID` for a user-assigned identity) as Stack environment variables.

### Stored credentials (not recommended)

A service principal's client secret, as **secret** environment variables of the Stack or in
a variable collection:

| Variable | Secret |
|---|---|
| `ARM_CLIENT_ID` | no |
| `ARM_CLIENT_SECRET` | yes |
| `ARM_TENANT_ID` | no |
| `ARM_SUBSCRIPTION_ID` | no |

The secret is long-lived, has to be rotated by hand, and works from anywhere it leaks to.

## AWS

### Runner-native: IAM roles for service accounts (IRSA)

1. Associate an IAM OIDC provider with the EKS cluster.
2. Create an IAM role whose trust policy allows `sts:AssumeRoleWithWebIdentity` from that
   provider for the subject `system:serviceaccount:<namespace>:<service account name>`, and
   attach the permissions the Stacks need.
3. Helm values:

```yaml
serviceAccount:
  annotations:
    eks.amazonaws.com/role-arn: "arn:aws:iam::111122223333:role/bentra-runner-prod"
```

The webhook sets `AWS_ROLE_ARN` and `AWS_WEB_IDENTITY_TOKEN_FILE` in the pod; the provider
and the `s3` backend use them with no further settings. Set `AWS_REGION` as a Stack
environment variable.

### Runner-native: EKS Pod Identity

Create a Pod Identity association between the role and the runner's service account. No
annotation is needed. The credentials come from the Pod Identity agent on the node
(`169.254.170.23`, port 80), so with the chart's NetworkPolicy enabled allow it:

```yaml
networkPolicy:
  enabled: true
  extraEgress:
    - to:
        - ipBlock:
            cidr: 169.254.170.23/32
      ports:
        - port: 80
          protocol: TCP
```

### Runner-native: instance role

For a runner installed on an EC2 instance, attach an instance profile. The engine reads the
credentials from the instance metadata service. For runners in containers on that instance
(the Docker orchestrator) the metadata hop limit must be 2. Remember that an instance role
on a Kubernetes node is shared by every pod on the node; prefer IRSA or Pod Identity there.

### Stored credentials (not recommended)

| Variable | Secret |
|---|---|
| `AWS_ACCESS_KEY_ID` | no |
| `AWS_SECRET_ACCESS_KEY` | yes |
| `AWS_SESSION_TOKEN` (temporary credentials only) | yes |
| `AWS_REGION` | no |

## Google Cloud

### Runner-native: GKE Workload Identity Federation

1. Enable Workload Identity Federation for GKE on the cluster and its node pools.
2. Either grant roles directly to the Kubernetes service account's principal, or create an
   IAM service account, grant it the roles, and let the Kubernetes service account
   impersonate it (`roles/iam.workloadIdentityUser` for
   `serviceAccount:<project>.svc.id.goog[<namespace>/<service account name>]`).
3. Helm values, only when you use an IAM service account:

```yaml
serviceAccount:
  annotations:
    iam.gke.io/gcp-service-account: "bentra-runner-prod@<project>.iam.gserviceaccount.com"
```

The provider and the `gcs` backend find the credentials through the GKE metadata server.
With the chart's NetworkPolicy enabled, allow it (the address depends on the cluster's
dataplane; these are the usual two):

```yaml
networkPolicy:
  enabled: true
  extraEgress:
    - to:
        - ipBlock:
            cidr: 169.254.169.254/32
      ports:
        - port: 80
          protocol: TCP
    - to:
        - ipBlock:
            cidr: 169.254.169.252/32
      ports:
        - port: 988
          protocol: TCP
```

Set `GOOGLE_PROJECT` (and `GOOGLE_REGION` if you rely on it) as Stack environment
variables.

### Runner-native: a VM's service account

For a runner installed on a Compute Engine VM, attach a service account to the VM; the
engine uses it through the metadata server.

### Stored credentials (not recommended)

| Variable | Secret |
|---|---|
| `GOOGLE_CREDENTIALS` (the content of a service account key file, as JSON) | yes |
| `GOOGLE_PROJECT` | no |

Service account keys do not expire by themselves. Many organizations forbid creating them.

## How stored credentials reach the engine

Secret variables are decrypted by Bentra for the attempt that runs, sent to the runner over
TLS and set in the engine's environment. The runner masks their values in logs and in what
it reports. A Stack's own environment variables reach only the engine; variables from a
variable collection also reach the workflow's script steps.

## Checking it works

Run the Stack's **Plan** operation. A plan reads your cloud without changing it; an
authentication problem shows in the Plan step's log as the provider's own error.
