#!/usr/bin/env python3
"""
Consume real-time log batches from the bento-logs exchange.
Usage: python consume_logs.py [--host HOST] [--execution-id ID]
"""

import pika
import json
import argparse
from datetime import datetime


def consume_logs(host="localhost", port=5672, username="guest", password="guest",
                 vhost="bento-vhost", exchange="bento-logs-exchange",
                 queue="bento-logs", routing_key="log.#"):
    """Consume and display log batches from the logs exchange"""

    credentials = pika.PlainCredentials(username, password)
    connection_params = pika.ConnectionParameters(
        host=host,
        port=port,
        virtual_host=vhost,
        credentials=credentials,
    )

    connection = pika.BlockingConnection(connection_params)
    channel = connection.channel()

    # Declare exchange and queue (must match worker declarations)
    channel.exchange_declare(
        exchange=exchange,
        exchange_type='topic',
        durable=False,
    )
    channel.queue_declare(
        queue=queue,
        durable=False,
        arguments={
            'x-message-ttl': 300000,
            'x-expires': 3600000,
        },
    )
    channel.queue_bind(queue=queue, exchange=exchange, routing_key=routing_key)

    print(f"Listening for logs on exchange '{exchange}' (routing key: {routing_key})...")
    print("Press Ctrl+C to exit\n")

    def callback(ch, method, properties, body):
        msg = json.loads(body.decode())
        msg_type = msg.get('type', 'unknown')
        exec_id = msg.get('execution_id', '?')[:12]

        if msg_type == 'stream_start':
            print(f"\n{'=' * 60}")
            print(f"STREAM START  execution={exec_id}  attempt={msg.get('attempt')}")
            print(f"{'=' * 60}")

        elif msg_type == 'stream_end':
            print(f"\n{'=' * 60}")
            print(f"STREAM END    execution={exec_id}  total_lines={msg.get('total_lines')}")
            print(f"{'=' * 60}\n")

        elif msg_type == 'log_batch':
            for line in msg.get('lines', []):
                stream_tag = 'OUT' if line.get('stream') == 'stdout' else 'ERR'
                print(f"  [{stream_tag}] [{line.get('step_name', '?')}] {line.get('content', '')}")

        else:
            print(f"  [???] {json.dumps(msg)[:200]}")

        ch.basic_ack(delivery_tag=method.delivery_tag)

    channel.basic_consume(queue=queue, on_message_callback=callback)

    try:
        channel.start_consuming()
    except KeyboardInterrupt:
        print("\nStopping log consumer...")
        channel.stop_consuming()

    connection.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Consume real-time logs from RabbitMQ")
    parser.add_argument("--host", default="localhost", help="RabbitMQ host")
    parser.add_argument("--port", type=int, default=5672, help="RabbitMQ port")
    parser.add_argument("--username", default="default_user_hGP5HRDLkISPjsPnx6p", help="RabbitMQ username")
    parser.add_argument("--password", default="FXSQmxood8igXbkJLAZy7LlWjz9LrlQ7", help="RabbitMQ password")
    parser.add_argument("--vhost", default="bento-vhost", help="RabbitMQ virtual host")
    parser.add_argument("--exchange", default="bento-logs-exchange", help="Logs exchange name")
    parser.add_argument("--queue", default="bento-logs", help="Logs queue name")
    parser.add_argument("--execution-id", default=None, help="Filter to specific execution ID")

    args = parser.parse_args()

    routing_key = f"log.{args.execution_id}" if args.execution_id else "log.#"

    consume_logs(
        host=args.host,
        port=args.port,
        username=args.username,
        password=args.password,
        vhost=args.vhost,
        exchange=args.exchange,
        queue=args.queue,
        routing_key=routing_key,
    )
