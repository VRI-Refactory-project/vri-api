"""Taking a Deaf user's money for a finished session.

The person agreed once (PaymentMethod.auto_charge_accepted_at) that their selected number is charged when a
session ends, so nothing is asked per session. A provider here only has to turn "charge this number this
amount" into success or failure. We never see or keep a PIN: the person approves on their own phone.

``SESSION_PAYMENT_PROVIDER`` picks the provider: "" leaves every charge waiting, "fake" is for testing.
"""

from dataclasses import dataclass

from django.conf import settings


@dataclass
class Result:
    ok: bool
    provider_ref: str = ""
    message: str = ""


class FakeProvider:
    """No money moves. A number ending in 0000 is declined, so a failed payment can be tested."""

    def charge(self, *, phone, network, amount, reference):
        if str(phone).endswith("0000"):
            return Result(False, message="Declined (test number)")
        return Result(True, provider_ref=f"fake-{reference}")


def get_provider():
    name = settings.SESSION_PAYMENT_PROVIDER
    if name == "fake":
        return FakeProvider()
    return None
