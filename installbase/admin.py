from django.contrib import admin
from django.core.exceptions import ValidationError
from django.db.models import Sum
from django.forms.models import BaseInlineFormSet
from .models import (
    IDCLocation,
    Product,
    InstallBaseShelf,
    ShelfDisk,
    InternalDisk,
    SwitchModel,
    ClusterSwitch,
    InstallBase,
    ExpansionHistory,
    Part,
    Issue,
    RMA,
    UserProfile,
    UserRank,
    ChangeLog,
    ActiveIQCluster,
    ActiveIQSystem,
)

# 1. 장비 모델 관리
@admin.register(Product)
class ProductAdmin(admin.ModelAdmin):
    list_display = ("device_type", "lineup", "model_name", "controller_node_count", "unit_height", "max_disk_count")
    list_filter = ("device_type", "lineup")
    search_fields = ("model_name",)


class InstallBaseShelfInline(admin.TabularInline):
    model = InstallBaseShelf
    extra = 0
    show_change_link = True


class InternalDiskInlineFormSet(BaseInlineFormSet):
    def clean(self):
        super().clean()
        if any(self.errors) or not self.instance.product_id:
            return
        total = sum(form.cleaned_data.get('quantity', 0) for form in self.forms if not form.cleaned_data.get('DELETE'))
        if total > self.instance.product.max_disk_count:
            raise ValidationError(f'이 모델의 내장 디스크 최대 수는 {self.instance.product.max_disk_count}장입니다.')


class InternalDiskInline(admin.TabularInline):
    model = InternalDisk
    formset = InternalDiskInlineFormSet
    extra = 0


# 2. 스위치 모델 관리
@admin.register(SwitchModel)
class SwitchModelAdmin(admin.ModelAdmin):
    list_display = ("model_name", "rack_mount_mode", "unit_height", "port_count", "isl_ports")
    list_filter = ("rack_mount_mode",)
    search_fields = ("model_name",)

# 3. 클러스터 스위치 관리
@admin.register(ClusterSwitch)
class ClusterSwitchAdmin(admin.ModelAdmin):
    list_display = ("switch_name_1", "switch_name_2", "switch_model_1", "switch_model_2", "serial_number_1", "serial_number_2")
    search_fields = ("switch_name_1", "switch_name_2", "serial_number_1", "serial_number_2", "switch_model_1__model_name", "switch_model_2__model_name")


# 4. Install Base (핵심)
@admin.register(InstallBase)
class InstallBaseAdmin(admin.ModelAdmin):
    list_display = (
        "customer",
        "cluster_name",
        "service_name",
        "product",
        "service_level",
        "active_iq_enabled",
        "is_switch_connected",
        "maintenance_end",
    )

    list_filter = (
        "service_level",
        "periodic_inspection",
        "is_switch_connected",
        "active_iq_enabled",
    )

    search_fields = (
        "customer",
        "cluster_name",
        "serial_number_1",
        "serial_number_2",
    )

    filter_horizontal = ("assigned_engineers",)
    inlines = (InternalDiskInline, InstallBaseShelfInline)
    readonly_fields = ('internal_disk_count',)

    def save_related(self, request, form, formsets, change):
        super().save_related(request, form, formsets, change)
        form.instance.internal_disk_count = form.instance.internal_disks.aggregate(total=Sum('quantity'))['total'] or 0
        form.instance.save(update_fields=['internal_disk_count'])


class ShelfDiskInline(admin.TabularInline):
    model = ShelfDisk
    extra = 0


@admin.register(InstallBaseShelf)
class InstallBaseShelfAdmin(admin.ModelAdmin):
    list_display = ("install_base", "shelf_id", "product")
    list_filter = ("product",)
    search_fields = ("install_base__cluster_name", "shelf_id", "product__model_name")
    inlines = (ShelfDiskInline,)


@admin.register(ActiveIQCluster)
class ActiveIQClusterAdmin(admin.ModelAdmin):
    list_display = ("cluster_name", "display_name", "synced_at", "install_base")
    search_fields = ("cluster_name", "display_name")


@admin.register(ActiveIQSystem)
class ActiveIQSystemAdmin(admin.ModelAdmin):
    list_display = ("host_name", "serial_number", "cluster")
    search_fields = ("host_name", "serial_number")


# 5. 증설 이력
@admin.register(ExpansionHistory)
class ExpansionHistoryAdmin(admin.ModelAdmin):
    list_display = ("install_base", "expansion_date")
    search_fields = ("install_base__cluster_name",)

# 6. 파트 관리
@admin.register(Part)
class PartAdmin(admin.ModelAdmin):
    list_display = ("part_number", "category", "part_type", "description")
    list_filter = ("category", "part_type")
    search_fields = ("part_number", "description")

# 7. 이슈 관리
@admin.register(Issue)
class IssueAdmin(admin.ModelAdmin):
    list_display = ("title", "target_cluster", "target_node", "issue_type", "status", "issue_date", "case_number")
    list_filter = ("issue_type", "status", "issue_date")
    search_fields = ("title", "content", "case_number", "target_cluster__cluster_name")# 8. RMA 관리
@admin.register(RMA)
class RMAAdmin(admin.ModelAdmin):
    list_display = ("rma_number", "case_number", "part", "part_quantity", "delivery_region", "delivery_date", "return_status")
    list_filter = ("return_required", "is_delayed", "return_status")
    search_fields = ("rma_number", "part__part_number", "case_number__case_number")

# 9. 사용자 프로필 관리
@admin.register(UserProfile)
class UserProfileAdmin(admin.ModelAdmin):
    list_display = ("user", "user_rank", "avatar_seed", "is_resigned", "resigned_date")
    list_filter = ("user_rank", "is_resigned")
    search_fields = ("user__username", "user__last_name", "user__first_name")
    fields = ("user", "user_rank", "avatar_seed", "is_resigned", "resigned_date")
    readonly_fields = ("created_at", "updated_at")


@admin.register(UserRank)
class UserRankAdmin(admin.ModelAdmin):
    list_display = ('name', 'code', 'sort_order')
    search_fields = ('name', 'code')
    ordering = ('sort_order', 'name')


@admin.register(ChangeLog)
class ChangeLogAdmin(admin.ModelAdmin):
    list_display = ('created_at', 'actor', 'action', 'model_name', 'object_label')
    list_filter = ('action', 'model_name')
    search_fields = ('actor__username', 'object_label', 'object_id')
    readonly_fields = ('actor', 'action', 'model_name', 'object_id', 'object_label', 'changes', 'created_at')


from .models import Rack, RackPlacement

@admin.register(Rack)
class RackAdmin(admin.ModelAdmin):
    list_display = ("name", "customer", "location", "total_u", "width_mm", "depth_mm")
    list_filter = ("customer",)
    search_fields = ("name", "location", "customer__name")

@admin.register(RackPlacement)
class RackPlacementAdmin(admin.ModelAdmin):
    list_display = ("rack", "asset", "switch", "switch_member", "shelf", "blank_note", "start_u", "height_u")
    list_filter = ("rack__customer",)
    search_fields = ("rack__name", "asset__cluster_name", "asset__serial_number_1")

admin.site.register(IDCLocation)
