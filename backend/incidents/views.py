import re

from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from rest_framework import serializers
from rest_framework.exceptions import NotFound
from rest_framework.generics import ListAPIView

from monitors.models import Monitor
from .models import Incident


class IncidentSerializer(serializers.ModelSerializer):
    monitor_name = serializers.CharField(source="monitor.name", read_only=True)
    is_active = serializers.BooleanField(source="monitor.is_active", read_only=True)
    cause = serializers.SerializerMethodField()

    class Meta:
        model = Incident
        fields = (
            "id",
            "monitor_id",
            "monitor_name",
            "is_active",
            "status",
            "started_at",
            "ended_at",
            "duration_seconds",
            "cause",
            "last_failure_at",
            "failed_run_count",
        )
        read_only_fields = fields

    def get_cause(self, incident):
        cause = incident.cause
        if cause in {
            "DNS_ERROR",
            "TLS_ERROR",
            "BLOCKED_URL",
            "TIMEOUT",
            "CONNECTION_REFUSED",
            "TOO_MANY_REDIRECTS",
            "HTTP_STATUS",
        }:
            return cause
        if cause and re.fullmatch(r"HTTP [1-5][0-9]{2}", cause):
            return cause
        return None


@method_decorator(never_cache, name="dispatch")
class IncidentHistory(ListAPIView):
    serializer_class = IncidentSerializer

    def get_queryset(self):
        owner = self.request.user
        history = Incident.objects.filter(monitor__owner=owner).select_related(
            "monitor"
        )
        pk = self.kwargs.get("pk")
        if pk is not None:
            if (
                pk > 2**63 - 1
                or not Monitor.objects.filter(owner=owner, pk=pk).exists()
            ):
                raise NotFound()
            history = history.filter(monitor_id=pk)
        return history.order_by("-started_at", "-pk")
