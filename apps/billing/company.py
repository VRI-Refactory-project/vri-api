"""SignConnect's own details for invoices, from the server settings, and whether they are still placeholders.

Until the real details are set in the server settings (.env), invoices print the placeholder values below.
They are deliberately obviously fake (zeros, "Bank name"), so they are easy to spot and replace.
"""

from django.conf import settings

PLACEHOLDER_TIN = "1000000000"
PLACEHOLDER_EMAIL = "billing@signconnect.example"
PLACEHOLDER_PHONE = "+256 700 000000"

# (setting, label on the invoice, placeholder printed until the setting is set)
BANK_FIELDS = (
    ("SIGNCONNECT_BANK_NAME", "Bank", "Bank name"),
    ("SIGNCONNECT_BANK_ACCOUNT_NAME", "Account name", "SignConnect"),
    ("SIGNCONNECT_BANK_ACCOUNT_NUMBER", "Account number", "0000000000"),
    ("SIGNCONNECT_BANK_BRANCH", "Branch", "Branch name"),
    ("SIGNCONNECT_BANK_SWIFT", "SWIFT code", "XXXXUGKA"),
)


# The Airtel merchant account institutions can pay to, as (setting, label, placeholder).
AIRTEL_FIELDS = (
    ("SIGNCONNECT_AIRTEL_MERCHANT_NAME", "Merchant name", "SignConnect"),
    ("SIGNCONNECT_AIRTEL_MERCHANT_CODE", "Merchant code", "000000"),
)


def missing_details():
    """The company details that are still placeholders (empty means invoices carry the real details)."""
    missing = []
    if getattr(settings, "SIGNCONNECT_TIN", "") in ("", PLACEHOLDER_TIN):
        missing.append("TIN")
    missing += [label for setting, label, _ in BANK_FIELDS if not getattr(settings, setting, "")]
    if not getattr(settings, "SIGNCONNECT_AIRTEL_MERCHANT_CODE", ""):
        missing.append("Airtel merchant code")
    if getattr(settings, "SIGNCONNECT_BILLING_EMAIL", "") in ("", PLACEHOLDER_EMAIL):
        missing.append("Billing email")
    if getattr(settings, "SIGNCONNECT_PHONE", "") in ("", PLACEHOLDER_PHONE):
        missing.append("Phone")
    return missing


def is_placeholder():
    return bool(missing_details())


def company_details():
    """Everything printed about SignConnect on an invoice."""
    return {
        "name": settings.SIGNCONNECT_COMPANY_NAME,
        "tin": settings.SIGNCONNECT_TIN or PLACEHOLDER_TIN,
        "address": settings.SIGNCONNECT_ADDRESS,
        "email": getattr(settings, "SIGNCONNECT_BILLING_EMAIL", "") or PLACEHOLDER_EMAIL,
        "phone": getattr(settings, "SIGNCONNECT_PHONE", "") or PLACEHOLDER_PHONE,
        "wht_percent": settings.BILLING_WHT_PERCENT,
        "payment_terms_days": settings.BILLING_PAYMENT_TERMS_DAYS,
        "bank": [(label, getattr(settings, setting, "") or placeholder) for setting, label, placeholder in BANK_FIELDS],
        "airtel": [
            (label, getattr(settings, setting, "") or placeholder) for setting, label, placeholder in AIRTEL_FIELDS
        ],
        "placeholder": is_placeholder(),
        "missing": missing_details(),
    }
