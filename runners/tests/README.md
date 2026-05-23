# Test Scripts

## Files

| File | Description |
|------|-------------|
| `send_test_payload.py` | Sends a test workflow execution request to RabbitMQ |
| `consume_results.py` | Listens for results on the bento-results queue |
| `sample_repo/` | Sample repository structure that would be cloned by the worker |

## Quick Start

### 1. Start the results consumer (in one terminal)

```bash
python test/consume_results.py --host localhost --queue bento-results
```

### 2. Send a test payload (in another terminal)

First, edit `send_test_payload.py` and update:
- `repo_url` - your test GitHub repo URL
- `github_token` - your GitHub personal access token
- `workflow_file_path` - path to workflow YAML in your repo

Then run:

```bash
ConnorRyan-8451/test_bento_runnerspython test/send_test_payload.py --host localhost --queue bento
```

### 3. Watch the worker logs

```bash
kubectl logs -n bento-dev -l app=workflow-runner -f
```

## Sample Repository Structure

The `sample_repo/` directory shows the expected structure for a repository:

```
sample_repo/
├── .bento/
│   └── workflows/
│       ├── test.yaml        # Simple test workflow
│       └── deployment.yaml  # More complex deployment workflow
└── scripts/
    └── test_script.py       # Python script called by workflow
```

To test with this sample repo:
1. Push `sample_repo/` contents to a GitHub repository
2. Update `send_test_payload.py` with your repo URL and token
3. Run the test

## Command Line Options

### send_test_payload.py

```
--host      RabbitMQ host (default: localhost)
--port      RabbitMQ port (default: 5672)
--username  RabbitMQ username (default: guest)
--password  RabbitMQ password (default: guest)
--queue     Queue name (default: bento)
```

### consume_results.py

```
--host      RabbitMQ host (default: localhost)
--port      RabbitMQ port (default: 5672)
--username  RabbitMQ username (default: guest)
--password  RabbitMQ password (default: guest)
--queue     Results queue name (default: bento-results)
```

## Example Output

### Sending Payload

```
$ python test/send_test_payload.py --host 192.168.0.129

Test payload sent successfully!
  Queue: bento
  Execution ID: a1b2c3d4-e5f6-7890-abcd-ef1234567890
  Request ID: f9e8d7c6-b5a4-3210-fedc-ba0987654321
  Deployment ID: 11223344-5566-7788-99aa-bbccddeeff00

Monitor results with:
  python test/consume_results.py --host 192.168.0.129
```

### Consuming Results

```
$ python test/consume_results.py --host 192.168.0.129

Waiting for results on queue 'bento-results'...

============================================================
RESULT RECEIVED
============================================================
Execution ID:  a1b2c3d4-e5f6-7890-abcd-ef1234567890
Request ID:    f9e8d7c6-b5a4-3210-fedc-ba0987654321
Deployment ID: 11223344-5566-7788-99aa-bbccddeeff00
Workflow ID:   abc12345-def6-7890-ghij-klmnopqrstuv
Status:        success
Started:       2026-01-16T14:32:45.123456
Completed:     2026-01-16T14:33:15.654321
Retry Count:   0

Submitted By:  testuser
Approved By:   testuser

STEPS (5):
  1. [✓] Print environment info - success (exit: 0)
  2. [✓] Show form data as environment variables - success (exit: 0)
  3. [✓] Run test Python script - success (exit: 0)
  4. [✓] Simulate some work - success (exit: 0)
  5. [✓] Final status - success (exit: 0)
============================================================
```
