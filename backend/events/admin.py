from django.contrib import admin

from backend.config.admin import OperationalRecordAdmin
from backend.events.models import Subscription


@admin.register(Subscription)
class SubscriptionAdmin(OperationalRecordAdmin):
    list_display = ("integration", "channel", "location", "active")
    exclude = ("secret",)
