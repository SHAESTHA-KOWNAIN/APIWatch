
from django.contrib import admin
from django.urls import include, path
from incidents.views import IncidentHistory
from analytics.views import DashboardSummary, MetricsView, RecentRuns
from status.views import PublicStatus, StatusPageDetail, StatusPages


urlpatterns = [
    path("admin/", admin.site.urls),
    path("api/auth/", include("accounts.urls")),
    path("api/monitors/", include("monitors.urls")),
    path("api/incidents/", IncidentHistory.as_view()),
    path("api/monitors/<int:pk>/incidents/", IncidentHistory.as_view()),
    path("api/monitors/<int:pk>/metrics/", MetricsView.as_view()),
    path("api/monitors/<int:pk>/runs/", RecentRuns.as_view()),
    path("api/dashboard/summary", DashboardSummary.as_view()),
    path("api/status-pages/", StatusPages.as_view()),
    path("api/status-pages/<int:pk>/", StatusPageDetail.as_view()),
    path("api/public/status/<slug:slug>", PublicStatus.as_view()),
]
