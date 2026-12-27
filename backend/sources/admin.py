from django.contrib import admin

from backend.config.admin import DisplayNameAdmin
from backend.sources.models import Source


@admin.register(Source)
class SourceAdmin(DisplayNameAdmin):
    list_display = ("name", "provider", "identity", "status", "active")
    readonly_fields = ("owner", "provider", "identity", "status", "active")
    fields = ("name", *readonly_fields)
