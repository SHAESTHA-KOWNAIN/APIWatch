from django.core.exceptions import ValidationError as DjangoValidationError
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from rest_framework import exceptions, status, viewsets
from rest_framework.response import Response

from .models import Monitor
from .serializers import MonitorSerializer
from .services import delete_monitor, set_monitor_active, update_monitor


@method_decorator(never_cache, name="dispatch")
class MonitorViewSet(viewsets.ViewSet):
    def handle_exception(self, exc):
        if isinstance(exc, Monitor.DoesNotExist):
            exc = exceptions.NotFound()
        elif isinstance(exc, DjangoValidationError):
            errors = exc.message_dict if hasattr(exc, "error_dict") else {
                "non_field_errors": exc.messages,
            }
            exc = exceptions.ValidationError(errors)
        return super().handle_exception(exc)

    def list(self, request):
        monitors = Monitor.objects.filter(owner=request.user).order_by("pk")
        return Response(MonitorSerializer(monitors, many=True).data)

    def retrieve(self, request, pk):
        monitor = Monitor.objects.get(owner=request.user, pk=pk)
        return Response(MonitorSerializer(monitor).data)

    def create(self, request):
        serializer = MonitorSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.save(owner=request.user)
        return Response(serializer.data, status=status.HTTP_201_CREATED)

    def partial_update(self, request, pk):
        if not Monitor.objects.filter(owner=request.user, pk=pk).exists():
            raise exceptions.NotFound()
        serializer = MonitorSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        monitor = update_monitor(owner=request.user, pk=pk, changes=serializer.validated_data)
        return Response(MonitorSerializer(monitor).data)

    def destroy(self, request, pk):
        self._require_empty_body(request)
        delete_monitor(owner=request.user, pk=pk)
        return Response(status=status.HTTP_204_NO_CONTENT)

    def pause(self, request, pk):
        return self._set_active(request, pk, False)

    def resume(self, request, pk):
        return self._set_active(request, pk, True)

    def _set_active(self, request, pk, active):
        self._require_empty_body(request)
        monitor = set_monitor_active(owner=request.user, pk=pk, active=active)
        return Response(MonitorSerializer(monitor).data)

    @staticmethod
    def _require_empty_body(request):
        if request.data != {}:
            raise exceptions.ValidationError({"non_field_errors": ["Send no fields."]})
