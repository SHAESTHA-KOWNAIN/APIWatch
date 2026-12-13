from rest_framework import serializers

from .models import EDITABLE_FIELDS, Monitor


class MonitorSerializer(serializers.ModelSerializer):
    # Preserve URL and status syntax for the strict Batch A validators.
    url = serializers.CharField(trim_whitespace=False)
    expected_status_codes = serializers.CharField(
        max_length=100, required=False, trim_whitespace=False,
    )

    class Meta:
        model = Monitor
        read_only_fields = (
            "id", "http_method", "is_active", "config_version", "current_status",
            "last_checked_at", "next_check_at", "created_at", "updated_at",
        )
        fields = (
            "name", "url", "interval_minutes", "timeout_seconds", "expected_status_codes",
            "max_redirects", "retry_count", "retry_delay_seconds",
        ) + read_only_fields

    def to_internal_value(self, data):
        if isinstance(data, dict) and data.keys() - EDITABLE_FIELDS:
            raise serializers.ValidationError({
                "non_field_errors": ["Remove read-only or unsupported fields. Method is fixed to GET."],
            })
        if isinstance(data, dict):
            for field, value in data.items():
                if field in ("name", "url", "expected_status_codes"):
                    if isinstance(value, str):
                        continue
                    raise serializers.ValidationError({field: ["Enter a string."]})
                if type(value) is not int:
                    raise serializers.ValidationError({field: ["Enter an integer."]})
        return super().to_internal_value(data)
