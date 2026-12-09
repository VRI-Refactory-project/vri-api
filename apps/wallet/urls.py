from django.urls import path

from . import views

app_name = "wallet"

urlpatterns = [
    path("", views.WalletView.as_view(), name="wallet"),
    path("payments/", views.PaymentsView.as_view(), name="payments"),
    path(
        "methods/",
        views.PaymentMethodListCreateView.as_view(),
        name="method-list",
    ),
    path(
        "methods/<int:pk>/",
        views.PaymentMethodDetailView.as_view(),
        name="method-detail",
    ),
    path("topups/", views.TopUpCreateView.as_view(), name="topup-create"),
    path(
        "topups/<str:reference>/", views.TopUpDetailView.as_view(), name="topup-detail"
    ),
    path("payouts/", views.PayoutCreateView.as_view(), name="payout-create"),
    path("bank-account/", views.BankAccountView.as_view(), name="bank-account"),
    path(
        "webhooks/flutterwave/",
        views.FlutterwaveWebhookView.as_view(),
        name="flutterwave-webhook",
    ),
]
