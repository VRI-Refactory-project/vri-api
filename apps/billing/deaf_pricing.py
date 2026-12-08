"""What a Deaf user pays for their own sessions: the Starter price per minute, with free trial calls.

- Every paid minute costs the default plan's (Starter's) price per minute. Deaf users have no monthly
  packages.
- Every Deaf user gets BILLING_TRIAL_CALLS free trial calls, once, each free up to BILLING_TRIAL_CALL_MINUTES.
- The interpreter earns INTERPRETER_RATE_PER_MINUTE for every minute, free or paid.
"""

from dataclasses import dataclass

from django.conf import settings
from django.db.models import Count

from .models import SessionCharge
from .services import default_plan


def rate_per_minute():
    """The Starter price per minute (0 if there is no default plan)."""
    plan = default_plan()
    return plan.rate_per_minute if plan else 0


def trial_calls_used(user):
    return (
        SessionCharge.objects.filter(deaf_user=user, payer=SessionCharge.Payer.DEAF_USER, trial=True).aggregate(
            n=Count("id")
        )["n"]
        or 0
    )


def trial_calls_left(user):
    return max(0, settings.BILLING_TRIAL_CALLS - trial_calls_used(user))


@dataclass(frozen=True)
class Price:
    minutes: int
    trial: bool
    free_minutes: int  # the free trial minutes
    paid_minutes: int  # charged at the Starter price per minute
    rate: int
    amount_due: int
    interpreter_earning: int  # every minute, at the flat interpreter rate
    free_cost: int  # what the interpreter earns for the free minutes, covered by the platform
    platform_fee: int  # what is left of the amount due after the interpreter's pay for those minutes


def price(user, minutes):
    """What a Deaf user's session of `minutes` costs."""
    minutes = max(0, int(minutes))
    trial = trial_calls_left(user) > 0
    free = min(minutes, settings.BILLING_TRIAL_CALL_MINUTES) if trial else 0
    paid = minutes - free
    rate = rate_per_minute()
    due = paid * rate
    pay = settings.INTERPRETER_RATE_PER_MINUTE
    return Price(
        minutes=minutes,
        trial=trial,
        free_minutes=free,
        paid_minutes=paid,
        rate=rate,
        amount_due=due,
        interpreter_earning=minutes * pay,
        free_cost=free * pay,
        platform_fee=max(0, due - paid * pay),
    )
