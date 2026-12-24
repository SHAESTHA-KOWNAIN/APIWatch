from collections import Counter
from datetime import timedelta

from django.db.models import Prefetch
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from rest_framework import serializers
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from checks.models import CheckAttempt, CheckRun
from incidents.models import Incident
from monitors.models import Monitor
from . import services


def owned_monitor(user, pk):
    if pk > 2**63 - 1:
        raise NotFound()
    return get_object_or_404(Monitor, owner=user, pk=pk)


def derived_state(monitor, as_of):
    if not monitor.is_active:
        return "paused"
    if monitor.current_status == "UNKNOWN":
        return "pending"
    if monitor.last_checked_at is None or (
        as_of - monitor.last_checked_at
        > timedelta(minutes=3 * monitor.interval_minutes)
    ):
        return "unverified"
    return "operational" if monitor.current_status == "UP" else "down"


SAFE_ERRORS = frozenset(
    {
        "DNS_ERROR",
        "TLS_ERROR",
        "BLOCKED_URL",
        "TIMEOUT",
        "CONNECTION_REFUSED",
        "TOO_MANY_REDIRECTS",
        "HTTP_STATUS",
        "WORKER_LOST",
    }
)
SAFE_ABORTS = frozenset(
    {"NEVER_STARTED", "WORKER_LOST", "TIME_LIMIT", "CONFIG_CHANGED", "PAUSED"}
)


class AttemptSerializer(serializers.ModelSerializer):
    error_type = serializers.SerializerMethodField()

    class Meta:
        model = CheckAttempt
        fields = (
            "attempt_number",
            "claim_number",
            "started_at",
            "finished_at",
            "outcome",
            "status_code",
            "response_time_ms",
            "error_type",
        )

    def get_error_type(self, obj):
        return obj.error_type if obj.error_type in SAFE_ERRORS else None


class RunSerializer(serializers.ModelSerializer):
    error_type = serializers.SerializerMethodField()
    abort_reason = serializers.SerializerMethodField()
    attempts = AttemptSerializer(many=True, source="checkattempt_set")

    class Meta:
        model = CheckRun
        fields = (
            "id",
            "scheduled_for",
            "queued_at",
            "started_at",
            "finished_at",
            "status",
            "status_code",
            "response_time_ms",
            "error_type",
            "abort_reason",
            "slot_seconds",
            "attempts",
        )

    def get_error_type(self, obj):
        return obj.error_type if obj.error_type in SAFE_ERRORS else None

    def get_abort_reason(self, obj):
        return obj.abort_reason if obj.abort_reason in SAFE_ABORTS else None


@method_decorator(never_cache, name="dispatch")
class MetricsView(APIView):
    def get(self, request, pk):
        monitor = owned_monitor(request.user, pk)
        window = request.query_params.get("range", "24h")
        if window not in services.WINDOWS:
            raise ValidationError({"range": "Choose 24h, 7d, 30d or 90d."})
        metrics = services.monitor_metrics(monitor, window, as_of=timezone.now())
        granularity, points = services.response_series(monitor, window, metrics)
        return Response(
            {
                "range": window,
                "start": metrics.start,
                "as_of": metrics.as_of,
                "uptime_pct": metrics.uptime_pct,
                "coverage_pct": metrics.coverage_pct,
                "granularity": granularity,
                "response_time_series": points,
            }
        )


@method_decorator(never_cache, name="dispatch")
class RecentRuns(APIView):
    def get(self, request, pk):
        monitor = owned_monitor(request.user, pk)
        runs = (
            CheckRun.objects.filter(monitor=monitor, region="default")
            .order_by("-scheduled_for", "-pk")
            .prefetch_related(
                Prefetch(
                    "checkattempt_set",
                    queryset=CheckAttempt.objects.order_by("attempt_number"),
                )
            )
        )
        return Response(RunSerializer(runs[:50], many=True).data)


@method_decorator(never_cache, name="dispatch")
class DashboardSummary(APIView):
    def get(self, request):
        as_of = timezone.now()
        monitors = Monitor.objects.filter(owner=request.user).only(
            "is_active", "current_status", "interval_minutes", "last_checked_at"
        )
        counts = Counter(
            derived_state(monitor, as_of) for monitor in monitors.iterator()
        )
        return Response(
            {
                "as_of": as_of,
                "total_monitors": counts.total(),
                **{
                    state: counts[state]
                    for state in (
                        "pending",
                        "operational",
                        "down",
                        "paused",
                        "unverified",
                    )
                },
                "open_incidents": Incident.objects.filter(
                    monitor__owner=request.user, status="OPEN"
                ).count(),
            }
        )
