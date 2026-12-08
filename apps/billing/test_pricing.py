"""What a Deaf user's session costs: the pricing model's rules, checked against its price list."""

from datetime import datetime

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from apps.interpreters.models import Specialisation
from apps.service_requests.models import ServiceRequest
from apps.service_requests.test_offers import make_user

from . import pricing

User = get_user_model()


# The subsidised column needs the subsidy switched on (it is off by default until the client confirms it).
@override_settings(SUBSIDY_DISCOUNT_PERCENT=50, SUBSIDY_FREE_MINUTES_PER_MONTH=60)
class PriceListTests(SimpleTestCase):
    """An ordinary session has no free minutes, so a 15, 30 or 60 minute one is a row of the VRI price list."""

    # minutes: (interpreter earns, standard, urgent, specialised, both, interpreter earns with both, subsidised)
    ROWS = {
        15: (25000, 30000, 39000, 36000, 45000, 37500, 15000),
        30: (40000, 48000, 63000, 58000, 72000, 60000, 24000),
        60: (70000, 83000, 108000, 100000, 125000, 105000, 42000),
    }

    def test_every_row_of_the_price_list(self):
        for minutes, row in self.ROWS.items():
            earns, standard, urgent, specialised, both, earns_both, subsidised = row
            with self.subTest(minutes=minutes):
                q = pricing.quote(minutes)
                self.assertEqual(
                    (q.interpreter_earning, q.amount_due, q.platform_fee),
                    (earns, standard, standard - earns),
                )
                self.assertEqual(
                    pricing.quote(minutes, emergency=True).amount_due, urgent
                )
                self.assertEqual(
                    pricing.quote(minutes, specialised=True).amount_due, specialised
                )
                both_q = pricing.quote(minutes, emergency=True, specialised=True)
                self.assertEqual(
                    (both_q.amount_due, both_q.interpreter_earning), (both, earns_both)
                )
                eligible = pricing.quote(minutes, eligible=True)
                self.assertEqual(
                    (
                        eligible.amount_due,
                        eligible.subsidy_cost,
                        eligible.interpreter_earning,
                    ),
                    (subsidised, standard - subsidised, earns),
                )

    def test_an_emergency_adds_30_percent_and_the_interpreter_keeps_their_share_of_it(
        self,
    ):
        q = pricing.quote(30, emergency=True)
        self.assertEqual((q.amount_due, q.interpreter_earning), (63000, 52000))

    def test_longer_sessions_cost_less_per_minute(self):
        per_minute = [pricing.quote(m).amount_due / m for m in (15, 30, 60)]
        self.assertEqual(per_minute, sorted(per_minute, reverse=True))
        self.assertLess(per_minute[2], 1400)  # about 1,383 an hour

    def test_a_length_between_two_rows_is_in_proportion(self):
        q = pricing.quote(45)  # halfway between 40,000 (30 min) and 70,000 (60 min)
        self.assertEqual((q.interpreter_earning, q.amount_due), (55000, 65000))
        q = pricing.quote(31)
        self.assertEqual((q.interpreter_earning, q.amount_due), (41000, 49000))

    def test_under_15_minutes_runs_from_zero(self):
        q = pricing.quote(5)  # a third of the 15 minute row
        self.assertEqual(q.interpreter_earning, 8333)

    def test_after_an_hour_the_hourly_rate_carries_on(self):
        q = pricing.quote(90)  # 70,000 an hour, so 105,000
        self.assertEqual((q.interpreter_earning, q.amount_due), (105000, 124000))

    def test_the_price_never_goes_down_as_a_session_gets_longer(self):
        previous = 0
        for minutes in range(1, 241):
            price = pricing.quote(minutes).amount_due
            self.assertGreaterEqual(price, previous, minutes)
            previous = price

    def test_the_price_is_never_below_what_the_interpreter_earns(self):
        for minutes in range(1, 241):
            q = pricing.quote(minutes)
            self.assertGreaterEqual(q.amount_due, q.interpreter_earning, minutes)

    def test_prices_are_rounded_up_to_the_nearest_1000(self):
        for minutes in (7, 13, 29, 47, 91):
            self.assertEqual(pricing.quote(minutes).amount_due % 1000, 0)

    @override_settings(PRICING_EARNINGS_BY_LENGTH="30:40000")
    def test_the_rows_come_from_the_setting(self):
        self.assertEqual(pricing.quote(60).interpreter_earning, 80000)


class FreeMinutesTests(SimpleTestCase):
    """The first 5 minutes are free, but only in a person's first session."""

    def test_a_first_session_within_the_first_5_minutes_costs_nothing_but_the_interpreter_is_paid(
        self,
    ):
        q = pricing.quote(4, first_session=True)
        self.assertEqual((q.billable_minutes, q.amount_due, q.session_value), (0, 0, 0))
        self.assertEqual((q.interpreter_earning, q.free_cost), (6667, 6667))

    def test_exactly_5_minutes_is_still_free_in_a_first_session(self):
        self.assertEqual(pricing.quote(5, first_session=True).amount_due, 0)

    def test_billing_starts_at_minute_6_in_a_first_session(self):
        q = pricing.quote(6, first_session=True)
        self.assertEqual((q.free_minutes, q.billable_minutes), (5, 1))
        self.assertGreater(q.amount_due, 0)

    def test_a_first_30_minute_session_is_billed_for_25_minutes(self):
        q = pricing.quote(30, first_session=True)
        self.assertEqual(
            (q.free_minutes, q.billable_minutes, q.paid_minutes), (5, 25, 25)
        )
        # The 25 billed minutes are priced like a 25 minute session: 35,000 earned, so 42,000.
        self.assertEqual(q.amount_due, 42000)
        # The interpreter is paid for all 30 minutes; the 5 free ones cost the platform, once per person.
        self.assertEqual((q.interpreter_earning, q.free_cost), (40000, 5000))
        self.assertEqual(q.platform_fee, 42000 - 35000)
        # What the platform nets: the fee on the 25 billed minutes, less the free minutes it covered.
        self.assertEqual(
            q.amount_due - q.interpreter_earning, q.platform_fee - q.free_cost
        )

    def test_every_later_session_is_billed_from_the_first_minute(self):
        q = pricing.quote(4)
        self.assertEqual((q.free_minutes, q.billable_minutes, q.free_cost), (0, 4, 0))
        self.assertGreater(q.amount_due, 0)

    def test_a_later_30_minute_session_leaves_the_platform_its_fee(self):
        q = pricing.quote(30)
        self.assertEqual(
            (q.amount_due, q.interpreter_earning, q.platform_fee), (48000, 40000, 8000)
        )

    def test_nothing_is_negative_for_zero_or_bad_minutes(self):
        self.assertEqual(pricing.quote(0).amount_due, 0)
        self.assertEqual(pricing.quote(-3).minutes, 0)


# The subsidy is off by default until the client confirms it; these tests switch it on.
@override_settings(SUBSIDY_DISCOUNT_PERCENT=50, SUBSIDY_FREE_MINUTES_PER_MONTH=60)
class SubsidyAllowanceTests(SimpleTestCase):
    def test_the_free_allowance_is_used_before_the_discount(self):
        # 35 minutes: 5 free, 30 billable; 20 of those are still covered by the month's allowance.
        q = pricing.quote(
            35, first_session=True, eligible=True, subsidy_minutes_left=20
        )
        self.assertEqual(
            (q.billable_minutes, q.subsidised_minutes, q.paid_minutes), (30, 20, 10)
        )
        # 10 minutes at the standard price, then half off.
        self.assertEqual(q.amount_due, pricing.quote(10).amount_due // 2)
        self.assertEqual(q.subsidy_cost, q.session_value - q.amount_due)

    def test_an_allowance_that_covers_everything_costs_the_person_nothing(self):
        q = pricing.quote(
            35, first_session=True, eligible=True, subsidy_minutes_left=60
        )
        self.assertEqual((q.subsidised_minutes, q.amount_due), (30, 0))
        self.assertEqual(q.subsidy_cost, q.session_value)

    def test_someone_not_eligible_gets_no_allowance_even_if_one_is_passed(self):
        q = pricing.quote(35, first_session=True, subsidy_minutes_left=60)
        self.assertEqual((q.subsidised_minutes, q.amount_due), (0, q.session_value))


class KindOfSessionTests(SimpleTestCase):
    def test_medical_and_legal_are_specialised_general_and_other_are_not(self):
        self.assertTrue(pricing.is_specialised(Specialisation.MEDICAL))
        self.assertTrue(pricing.is_specialised(Specialisation.LEGAL))
        self.assertFalse(pricing.is_specialised(Specialisation.GENERAL))
        self.assertFalse(pricing.is_specialised(Specialisation.OTHER))


class EligibilityTests(TestCase):
    def joined(self, when):
        user = make_user(User.Role.DEAF_HOH)
        user.date_joined = timezone.make_aware(when)
        return user

    @override_settings(BILLING_START_DATE="", SUBSIDY_OFFER_DAYS=15)
    def test_nobody_is_eligible_until_charging_has_a_start_date(self):
        self.assertIsNone(pricing.offer_ends_at())
        self.assertFalse(pricing.is_eligible(self.joined(datetime(2026, 12, 1, 9))))

    @override_settings(BILLING_START_DATE="2026-12-10", SUBSIDY_OFFER_DAYS=15)
    def test_people_who_registered_by_the_end_of_the_first_15_days_are_eligible(self):
        self.assertTrue(
            pricing.is_eligible(self.joined(datetime(2026, 11, 1, 9)))
        )  # before billing
        self.assertTrue(
            pricing.is_eligible(self.joined(datetime(2026, 12, 24, 23, 59)))
        )  # last day
        self.assertFalse(
            pricing.is_eligible(self.joined(datetime(2026, 12, 25, 0, 0)))
        )  # after

    @override_settings(BILLING_START_DATE="2026-12-10", SUBSIDY_OFFER_DAYS=15)
    def test_the_offer_ends_at_the_start_of_the_day_after_the_15th(self):
        ends = pricing.offer_ends_at()
        self.assertEqual(
            (ends.year, ends.month, ends.day, ends.hour), (2026, 12, 25, 0)
        )


class FirstSessionTests(TestCase):
    def finished(self, user):
        return ServiceRequest.objects.create(
            requester=user, status=ServiceRequest.Status.COMPLETED
        )

    def test_someone_with_no_completed_session_is_on_their_first(self):
        self.assertTrue(pricing.is_first_session(make_user(User.Role.DEAF_HOH)))

    def test_the_session_being_priced_does_not_count_against_itself(self):
        user = make_user(User.Role.DEAF_HOH)
        session = self.finished(user)
        self.assertFalse(pricing.is_first_session(user))
        self.assertTrue(pricing.is_first_session(user, session))

    def test_a_second_session_is_not_the_first(self):
        user = make_user(User.Role.DEAF_HOH)
        self.finished(user)
        second = self.finished(user)
        self.assertFalse(pricing.is_first_session(user, second))

    def test_someone_elses_sessions_and_unfinished_ones_do_not_count(self):
        user = make_user(User.Role.DEAF_HOH)
        self.finished(make_user(User.Role.DEAF_HOH))
        ServiceRequest.objects.create(
            requester=user, status=ServiceRequest.Status.CANCELLED
        )
        self.assertTrue(pricing.is_first_session(user))
