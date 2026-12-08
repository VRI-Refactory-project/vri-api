"""Deaf users pay the Starter price per minute, after their free trial calls."""

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.service_requests.test_offers import make_user

from . import deaf_pricing
from .models import Plan, SessionCharge

User = get_user_model()

PRICING = dict(BILLING_TRIAL_CALLS=5, BILLING_TRIAL_CALL_MINUTES=10, INTERPRETER_RATE_PER_MINUTE=300)


def use_trial_calls(user, count=5):
    """Record `count` trial calls for `user` long ago, without real sessions."""
    from apps.service_requests.models import ServiceRequest

    for _ in range(count):
        request = ServiceRequest.objects.create(requester=user, status=ServiceRequest.Status.COMPLETED)
        SessionCharge.objects.create(
            service_request=request,
            payer=SessionCharge.Payer.DEAF_USER,
            deaf_user=user,
            ended_at=timezone.now() - timedelta(days=400),
            minutes=1,
            trial=True,
            interpreter_rate=300,
        )


@override_settings(**PRICING)
class PriceTests(TestCase):
    def setUp(self):
        self.user = make_user(User.Role.DEAF_HOH)

    def test_every_minute_is_charged_at_the_starter_price(self):
        use_trial_calls(self.user)
        p = deaf_pricing.price(self.user, 30)
        self.assertEqual((p.rate, p.paid_minutes, p.amount_due), (400, 30, 12000))
        self.assertEqual((p.interpreter_earning, p.platform_fee), (9000, 3000))

    def test_the_rate_follows_the_starter_plan(self):
        use_trial_calls(self.user)
        Plan.objects.filter(name="Starter").update(rate_per_minute=450)
        self.assertEqual(deaf_pricing.price(self.user, 10).amount_due, 4500)

    def test_a_trial_call_is_free_for_its_first_10_minutes(self):
        p = deaf_pricing.price(self.user, 25)
        self.assertTrue(p.trial)
        self.assertEqual((p.free_minutes, p.paid_minutes, p.amount_due), (10, 15, 6000))
        self.assertEqual((p.interpreter_earning, p.free_cost), (25 * 300, 10 * 300))

    def test_a_short_trial_call_costs_nothing(self):
        p = deaf_pricing.price(self.user, 8)
        self.assertEqual((p.free_minutes, p.amount_due), (8, 0))

    def test_five_trial_calls_then_none(self):
        self.assertEqual(deaf_pricing.trial_calls_left(self.user), 5)
        use_trial_calls(self.user, 5)
        self.assertEqual(deaf_pricing.trial_calls_left(self.user), 0)
        self.assertFalse(deaf_pricing.price(self.user, 5).trial)
