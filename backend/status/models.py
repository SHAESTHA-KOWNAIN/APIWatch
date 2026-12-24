from django.conf import settings
from django.contrib.postgres.functions import TransactionNow
from django.db import models


class StatusPage(models.Model):
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, db_index=False
    )
    slug = models.SlugField(max_length=64, unique=True)
    title = models.CharField(max_length=120)
    is_public = models.BooleanField(default=True, db_default=True)
    created_at = models.DateTimeField(db_default=TransactionNow(), editable=False)

    class Meta:
        db_table = "status_pages"


class StatusPageMonitor(models.Model):
    pk = models.CompositePrimaryKey("status_page_id", "monitor_id")
    status_page = models.ForeignKey(
        StatusPage, on_delete=models.CASCADE, db_index=False
    )
    monitor = models.ForeignKey(
        "monitors.Monitor", on_delete=models.CASCADE, db_index=False
    )
    display_name = models.CharField(max_length=120, null=True, blank=True)
    sort_order = models.SmallIntegerField(default=0, db_default=0)

    class Meta:
        db_table = "status_page_monitors"
