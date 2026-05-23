#!/usr/bin/env python3
"""
Send a test payload to RabbitMQ to trigger a workflow execution.
Usage: python send_test_payload.py [--host HOST] [--queue QUEUE]
"""

import pika
import json
import argparse
import uuid
from datetime import datetime


def send_test_payload(host="localhost", port=5672, username="guest", password="guest", vhost="bento-vhost", queue="bento-main"):
    """Send a test workflow execution payload to RabbitMQ"""

    # Generate unique IDs for this test
    execution_id = str(uuid.uuid4())
    request_id = str(uuid.uuid4())
    deployment_id = str(uuid.uuid4())
    workflow_id = str(uuid.uuid4())

    payload = {
        # Core identifiers
        "execution_id": execution_id,
        "request_id": request_id,
        "deployment_id": deployment_id,
        "workflow_id": workflow_id,
        "workflow_slug": "test-workflow",

        # GitHub repository info - UPDATE THESE FOR YOUR TEST REPO
        "repo_url": "https://github.com/ConnorRyan-8451/test_forge_runners",
        "repo_branch": "main",
        "workflow_file_path": ".bento/workflows/test.yaml",
        "github_token": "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",

        # Form data submitted by user
        "form_data": {
            "environment": "test",
            "greeting": "Hello from Bento!",
            "enable_verbose": True,
            "replica_count": 1
        },

        # Execution settings
        "metadata": {
            "submitted_at": datetime.now().isoformat(),
            "timeout_seconds": 300
        },

        # Workflow details for audit
        "workflow": {
            "name": "Test Workflow",
            "description": "A test workflow to verify the runner is working",
            "language": "python"
        },

        # Who submitted the request
        "submitted_by": {
            "user_id": 1,
            "username": "testuser",
            "email": "test@example.com"
        },

        # Who approved it
        "approved_by": {
            "user_id": 1,
            "username": "testuser"
        },

        # Timeline for audit trail
        "timestamps": {
            "request_created_at": datetime.now().isoformat(),
            "request_approved_at": datetime.now().isoformat(),
            "execution_queued_at": datetime.now().isoformat()
        }
    }

    # Connect to RabbitMQ
    credentials = pika.PlainCredentials(username, password)
    connection_params = pika.ConnectionParameters(
        host=host,
        port=port,
        virtual_host=vhost,
        credentials=credentials
    )

    connection = pika.BlockingConnection(connection_params)
    channel = connection.channel()

    # Declare queue (must match worker's queue declaration exactly)
    channel.queue_declare(
        queue=queue,
        durable=True,
        arguments={
            'x-queue-type': 'quorum',
            'x-dead-letter-exchange': '',
            'x-dead-letter-routing-key': 'bento-dlq'
        }
    )

    # Publish message
    channel.basic_publish(
        exchange='',
        routing_key=queue,
        body=json.dumps(payload),
        properties=pika.BasicProperties(
            delivery_mode=2,  # Persistent
            content_type='application/json'
        )
    )

    print(f"Test payload sent successfully!")
    print(f"  Queue: {queue}")
    print(f"  Execution ID: {execution_id}")
    print(f"  Request ID: {request_id}")
    print(f"  Deployment ID: {deployment_id}")
    print(f"")
    print(f"Monitor results with:")
    print(f"  python test/consume_results.py --host {host}")

    connection.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Send test payload to RabbitMQ")
    parser.add_argument("--host", default="localhost", help="RabbitMQ host")
    parser.add_argument("--port", type=int, default=5672, help="RabbitMQ port")
    parser.add_argument("--username", default="default_user_hGP5HRDLkISPjsPnx6p", help="RabbitMQ username")
    parser.add_argument("--password", default="FXSQmxood8igXbkJLAZy7LlWjz9LrlQ7", help="RabbitMQ password")
    parser.add_argument("--vhost", default="bento-vhost", help="RabbitMQ virtual host")
    parser.add_argument("--queue", default="bento-main", help="Queue name")

    args = parser.parse_args()

    count = 0
    while count < 20:
        send_test_payload(
            host=args.host,
            port=args.port,
            username=args.username,
            password=args.password,
            vhost=args.vhost,
            queue=args.queue
        )
        count += 1