# Cloud authentication for Infrastructure runs

An infrastructure step runs OpenTofu or Terraform on your runner, and the engine's providers
(and your own state backend, if the Stack uses one) need credentials for your cloud. There
are two ways to give them:

1. **Runner-native identity (recommended).** The runner pod or VM has a cloud identity of
   its own. Nothing is stored: no client secret or access key exists in Bentra, in the
   chart's values or on disk.
2. **Stored credentials as variables (not recommended).** A client secret or access key is
   kept in Bentra as secret variables and handed to the engine as environment variables.

Secretless is the recommended path. Use stored credentials only where the runner can't have
an identity (a laptop, a host outside the cloud).

A Bentra-issued OIDC token for workload identity federation, so that a run could
authenticate to your cloud as "this Stack in this organization" from any runner, is planned
and **not available yet**. This page will describe it when it ships.

## Before you choose: the identity belongs to the pool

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
switch in the Stack's backend settings (`use_aks_workload_identity` or `use_oidc`, plus
`use_azuread_auth` to avoid storage keys).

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
