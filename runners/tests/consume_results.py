#!/usr/bin/env python3
"""
Consume results from the bento-results queue to see workflow execution results.
Usage: python consume_results.py [--host HOST] [--queue QUEUE]
"""

import pika
import json
import argparse


def consume_results(host="localhost", port=5672, username="guest", password="guest", vhost="bento-vhost", queue="bento-results"):
    """Consume and display results from the results queue"""

    credentials = pika.PlainCredentials(username, password)
    connection_params = pika.ConnectionParameters(
        host=host,
        port=port,
        virtual_host=vhost,
        credentials=credentials
    )

    connection = pika.BlockingConnection(connection_params)
    channel = connection.channel()

    # Declare queue (quorum queue to match worker)
    channel.queue_declare(
        queue=queue,
        durable=True,
        arguments={'x-queue-type': 'quorum'}
    )

    print(f"Waiting for results on queue '{queue}'...")
    print("Press Ctrl+C to exit\n")

    def callback(ch, method, properties, body):
        result = json.loads(body.decode())

        print("=" * 60)
        print(f"RESULT RECEIVED")
        print("=" * 60)
        print(f"Execution ID:  {result.get('execution_id')}")
        print(f"Request ID:    {result.get('request_id')}")
        print(f"Deployment ID: {result.get('deployment_id')}")
        print(f"Workflow ID:   {result.get('workflow_id')}")
        print(f"Status:        {result.get('status')}")
        print(f"Started:       {result.get('started_at')}")
        print(f"Completed:     {result.get('completed_at')}")
        print(f"Retry Count:   {result.get('retry_count')}")

        if result.get('error'):
            print(f"Error:         {result.get('error')}")

        print(f"\nSubmitted By:  {result.get('submitted_by', {}).get('username', 'N/A')}")
        print(f"Approved By:   {result.get('approved_by', {}).get('username', 'N/A')}")

        steps = result.get('steps', [])
        if steps:
            print(f"\nSTEPS ({len(steps)}):")
            for i, step in enumerate(steps, 1):
                status_icon = "✓" if step.get('status') == 'success' else "✗"
                print(f"  {i}. [{status_icon}] {step.get('name')} - {step.get('status')} (exit: {step.get('exit_code')})")
                if step.get('stdout'):
                    stdout_preview = step['stdout'][:200] + "..." if len(step['stdout']) > 200 else step['stdout']
                    print(f"      stdout: {stdout_preview}")
                if step.get('stderr'):
                    stderr_preview = step['stderr'][:200] + "..." if len(step['stderr']) > 200 else step['stderr']
                    print(f"      stderr: {stderr_preview}")

        print("=" * 60 + "\n")

        ch.basic_ack(delivery_tag=method.delivery_tag)

    channel.basic_consume(queue=queue, on_message_callback=callback)

    try:
        channel.start_consuming()
    except KeyboardInterrupt:
        print("\nStopping consumer...")
        channel.stop_consuming()

    connection.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Consume results from RabbitMQ")
    parser.add_argument("--host", default="localhost", help="RabbitMQ host")
    parser.add_argument("--port", type=int, default=5672, help="RabbitMQ port")
    parser.add_argument("--username", default="default_user_hGP5HRDLkISPjsPnx6p", help="RabbitMQ username")
    parser.add_argument("--password", default="FXSQmxood8igXbkJLAZy7LlWjz9LrlQ7", help="RabbitMQ password")
    parser.add_argument("--vhost", default="bento-vhost", help="RabbitMQ virtual host")
    parser.add_argument("--queue", default="bento-results", help="Results queue name")

    args = parser.parse_args()

    consume_results(
        host=args.host,
        port=args.port,
        username=args.username,
        password=args.password,
        vhost=args.vhost,
        queue=args.queue
    )
