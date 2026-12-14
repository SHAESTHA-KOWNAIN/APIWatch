import os

from celery import Celery
from celery.signals import worker_process_init
from django.db import connection

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
app = Celery("apiwatch")
app.config_from_object("django.conf:settings", namespace="CELERY")
app.autodiscover_tasks()


@worker_process_init.connect
def worker_timeouts(**kwargs):
    connection.close()
    connection.settings_dict["OPTIONS"]["options"] = (
        "-c statement_timeout=5000 -c lock_timeout=5000"
    )
