from django.urls import path

from . import money_views, one_off_views, views

urlpatterns = [
    # Card G: the landing page's "Book an interpreter" form (no sign-in)
    path("one-off/", one_off_views.OneOffRequestView.as_view(), name="billing-one-off-request"),
    path("one-off/rate/", one_off_views.OneOffRateView.as_view(), name="billing-one-off-rate"),
    path("one-off/booking/<str:code>/", one_off_views.OneOffLinkView.as_view(), name="billing-one-off-link"),
    path("one-off/booking/<str:code>/join/", one_off_views.OneOffJoinView.as_view(), name="billing-one-off-join"),
    path("admin/one-off/", one_off_views.AdminOneOffListView.as_view(), name="billing-admin-one-off"),
    path(
        "admin/one-off/<int:pk>/accept/",
        one_off_views.AdminOneOffAcceptView.as_view(),
        name="billing-admin-one-off-accept",
    ),
    path(
        "admin/one-off/<int:pk>/decline/",
        one_off_views.AdminOneOffDeclineView.as_view(),
        name="billing-admin-one-off-decline",
    ),
    # Institution administrators
    path("plans/", views.PlanListView.as_view(), name="billing-plans"),
    path("subscription/", views.SubscriptionView.as_view(), name="billing-subscription"),
    path("subscription/change/", views.ChangePlanView.as_view(), name="billing-subscription-change"),
    path("subscription/cancel/", views.CancelSubscriptionView.as_view(), name="billing-subscription-cancel"),
    path("subscription/resume/", views.ResumeSubscriptionView.as_view(), name="billing-subscription-resume"),
    path("details/", views.BillingDetailsView.as_view(), name="billing-details"),
    path("usage/", views.UsageView.as_view(), name="billing-usage"),
    path("invoices/", views.InvoiceListView.as_view(), name="billing-invoices"),
    path("invoices/<int:pk>/pdf/", views.InvoicePdfView.as_view(), name="billing-invoice-pdf"),
    path("proforma/", views.ProformaPdfView.as_view(), name="billing-proforma"),
    # Deaf users
    path("my-rate/", views.DeafRateView.as_view(), name="billing-my-rate"),
    # SignConnect administrators
    path("admin/plans/", views.AdminPlanListView.as_view(), name="billing-admin-plans"),
    path("admin/plans/<int:pk>/", views.AdminPlanDetailView.as_view(), name="billing-admin-plan"),
    path("admin/invoices/", views.AdminInvoiceListView.as_view(), name="billing-admin-invoices"),
    path("admin/invoices/<int:pk>/mark-paid/", views.AdminMarkPaidView.as_view(), name="billing-admin-mark-paid"),
    path("admin/invoices/<int:pk>/fdn/", views.AdminRecordFdnView.as_view(), name="billing-admin-fdn"),
    path("admin/invoices/<int:pk>/cancel/", views.AdminCancelInvoiceView.as_view(), name="billing-admin-cancel"),
    path(
        "admin/invoices/<int:pk>/wht-certificate/",
        views.AdminWhtCertificateView.as_view(),
        name="billing-admin-wht-certificate",
    ),
    path("admin/company/", views.AdminCompanyDetailsView.as_view(), name="billing-admin-company"),
    path("admin/money/", money_views.AdminMoneyView.as_view(), name="billing-admin-money"),
    path("admin/money/pool/", money_views.AdminPoolView.as_view(), name="billing-admin-pool"),
    path("admin/money/export/", money_views.AdminMoneyExportView.as_view(), name="billing-admin-money-export"),
    path(
        "admin/money/opening-balance/",
        money_views.AdminOpeningBalanceView.as_view(),
        name="billing-admin-opening-balance",
    ),
    path("admin/money/transfers/", money_views.AdminTransferView.as_view(), name="billing-admin-transfer"),
    path("admin/overview/", money_views.AdminOverviewView.as_view(), name="billing-admin-overview"),
    path(
        "admin/institutions/<int:pk>/credits/",
        money_views.AdminCreditView.as_view(),
        name="billing-admin-credit",
    ),
]
