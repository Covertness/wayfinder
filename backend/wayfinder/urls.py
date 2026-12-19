# urls.py

# Django
from django.urls import path, include
from .two_factor import TwoFactorView
from .chat import ChatJobView, ChatView


# Local App
from .views import (
    ActivityHistoryView,
    OverlandView,
    TripsView,
    TokenView,
    UserSettingsView,
    VisitsView,
)


urlpatterns = [
    path("overland/", OverlandView.as_view(), name="overland"),
    path("token/", TokenView.as_view(), name="token"),
    path("visits/", VisitsView.as_view(), name="visits"),
    path("trips/", TripsView.as_view(), name="trips"),
    path("activity/history/", ActivityHistoryView.as_view(), name="activity-history"),
    path("settings/", UserSettingsView.as_view(), name="user-settings"),
    path("settings/two-factor/", TwoFactorView.as_view(), name="two-factor"),
    path("chat/", ChatView.as_view(), name="chat"),
    path("chat/<uuid:job_id>/", ChatJobView.as_view(), name="chat-job"),
]
