from django.db import IntegrityError, transaction
from django.db.models import Exists, OuterRef, Prefetch, Subquery
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from rest_framework import serializers, status
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from analytics.services import page_metrics
from analytics.views import derived_state
from checks.models import CheckRun
from incidents.models import Incident
from monitors.models import Monitor
from .models import StatusPage, StatusPageMonitor


class PageInput(serializers.Serializer):
    slug = serializers.SlugField(max_length=64)
    title = serializers.CharField(max_length=120)
    is_public = serializers.BooleanField(default=False)
    monitor_ids = serializers.ListField(
        child=serializers.IntegerField(min_value=1, max_value=2**63 - 1),
        max_length=32768,
    )

    def to_internal_value(self, data):
        if isinstance(data, dict):
            if data.keys() - self.fields.keys():
                raise ValidationError({"non_field_errors": "Unsupported page fields."})
            if "is_public" in data and type(data["is_public"]) is not bool:
                raise ValidationError({"is_public": "Use a JSON boolean."})
            if "monitor_ids" in data and (
                not isinstance(data["monitor_ids"], list)
                or any(type(item) is not int for item in data["monitor_ids"])
            ):
                raise ValidationError({"monitor_ids": "Use a list of monitor IDs."})
        return super().to_internal_value(data)

    def validate_slug(self, value):
        return value.lower()

    def validate_monitor_ids(self, value):
        if len(value) != len(set(value)):
            raise serializers.ValidationError("Each selected monitor must be unique.")
        return value


class PageOutput(serializers.ModelSerializer):
    monitor_ids = serializers.SerializerMethodField()

    class Meta:
        model = StatusPage
        fields = ("id", "slug", "title", "is_public", "created_at", "monitor_ids")

    def get_monitor_ids(self, obj):
        return [link.monitor_id for link in obj.statuspagemonitor_set.all()]


def page_queryset(owner):
    return StatusPage.objects.filter(owner=owner).prefetch_related(
        Prefetch(
            "statuspagemonitor_set",
            queryset=StatusPageMonitor.objects.filter(monitor__owner=owner).order_by(
                "sort_order", "monitor_id"
            ),
        )
    )


def save_page(owner, values, pk=None):
    try:
        with transaction.atomic():
            # Serialize edits on the page first. Lock selected monitors in ID
            # order before touching links. Monitor deletion never locks pages.
            page = (
                StatusPage(owner=owner)
                if pk is None
                else get_object_or_404(
                    StatusPage.objects.select_for_update(), owner=owner, pk=pk
                )
            )
            monitor_ids = values.get("monitor_ids")
            if monitor_ids is not None:
                owned = list(
                    Monitor.objects.select_for_update(no_key=True)
                    .filter(
                        owner=owner,
                        pk__in=monitor_ids,
                    )
                    .order_by("pk")
                    .values_list("pk", flat=True)
                )
                if set(owned) != set(monitor_ids):
                    raise ValidationError(
                        {
                            "monitor_ids": "One or more selected monitors are unavailable."
                        }
                    )

            for field in ("slug", "title", "is_public"):
                if field in values:
                    setattr(page, field, values[field])
            page.save()

            if monitor_ids is not None:
                page.statuspagemonitor_set.exclude(monitor_id__in=monitor_ids).delete()
                StatusPageMonitor.objects.bulk_create(
                    [
                        StatusPageMonitor(
                            status_page=page, monitor_id=monitor_id, sort_order=index
                        )
                        for index, monitor_id in enumerate(monitor_ids)
                    ],
                    update_conflicts=True,
                    update_fields=["sort_order"],
                    unique_fields=["status_page", "monitor"],
                )
            # Materialize the response before releasing locks.
            return PageOutput(page_queryset(owner).get(pk=page.pk)).data
    except IntegrityError as exc:
        if (
            getattr(getattr(exc.__cause__, "diag", None), "constraint_name", None)
            == "status_pages_slug_key"
        ):
            raise ValidationError({"slug": "This slug is already in use."}) from None
        raise


@method_decorator(never_cache, name="dispatch")
class StatusPages(APIView):
    def get(self, request):
        return Response(
            PageOutput(page_queryset(request.user).order_by("pk"), many=True).data
        )

    def post(self, request):
        serializer = PageInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        return Response(
            save_page(request.user, serializer.validated_data),
            status=status.HTTP_201_CREATED,
        )


@method_decorator(never_cache, name="dispatch")
class StatusPageDetail(APIView):
    def patch(self, request, pk):
        if (
            pk > 2**63 - 1
            or not StatusPage.objects.filter(pk=pk, owner=request.user).exists()
        ):
            raise NotFound()
        serializer = PageInput(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        return Response(save_page(request.user, serializer.validated_data, pk))


def public_label(value, fallback):
    if any(mark in value for mark in ("//", "@", "?", "#", "=", "\n", "\r")):
        return fallback
    return value


class PublicMonitor(serializers.Serializer):
    display_name = serializers.CharField()
    state = serializers.CharField()
    response_time_ms = serializers.IntegerField(allow_null=True)
    uptime_pct = serializers.FloatField(allow_null=True)
    coverage_pct = serializers.FloatField(allow_null=True)
    incident_category = serializers.CharField(allow_null=True)


class PublicPage(serializers.Serializer):
    title = serializers.CharField()
    monitors = PublicMonitor(many=True)


@method_decorator(never_cache, name="dispatch")
class PublicStatus(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request, slug):
        as_of = timezone.now()
        page = get_object_or_404(StatusPage, slug=slug, is_public=True)
        links = (
            page.statuspagemonitor_set.filter(monitor__owner_id=page.owner_id)
            .select_related("monitor")
            .only(
                "monitor__name",
                "monitor__is_active",
                "monitor__current_status",
                "monitor__last_checked_at",
                "monitor__interval_minutes",
                "monitor__created_at",
                "display_name",
                "monitor_id",
                "status_page_id",
            )
            .annotate(
                latest_response=Subquery(
                    CheckRun.objects.filter(
                        monitor_id=OuterRef("monitor_id"),
                        region="default",
                        status="UP",
                        scheduled_for__lt=as_of,
                    )
                    .order_by("-scheduled_for")
                    .values("response_time_ms")[:1]
                ),
                open_incident=Exists(
                    Incident.objects.filter(
                        monitor_id=OuterRef("monitor_id"), status="OPEN"
                    )
                ),
            )
            .order_by("sort_order", "monitor_id")
        )
        metrics_by_id = page_metrics((link.monitor for link in links), as_of)
        monitors = []
        for link in links:
            metrics = metrics_by_id[link.monitor_id]
            monitors.append(
                {
                    "display_name": public_label(
                        link.display_name or link.monitor.name, "Monitor"
                    ),
                    "state": derived_state(link.monitor, as_of),
                    "response_time_ms": link.latest_response,
                    "uptime_pct": metrics.uptime_pct,
                    "coverage_pct": metrics.coverage_pct,
                    "incident_category": "outage" if link.open_incident else None,
                }
            )
        return Response(
            PublicPage(
                {"title": public_label(page.title, "Status"), "monitors": monitors}
            ).data
        )
