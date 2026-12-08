from django.contrib import admin

from .models import CheckItem, Inspection


@admin.register(CheckItem)
class CheckItemAdmin(admin.ModelAdmin):
    list_display = ('order', 'category', 'name', 'command', 'criteria', 'active')
    list_display_links = ('name',)
    list_editable = ('order', 'active')
    list_filter = ('category', 'active')


@admin.register(Inspection)
class InspectionAdmin(admin.ModelAdmin):
    list_display = ('title', 'customer', 'service_name', 'cycle', 'period', 'status', 'author', 'locked')
    list_filter = ('status', 'cycle')
    search_fields = ('title', 'doc_no', 'service_name', 'customer__name')
