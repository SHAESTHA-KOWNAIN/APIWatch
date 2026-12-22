
from django.contrib import admin
from django.urls import include, path
from incidents.views import IncidentHistory


urlpatterns = [
    path("admin/", admin.site.urls),
    path("api/auth/", include("accounts.urls")),
    path("api/monitors/", include("monitors.urls")),
    path("api/incidents/", IncidentHistory.as_view()),
    path("api/monitors/<int:pk>/incidents/", IncidentHistory.as_view()),
]
