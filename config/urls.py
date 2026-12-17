from django.contrib import admin
from django.urls import path

from core.views import healthcheck
from core import dashboard as ui

urlpatterns = [
    path("", ui.openings, name="openings"),
    path("scan/", ui.start_run, name="start_run"),
    path("scan/status/", ui.status, name="scan_status"),
    path("openings/<int:pk>/", ui.job_detail, name="detail"),
    path("openings/<int:pk>/qwen-review/", ui.qwen_review, name="qwen_review"),
    path("openings/<int:pk>/hide/", ui.hide_opening, name="hide_opening"),
    path("openings/<int:pk>/delete/", ui.decline_opening, name="decline_opening"),
    path("hidden/", ui.hidden_items, name="hidden_items"),
    path("hidden/<int:pk>/", ui.change_dismissal, name="change_dismissal"),
    path("openings/<int:pk>/approve/", ui.approve, name="approve"),
    path("openings/<int:pk>/record/", ui.record_applied, name="record_applied"),
    path("tracking/", ui.track, name="tracking"),
    path("tracking/<int:pk>/update/", ui.update_app, name="update_app"),
    path("gmail/connect/", ui.gmail_connect, name="gmail_connect"),
    path("gmail/callback/", ui.gmail_callback, name="gmail_callback"),
    path("gmail/sync/", ui.gmail_sync, name="gmail_sync"),
    path("assets/<str:filename>", ui.asset, name="asset"),
    path("admin/", admin.site.urls),
    path("healthz/", healthcheck, name="healthcheck"),
]

