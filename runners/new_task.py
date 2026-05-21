#!/usr/bin/env python
import pika
import sys

credentials = pika.PlainCredentials('default_user_3l61f-c1dOTypH_WRIw', 'OgNWM8_Eoh0bAJdO9iNS-4dL0qasmDxn')
connection = pika.BlockingConnection(
    pika.ConnectionParameters(host='localhost', credentials=credentials))
channel = connection.channel()

message = ' '.join(sys.argv[1:]) or "Hello Lauren!"
channel.basic_publish(
    exchange='',
    routing_key='bento',
    body=message,
    properties=pika.BasicProperties(
        delivery_mode=pika.DeliveryMode.Persistent
    ))
print(f" [x] Sent {message}")
connection.close()