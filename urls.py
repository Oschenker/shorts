from django.urls import path

from shorts.views import WebhookView

app_name = "shorts"

urlpatterns = [
    path("webhook/", WebhookView.as_view(), name="webhook"),
]
