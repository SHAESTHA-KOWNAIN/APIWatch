from celery import shared_task

from .services import write_rollups


@shared_task
def rollup_hourly():
    return write_rollups().affected_rows
