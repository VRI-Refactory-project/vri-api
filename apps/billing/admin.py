from django.contrib import admin

from .models import BillingDetails, Invoice, InvoiceLine, Plan, SessionCharge, Subscription


@admin.register(Plan)
class PlanAdmin(admin.ModelAdmin):
    list_display = ("name", "minutes_per_month", "monthly_price", "annual_price", "is_active", "sort_order")


@admin.register(Subscription)
class SubscriptionAdmin(admin.ModelAdmin):
    list_display = ("institution", "plan", "billing_period", "status", "current_period_end")
    list_filter = ("status", "billing_period")
    readonly_fields = [f.name for f in Subscription._meta.fields]

    def has_add_permission(self, request):
        return False


class InvoiceLineInline(admin.TabularInline):
    model = InvoiceLine
    extra = 0
    can_delete = False
    readonly_fields = ("description", "quantity", "unit_price", "amount")


@admin.register(Invoice)
class InvoiceAdmin(admin.ModelAdmin):
    """Read-only: invoices are issued, paid and cancelled from the Billing page, never edited here."""

    list_display = ("number", "institution", "status", "total", "issued_at", "due_date")
    list_filter = ("status",)
    search_fields = ("number", "institution__organisation_name")
    inlines = [InvoiceLineInline]
    readonly_fields = [f.name for f in Invoice._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


admin.site.register(BillingDetails)


@admin.register(SessionCharge)
class SessionChargeAdmin(admin.ModelAdmin):
    """Read-only: written once when a session ends (charging.py)."""

    list_display = ("service_request", "institution", "minutes", "emergency", "interpreter_earning", "ended_at")
    list_filter = ("payer", "emergency")
    search_fields = ("institution__organisation_name",)
    readonly_fields = [f.name for f in SessionCharge._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
