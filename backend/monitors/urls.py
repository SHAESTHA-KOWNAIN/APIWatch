from django.urls import path

from .views import MonitorViewSet


urlpatterns = [
    path("", MonitorViewSet.as_view({"get": "list", "post": "create"})),
    path("<int:pk>/", MonitorViewSet.as_view({
        "get": "retrieve", "patch": "partial_update", "delete": "destroy",
    })),
    path("<int:pk>/pause", MonitorViewSet.as_view({"post": "pause"})),
    path("<int:pk>/resume", MonitorViewSet.as_view({"post": "resume"})),
]
