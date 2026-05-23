# Workflow Runner Deployment Guide

This directory contains the Kubernetes workflow runner system that executes YAML-defined workflows from form submissions.

For credential fetch behavior and queue contract, see:

- `runners/VCS_CREDENTIALS_RPC.md`

## Architecture

```
Django → RabbitMQ ('bento' queue) → K8s Workers (2-5 replicas) → RabbitMQ ('bento-results' queue) → Django Consumer
```

## Components

### Worker Implementation
- **Dockerfile**: Multi-stage build with Python 3.11, Node.js 20, Terraform 1.5, OpenTofu, Git, Bash
- **worker.py**: RabbitMQ consumer that clones repos, parses YAML, executes workflow steps
- **requirements.txt**: Python dependencies (pika, GitPython, PyYAML, requests)

### Kubernetes Manifests
- **configmap.yaml**: Environment configuration (RabbitMQ host, timeouts, log level)
- **secret.yaml**: RabbitMQ credentials (create from `kubernetes_deployment/secret.example.yaml`)
- **deployment.yaml**: 2-replica deployment with resource limits
- **hpa.yaml**: KEDA ScaledObject for auto-scaling (2-5 replicas based on queue depth)

### Django Integration
- **WorkflowExecution model**: Tracks execution status, steps, timestamps in database
- **rabbitmq_producer.py**: Publishes workflow execution requests to RabbitMQ
- **rabbitmq_consumer.py**: Consumes results and updates database
- **execute_workflow view**: POST endpoint to trigger workflow execution
- **consume_workflow_results command**: Management command to run results consumer

## Deployment Steps

### 1. Build Docker Image

```bash
cd /Users/connorryan/repositories/Bento/kubernetes/runners
docker build -t workflow-runner:latest .
```

**Note**: For remote Kubernetes cluster, push to a registry:
```bash
docker tag workflow-runner:latest <your-registry>/workflow-runner:latest
docker push <your-registry>/workflow-runner:latest
```

Then update `deployment.yaml` with the registry image path.

### 2. Apply Django Migrations

```bash
cd /Users/connorryan/repositories/Bento/bento
python manage.py makemigrations
python manage.py migrate
```

This creates the `WorkflowExecution` model table.

### 3. Install KEDA (for autoscaling)

```bash
kubectl apply -f https://github.com/kedacore/keda/releases/download/v2.12.0/keda-2.12.0.yaml
```

Wait for KEDA pods to be ready:
```bash
kubectl get pods -n keda
```

### 4. Deploy Workflow Runners

```bash
cd /Users/connorryan/repositories/Bento/kubernetes/runners

# Apply manifests in order
kubectl apply -f configmap.yaml
xkubectl apply -f secret.yaml  # create from kubernetes_deployment/secret.example.yaml
kubectl apply -f deployment.yaml
kubectl apply -f hpa.yaml
```

### 5. Verify Deployment

```bash
# Check pods are running
kubectl get pods -n bento-dev -l app=workflow-runner

# Check logs
kubectl logs -f deployment/workflow-runner -n bento-dev

# Check KEDA ScaledObject
kubectl get scaledobject -n bento-dev
```

### 6. Start Django Results Consumer

In a terminal, run:
```bash
cd /Users/connorryan/repositories/Bento/bento
python manage.py consume_workflow_results
python manage.py consume_vcs_credentials
```

For production, run both consumers as services or separate containers.

## Testing

### Local Testing (Without Kubernetes)

**Terminal 1**: Port forward RabbitMQ
```bash
cd /Users/connorryan/repositories/Bento
./kubernetes/start-port-forwards.sh
```

**Terminal 2**: Run worker locally
```bash
cd /Users/connorryan/repositories/Bento/kubernetes/runners
python worker.py
```

**Terminal 3**: Run Django results consumer
```bash
cd /Users/connorryan/repositories/Bento/bento
python manage.py consume_workflow_results
```

**Terminal 4**: Send test workflow execution
```bash
curl -X POST http://localhost:8000/workflows/<slug>/execute/ \
  -H "Content-Type: application/json" \
  -H "Cookie: sessionid=<your-session-id>" \
  -d '{
    "server_name": "test-server",
    "region": "us-east-1"
  }'
```

Or use Django shell:
```python
python manage.py shell

from workflows.models import Workflow, WorkflowExecution
from workflows.rabbitmq_producer import WorkflowPublisher

workflow = Workflow.objects.first()
form_data = {"server_name": "test", "region": "us-east-1"}

from django.contrib.auth.models import User
user = User.objects.first()

execution = WorkflowExecution.objects.create(
    workflow=workflow,
    form_data=form_data,
    submitted_by=user
)

publisher = WorkflowPublisher()
publisher.publish_workflow_execution(execution.id, workflow, form_data)

# Check status
execution.refresh_from_db()
print(f"Status: {execution.status}")
print(f"Steps: {execution.steps}")
```

### Kubernetes Testing

**1. Send workflow execution request:**
```bash
curl -X POST http://localhost:8000/workflows/<slug>/execute/ \
  -H "Content-Type: application/json" \
  -H "Cookie: sessionid=<your-session-id>" \
  -d '{"server_name": "prod-server", "region": "us-west-2"}'
```

**2. Monitor worker logs:**
```bash
kubectl logs -f deployment/workflow-runner -n bento-dev
```

**3. Check execution status in database:**
```python
python manage.py shell

from workflows.models import WorkflowExecution
exec = WorkflowExecution.objects.latest('created_at')
print(f"Status: {exec.status}")
print(f"Steps: {exec.steps}")
print(f"Error: {exec.error_message}")
```

**4. Test autoscaling:**
```bash
# Send multiple workflow execution requests to queue up work
for i in {1..10}; do
  curl -X POST http://localhost:8000/workflows/<slug>/execute/ \
    -H "Content-Type: application/json" \
    -H "Cookie: sessionid=<your-session-id>" \
    -d "{\"server_name\": \"test-$i\"}"
done

# Watch replicas scale up
kubectl get pods -n bento-dev -l app=workflow-runner -w
```

## Workflow YAML Format

Create `.bento/WORKFLOW/workflow.yml` in your GitHub repository:

```yaml
name: "Deploy Minecraft Server"
description: "Deploy a Minecraft server to cloud infrastructure"
version: "1.0"

steps:
  - name: "Setup environment"
    run: |
      #!/bin/bash
      set -e
      echo "Setting up deployment environment..."
      echo "Server name: $SERVER_NAME"
      echo "Region: $REGION"

  - name: "Install dependencies"
    run: |
      #!/bin/bash
      set -e
      apt-get update
      apt-get install -y default-jre

  - name: "Deploy infrastructure"
    run: |
      #!/bin/bash
      set -e
      cd terraform
      terraform init
      terraform apply -auto-approve \
        -var="server_name=$SERVER_NAME" \
        -var="region=$REGION"

  - name: "Health check"
    run: |
      #!/bin/bash
      set -e
      curl -f http://$SERVER_IP:25565/status || exit 1

  - name: "Cleanup"
    run: echo "Deployment complete"
```

**Environment Variables:**
- Form data is automatically converted to uppercase environment variables
- Nested objects are flattened with underscores (e.g., `server_options.pvp` → `SERVER_OPTIONS_PVP`)

## Configuration

### Timeouts
- **Step timeout**: 300 seconds (5 minutes) - configurable in `configmap.yaml`
- **Workflow timeout**: 1800 seconds (30 minutes) - configurable in `configmap.yaml`

### Resource Limits
- **Memory**: 512Mi request, 2Gi limit
- **CPU**: 500m request, 2000m limit
- **Workspace**: 5Gi emptyDir volume

### Scaling
- **Min replicas**: 2
- **Max replicas**: 5
- **Scale trigger**: 5+ messages in RabbitMQ 'bento' queue
- **Cooldown**: 60 seconds

## Troubleshooting

### Workers not consuming messages

**Check RabbitMQ connection:**
```bash
kubectl logs deployment/workflow-runner -n bento-dev | grep "Connecting to RabbitMQ"
```

**Check RabbitMQ queue:**
```bash
# Port forward RabbitMQ management UI
kubectl port-forward -n bento-dev svc/rabbitmq 15672:15672

# Open http://localhost:15672
# Login with credentials from: kubectl get secret rabbitmq-default-user -n bento-dev -o jsonpath='{.data.username}' | base64 --decode
# Check 'bento-main' queue has consumers
```

### GitHub clone failing

**Check credential consumer and connector metadata flow:**
```bash
# Credential service consumer must be running to answer runner RPC requests
python manage.py consume_vcs_credentials
```

```python
python manage.py shell

from connectors.models import VCSConnector
connector = VCSConnector.objects.filter(vcs_type="github").first()
print(f"Connector exists: {bool(connector)}")
print(f"Auth type: {getattr(connector, 'auth_type', None)}")
```

**Check worker logs:**
```bash
kubectl logs deployment/workflow-runner -n bento-dev | grep "clone"
```

### Steps failing

**Check step output in database:**
```python
python manage.py shell

from workflows.models import WorkflowExecution
exec = WorkflowExecution.objects.latest('created_at')
for step in exec.steps:
    print(f"\nStep: {step['name']}")
    print(f"Status: {step['status']}")
    print(f"Exit Code: {step['exit_code']}")
    print(f"Stdout: {step['stdout']}")
    print(f"Stderr: {step['stderr']}")
```

### Autoscaling not working

**Check KEDA installation:**
```bash
kubectl get pods -n keda
```

**Check ScaledObject status:**
```bash
kubectl describe scaledobject workflow-runner-scaler -n bento-dev
```

**Check RabbitMQ queue depth:**
```bash
# Access management UI at http://localhost:15672
# Check 'bento' queue message count
```

## Production Considerations

1. **GitHub Credential Security**: Keep workflow messages limited to `vcs_connector` metadata; credentials should be resolved at execution time through RPC
2. **Logging**: Set up centralized logging (Loki, ELK) for production
3. **Monitoring**: Add Prometheus metrics for execution times, success rates, queue depth
4. **Dead Letter Queue**: Configure RabbitMQ DLQ for failed messages
5. **Results Consumer**: Run as separate deployment/pod, not as local process
6. **Image Registry**: Push Docker image to private registry (ECR, GCR, ACR)
7. **Network Policies**: Restrict pod-to-pod communication for security
8. **Resource Quotas**: Set namespace resource quotas to prevent resource exhaustion

### Auth Model Notes

- Runner supports `pat` and `github_app` auth types through the same opaque token contract.
- Runner does not mint GitHub App installation tokens; upstream credential service handles token minting and returns clone-ready token over RPC.

## Next Steps

1. Create example workflow in test GitHub repository
2. Test end-to-end flow with simple workflow
3. Add execution history UI to Django admin
4. Implement approval workflow (if required)
5. Add webhook support for auto-triggering workflows
6. Add notification system (email, Slack) for execution completion
