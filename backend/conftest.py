from unittest.mock import Mock

import pytest


@pytest.fixture(autouse=True)
def alert_broker(monkeypatch):
    """Never publish test-database alert IDs to the development worker."""
    from alerts.tasks import send_alert

    broker = Mock()
    monkeypatch.setattr(send_alert, "apply_async", broker)
    return broker
