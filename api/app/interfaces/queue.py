"""The queue names are durable because existing RabbitMQ deliveries reference them."""

import os
from urllib.parse import quote

from celery import Celery

app = Celery(
    "datahub",
    broker=f"amqp://datahub:{quote(os.environ['BROKER_PASSWORD'], safe='')}@rabbitmq:5672//",
)
app.conf.update(
    task_ignore_result=True,
    worker_prefetch_multiplier=1,
    task_serializer="json",
    accept_content=["json"],
)


def queue_collection(source_id: str, location: str) -> None:
    app.send_task("hub.jobs.sync_folder", args=[source_id, location])
