"""The payment provider behind the wallet: Pesapal (MTN and Airtel Money in Uganda).

Everything that talks to Pesapal lives here, so changing provider means changing this one file.
Keys come from the environment (settings.PESAPAL_*), never from the code.
"""

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

import requests
from django.conf import settings

TIMEOUT_SECONDS = 20


class ProviderError(Exception):
    """The provider could not be reached, or answered with something we cannot use."""


class ProviderNotConfigured(ProviderError):
    """No keys are set, so payments are switched off."""


@dataclass
class Charge:
    status: str  # "pending" (waiting for the customer to approve) or "failed"
    provider_ref: str = ""
    message: str = ""
    redirect_url: str = ""  # a payment page to send the customer to (Pesapal)


@dataclass
class Verification:
    status: str  # "successful", "pending" or "failed"
    amount: Decimal = Decimal(0)
    currency: str = ""
    provider_ref: str = ""


class FakeProvider:
    """For testing the wallet only: no money moves and nothing is checked. A top-up is "approved" the moment it
    is asked about. A number ending in 0000 is refused, so a failed top-up can be tried.

    Never switch this on for real users: it adds money to wallets for nothing.
    """

    name = "fake"
    is_configured = True

    def ensure_ready(self):
        pass

    def charge_mobile_money(self, reference, amount, phone, network, email, full_name):
        if str(phone).endswith("0000"):
            return Charge("failed", message="Declined (test number)")
        return Charge("pending", provider_ref=f"fake-{reference}")

    def verify(self, reference):
        from .models import WalletEntry

        entry = WalletEntry.objects.filter(reference=reference).first()
        if entry is None or entry.phone_number.endswith("0000"):
            return Verification("failed")
        return Verification(
            "successful",
            amount=Decimal(entry.amount),
            currency=entry.currency,
            provider_ref=f"fake-{reference}",
        )


class PesapalProvider:
    """Pesapal API 3.0. The customer pays on Pesapal's page; we ask Pesapal what happened."""

    name = "pesapal"

    @property
    def is_configured(self):
        return bool(
            settings.PESAPAL_CONSUMER_KEY
            and settings.PESAPAL_CONSUMER_SECRET
            and settings.PESAPAL_IPN_ID
        )

    def ensure_ready(self):
        if not self.is_configured:
            raise ProviderNotConfigured("Payments are not switched on yet.")

    def _send(self, method, path, token="", **kwargs):
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        try:
            response = requests.request(
                method,
                f"{settings.PESAPAL_BASE_URL.rstrip('/')}{path}",
                headers=headers,
                timeout=TIMEOUT_SECONDS,
                **kwargs,
            )
            body = response.json()
        except (requests.RequestException, ValueError) as error:
            raise ProviderError(
                f"Could not reach the payment provider: {error}"
            ) from None
        if not isinstance(body, dict):
            raise ProviderError("The payment provider sent an unexpected reply.")
        return response, body

    def token(self):
        """A token lasts 5 minutes at most, so we simply ask for a new one each time."""
        _, body = self._send(
            "POST",
            "/api/Auth/RequestToken",
            json={
                "consumer_key": settings.PESAPAL_CONSUMER_KEY,
                "consumer_secret": settings.PESAPAL_CONSUMER_SECRET,
            },
        )
        if not body.get("token"):
            raise ProviderError("The payment provider refused our keys.")
        return body["token"]

    def charge_mobile_money(self, reference, amount, phone, network, email, full_name):
        """Create the order. The customer finishes paying on the page at `redirect_url`."""
        self.ensure_ready()
        first, _, last = (full_name or "").partition(" ")
        response, body = self._send(
            "POST",
            "/api/Transactions/SubmitOrderRequest",
            token=self.token(),
            json={
                "id": reference,
                "currency": "UGX",
                "amount": amount,
                "description": "SignConnect wallet top-up",
                "callback_url": settings.PESAPAL_CALLBACK_URL,
                "notification_id": settings.PESAPAL_IPN_ID,
                "billing_address": {
                    "email_address": email,
                    "phone_number": phone,
                    "country_code": "UG",
                    "first_name": first,
                    "last_name": last,
                },
            },
        )
        tracking_id = body.get("order_tracking_id")
        redirect_url = body.get("redirect_url")
        if response.status_code >= 400 or not tracking_id or not redirect_url:
            return Charge("failed", message="The payment was refused.")
        return Charge(
            "pending", provider_ref=str(tracking_id), redirect_url=str(redirect_url)
        )

    def verify(self, reference):
        """Ask Pesapal about the order we saved for this reference."""
        from .models import WalletEntry

        self.ensure_ready()
        entry = WalletEntry.objects.filter(reference=reference).first()
        if entry is None or not entry.provider_ref:
            return Verification("pending")
        response, body = self._send(
            "GET",
            "/api/Transactions/GetTransactionStatus",
            token=self.token(),
            params={"orderTrackingId": entry.provider_ref},
        )
        # status_code: 0 invalid (not paid yet), 1 completed, 2 failed, 3 reversed
        status = {1: "successful", 2: "failed", 3: "failed"}.get(
            body.get("status_code")
        )
        if response.status_code >= 400 or status is None:
            return Verification("pending")
        if status == "successful" and body.get("merchant_reference") != reference:
            raise ProviderError("The payment provider answered about another order.")
        try:
            amount = Decimal(str(body.get("amount", "0")))
        except InvalidOperation:
            raise ProviderError(
                "The payment provider sent an unusable amount."
            ) from None
        return Verification(
            status=status,
            amount=amount,
            currency=str(body.get("currency", "")),
            provider_ref=entry.provider_ref,
        )


def get_provider():
    """WALLET_PROVIDER picks it: "pesapal" (the real one, off until keys are set) or "fake" (testing only)."""
    if settings.WALLET_PROVIDER == "fake":
        return FakeProvider()
    return PesapalProvider()
