from django.contrib import admin

from backend.config.admin import OperationalRecordAdmin
from backend.policies.models import Grant, SourcePolicy


@admin.register(SourcePolicy)
class SourcePolicyAdmin(OperationalRecordAdmin):
    list_display = ("consumer", "source")


@admin.register(Grant)
class GrantAdmin(OperationalRecordAdmin):
    list_display = ("policy", "location", "operations")
    list_select_related = ("policy",)
