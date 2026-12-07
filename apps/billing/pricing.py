"""What a Deaf user's own session costs, worked out from the VRI pricing model. Nothing here touches the
database or a payment provider: it takes minutes and says what each side gets and pays.

The rules, in the order they apply:
1. The first ``SESSION_FREE_MINUTES`` (5) of a person's FIRST session are free, as a welcome offer. Billing
   starts at minute 6 of that session. Every later session is billed from minute 1.
2. The billed minutes are priced from the VRI price list (``PRICING_EARNINGS_BY_LENGTH``: what the interpreter
   earns for a 15, 30 and 60 minute session). A length between two rows is worked out in proportion, and past
   the last row the last row's per-minute rate carries on. The price is that earning plus the platform fee
   (a share of the total price), rounded UP to ``PRICING_ROUND_UP_TO``. Longer sessions cost less per minute.
3. An emergency adds the urgent surcharge and a medical or legal session adds the
   specialised one. Both can apply and they add together. The interpreter keeps the surcharge on their share.
4. An eligible person (registered during the offer) first uses up their free subsidised minutes for the
   month, then pays a discounted price. The subsidy is funded by someone else, so interpreters are paid in full.

The interpreter is paid for the whole session, including the free minutes: the platform covers the
difference (``free_cost``), which happens once per person.
"""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal

from django.conf import settings
from django.utils import timezone

from apps.interpreters.models import Specialisation
from apps.service_requests.models import ServiceRequest


@dataclass(frozen=True)
class Quote:
    minutes: int  # how long the session lasted
    free_minutes: int  # the welcome minutes of a person's first session
    billable_minutes: int  # the rest
    subsidised_minutes: int  # billable minutes covered by the monthly free allowance
    paid_minutes: int  # billable minutes the person pays for
    interpreter_earning: int  # what the interpreter is paid for the whole session
    session_value: int  # the full price of the billable minutes, before any subsidy
    subsidy_cost: int  # the part of that paid by the funder instead of the person
    amount_due: int  # what the person pays
    platform_fee: (
        int  # session_value minus what the interpreter earns for the billable minutes
    )
    free_cost: (
        int  # what the interpreter earns for the free minutes, covered by the platform
    )


def _percent(name):
    return Decimal(getattr(settings, name)) / 100


def _round_up(value):
    step = Decimal(settings.PRICING_ROUND_UP_TO)
    return int((value / step).to_integral_value(rounding=ROUND_CEILING) * step)


def _earning_rows():
    """The price list's rows as (minutes, interpreter earning), shortest first, e.g. 15:25000,30:40000,60:70000."""
    rows = []
    for part in str(settings.PRICING_EARNINGS_BY_LENGTH).split(","):
        minutes, earning = part.strip().split(":")
        rows.append((int(minutes), Decimal(earning)))
    return sorted(rows)


def _list_earning(minutes):
    """What the interpreter earns for a session this long, read off the price list. Between two rows it is in
    proportion; before the first row it runs from zero; after the last row the last row's rate carries on."""
    rows = _earning_rows()
    last_minutes, last_earning = rows[-1]
    if minutes >= last_minutes:
        return last_earning / last_minutes * minutes
    before_minutes, before_earning = 0, Decimal(0)
    for row_minutes, row_earning in rows:
        if minutes <= row_minutes:
            share = Decimal(minutes - before_minutes) / (row_minutes - before_minutes)
            return before_earning + (row_earning - before_earning) * share
        before_minutes, before_earning = row_minutes, row_earning
    return last_earning  # not reached


def _earning(minutes, surcharge):
    """What the interpreter is paid for a session this long, to the nearest UGX, with any surcharge."""
    return int(
        (_list_earning(minutes) * (1 + surcharge)).to_integral_value(
            rounding=ROUND_HALF_UP
        )
    )


def _price(minutes, surcharge):
    """The standard price of these minutes: the earning plus the platform fee, rounded up, then the surcharge."""
    if minutes <= 0:
        return 0
    base = Decimal(_earning(minutes, 0))
    standard = _round_up(base / (1 - _percent("PRICING_PLATFORM_FEE_PERCENT")))
    return _round_up(Decimal(standard) * (1 + surcharge))


def _discounted(price):
    return _round_up(Decimal(price) * (1 - _percent("SUBSIDY_DISCOUNT_PERCENT")))


def quote(
    minutes,
    *,
    first_session=False,
    emergency=False,
    specialised=False,
    eligible=False,
    subsidy_minutes_left=0,
):
    """The price of a session that lasted ``minutes``. ``first_session`` is True for a person's very first
    session, which starts with free minutes. ``subsidy_minutes_left`` is how much of the person's free monthly
    allowance is still unused (it only counts when ``eligible``)."""
    minutes = max(0, int(minutes))
    surcharge = Decimal(0)
    if emergency:
        surcharge += _percent("PRICING_URGENT_SURCHARGE_PERCENT")
    if specialised:
        surcharge += _percent("PRICING_SPECIALISED_SURCHARGE_PERCENT")

    free = min(minutes, settings.SESSION_FREE_MINUTES) if first_session else 0
    billable = minutes - free
    subsidised = min(billable, max(0, subsidy_minutes_left)) if eligible else 0
    paid = billable - subsidised

    value = _price(billable, surcharge)
    due = _price(paid, surcharge)
    if eligible:
        due = _discounted(due)
    return Quote(
        minutes=minutes,
        free_minutes=free,
        billable_minutes=billable,
        subsidised_minutes=subsidised,
        paid_minutes=paid,
        interpreter_earning=_earning(minutes, surcharge),
        session_value=value,
        subsidy_cost=value - due,
        amount_due=due,
        platform_fee=value - _earning(billable, surcharge),
        free_cost=_earning(minutes, surcharge) - _earning(billable, surcharge),
    )


def is_first_session(user, session=None):
    """True if the person has no earlier completed session. Pass the session being priced so it is not counted."""
    earlier = ServiceRequest.objects.filter(
        requester=user, status=ServiceRequest.Status.COMPLETED
    )
    if session is not None:
        earlier = earlier.exclude(pk=session.pk)
    return not earlier.exists()


SPECIALISED_KINDS = (Specialisation.MEDICAL, Specialisation.LEGAL)


def is_specialised(specialisation):
    """Medical and legal sessions carry the specialised surcharge. General and "other" sessions do not."""
    return specialisation in SPECIALISED_KINDS


# --- who is eligible for the subsidy ---


def offer_ends_at():
    """The moment the subsidy offer closes (the end of the last day), or None until charging has a start date."""
    start = settings.BILLING_START_DATE
    if not start:
        return None
    day = date.fromisoformat(str(start)) + timedelta(days=settings.SUBSIDY_OFFER_DAYS)
    return timezone.make_aware(datetime.combine(day, time.min))


def is_eligible(user):
    """True for a Deaf user who registered no later than the end of the offer. Anyone who joins after it,
    or any time before charging has a start date, is not eligible."""
    ends = offer_ends_at()
    return bool(ends and user.date_joined < ends)
