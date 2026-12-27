from django.contrib import admin

from backend.config.admin import OperationalRecordAdmin
from backend.operations.models import Audit, Command


@admin.register(Audit)
class AuditAdmin(OperationalRecordAdmin):
    list_display = ("created", "integration_id", "operation", "outcome", "revision")


@admin.register(Command)
class CommandAdmin(OperationalRecordAdmin):
    fields = ("id", "channel_id", "integration_id", "action", "state", "updated")
    readonly_fields = fields
    list_display = ("id", "action", "state", "updated")
