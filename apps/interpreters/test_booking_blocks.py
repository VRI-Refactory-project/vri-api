"""A long booking is split into blocks of at most 2 hours, each with its own interpreter."""

from datetime import time, timedelta

from django.test import override_settings
from django.urls import reverse
from rest_framework import status

from apps.interpreters import scheduling
from apps.interpreters.models import ScheduledSession as Booking
from apps.interpreters.models import ScheduledSessionOffer
from apps.interpreters.test_scheduling import SchedulingBase, User, free_interpreter
from apps.service_requests.test_offers import make_user


def book_raw(test, duration, at=time(8, 0)):
    return test.client.post(
        reverse("interpreters:schedule-session"),
        {
            "date": str(test.day),
            "time": at.strftime("%H:%M"),
            "duration": duration,
            "session_type": "conferences",
        },
        format="json",
    )


class SplitIntoBlocksTests(SchedulingBase):
    def test_a_short_booking_is_one_block(self):
        self.assertEqual(scheduling.split_into_blocks(self.day, time(10, 0), 90), [(self.day, time(10, 0), 90)])

    def test_exactly_two_hours_is_one_block(self):
        self.assertEqual(len(scheduling.split_into_blocks(self.day, time(10, 0), 120)), 1)

    def test_four_hours_is_two_blocks_of_two_hours(self):
        blocks = scheduling.split_into_blocks(self.day, time(10, 0), 240)
        self.assertEqual(blocks, [(self.day, time(10, 0), 120), (self.day, time(12, 0), 120)])

    def test_six_hours_is_three_blocks(self):
        blocks = scheduling.split_into_blocks(self.day, time(8, 0), 360)
        self.assertEqual([b[2] for b in blocks], [120, 120, 120])
        self.assertEqual([b[1] for b in blocks], [time(8, 0), time(10, 0), time(12, 0)])

    def test_a_leftover_becomes_a_shorter_last_block(self):
        blocks = scheduling.split_into_blocks(self.day, time(9, 0), 300)
        self.assertEqual([b[2] for b in blocks], [120, 120, 60])

    def test_blocks_carry_on_past_midnight(self):
        blocks = scheduling.split_into_blocks(self.day, time(22, 0), 240)
        self.assertEqual(blocks[1][0], self.day + timedelta(days=1))
        self.assertEqual(blocks[1][1], time(0, 0))

    @override_settings(BOOKING_BLOCK_MINUTES=60)
    def test_the_block_length_is_a_setting(self):
        self.assertEqual(len(scheduling.split_into_blocks(self.day, time(10, 0), 180)), 3)


class BookingBlocksApiTests(SchedulingBase):
    def test_a_normal_booking_is_unchanged(self):
        response = book_raw(self, 60)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(len(response.data["blocks"]), 1)
        booking = Booking.objects.get(pk=response.data["id"])
        self.assertIsNone(booking.booking_group)
        self.assertEqual((booking.block_number, booking.block_count), (1, 1))

    def test_a_four_hour_booking_makes_two_linked_sessions(self):
        response = book_raw(self, 240)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        blocks = Booking.objects.filter(deaf_user=self.deaf).order_by("time")
        self.assertEqual(blocks.count(), 2)
        first, second = blocks
        self.assertEqual(first.pk, response.data["id"])
        self.assertEqual(first.booking_group, second.booking_group)
        self.assertIsNotNone(first.booking_group)
        self.assertEqual((first.block_number, first.block_count, first.duration), (1, 2, 120))
        self.assertEqual((second.block_number, second.block_count, second.duration), (2, 2, 120))
        self.assertEqual(second.time, time(10, 0))
        self.assertEqual([b["block_number"] for b in response.data["blocks"]], [1, 2])

    def test_a_six_hour_event_makes_three_sessions_with_the_same_type(self):
        book_raw(self, 360)
        blocks = Booking.objects.filter(deaf_user=self.deaf)
        self.assertEqual(blocks.count(), 3)
        self.assertEqual({b.session_type for b in blocks}, {"conferences"})

    def test_each_block_is_offered_to_an_interpreter_on_its_own(self):
        profile = free_interpreter(self.day)
        book_raw(self, 240)
        offered = ScheduledSessionOffer.objects.filter(interpreter=profile).values_list(
            "session__block_number", flat=True
        )
        self.assertCountEqual(offered, [1, 2])

    def test_each_block_can_have_a_different_interpreter(self):
        first_interpreter = free_interpreter(self.day)
        other = free_interpreter(self.day)
        book_raw(self, 240)
        first, second = Booking.objects.filter(deaf_user=self.deaf).order_by("time")
        scheduling.accept_offer(first.pk, first_interpreter)
        scheduling.accept_offer(second.pk, other)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.interpreter, first_interpreter)
        self.assertEqual(second.interpreter, other)

    def test_an_unfilled_block_does_not_stop_the_others(self):
        profile = free_interpreter(self.day)
        book_raw(self, 240)
        first, second = Booking.objects.filter(deaf_user=self.deaf).order_by("time")
        scheduling.accept_offer(first.pk, profile)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.status, Booking.Status.CONFIRMED)
        self.assertEqual(second.status, Booking.Status.PENDING)
        self.assertIsNone(second.interpreter)

    def test_the_whole_span_is_checked_for_a_clash(self):
        self.book(at=time(11, 0), duration=30)
        response = book_raw(self, 240, at=time(10, 0))
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(Booking.objects.filter(deaf_user=self.deaf).count(), 1)

    def test_a_booking_has_a_longest_length(self):
        response = book_raw(self, 13 * 60)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("duration", response.data)

    @override_settings(BOOKING_MAX_MINUTES=480)
    def test_the_longest_length_is_a_setting(self):
        self.assertEqual(book_raw(self, 480).status_code, status.HTTP_201_CREATED)
        self.assertEqual(book_raw(self, 481, at=time(18, 0)).status_code, status.HTTP_400_BAD_REQUEST)


class CancelWholeBookingTests(SchedulingBase):
    def url(self, booking):
        return reverse("interpreters:booked-session-cancel", args=[booking.pk])

    def blocks(self):
        return list(Booking.objects.filter(deaf_user=self.deaf).order_by("time"))

    def test_cancelling_one_block_leaves_the_others(self):
        book_raw(self, 360)
        first = self.blocks()[0]
        response = self.client.post(self.url(first), {}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["cancelled_blocks"], 1)
        self.assertEqual([b.status for b in self.blocks()].count(Booking.Status.CANCELLED), 1)

    def test_cancelling_all_blocks_cancels_every_block(self):
        book_raw(self, 360)
        response = self.client.post(self.url(self.blocks()[1]), {"all_blocks": True}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["cancelled_blocks"], 3)
        self.assertEqual(response.data["id"], self.blocks()[1].pk)
        self.assertTrue(all(b.status == Booking.Status.CANCELLED for b in self.blocks()))

    def test_all_blocks_on_a_normal_booking_cancels_just_it(self):
        booking = self.book()
        response = self.client.post(self.url(booking), {"all_blocks": True}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["cancelled_blocks"], 1)

    def test_already_cancelled_blocks_are_left_alone(self):
        book_raw(self, 240)
        first, second = self.blocks()
        self.client.post(self.url(first), {}, format="json")
        response = self.client.post(self.url(second), {"all_blocks": True}, format="json")
        self.assertEqual(response.data["cancelled_blocks"], 1)

    def test_all_or_nothing_when_a_block_is_inside_the_notice_window(self):
        book_raw(self, 240)
        first = self.blocks()[0]
        with self.assertRaises(scheduling.BookingNotAvailable):
            scheduling.cancel_booking(first.pk, self.deaf, now=first.starts_at - timedelta(hours=2))
        self.assertTrue(all(b.status == Booking.Status.PENDING for b in self.blocks()))

    def test_cancelling_all_blocks_tells_each_confirmed_interpreter(self):
        first_interpreter = free_interpreter(self.day)
        other = free_interpreter(self.day)
        book_raw(self, 240)
        first, second = self.blocks()
        scheduling.accept_offer(first.pk, first_interpreter)
        scheduling.accept_offer(second.pk, other)
        scheduling.cancel_booking(first.pk, self.deaf)
        for who in (first_interpreter, other):
            self.assertTrue(who.user.notifications.filter(title="A booked session was cancelled").exists())

    def test_someone_else_cannot_cancel_it(self):
        book_raw(self, 240)
        stranger = make_user(User.Role.DEAF_HOH)
        with self.assertRaises(scheduling.BookingNotAvailable):
            scheduling.cancel_booking(self.blocks()[0].pk, stranger)


class RescheduleLengthTests(SchedulingBase):
    def test_a_session_cannot_be_stretched_past_one_block(self):
        booking = self.book(duration=60)
        with self.assertRaisesMessage(scheduling.BookingNotAvailable, "at most 2 hours"):
            scheduling.reschedule_session(
                booking.pk, self.deaf, day=self.day + timedelta(days=1), at=time(10, 0), duration=180
            )


@override_settings(INTERPRETER_MAX_MINUTES_PER_DAY=480)
class DailyLimitTests(SchedulingBase):
    """An interpreter is given at most 8 hours of booked sessions a day."""

    def setUp(self):
        super().setUp()
        self.interpreter = free_interpreter(self.day)  # works 08:00-17:00
        for hour in (8, 10, 12, 14):  # four 2-hour blocks: 8 hours
            booking = self.book(at=time(hour, 0), duration=120, session_type="other", by=make_user(User.Role.DEAF_HOH))
            scheduling.accept_offer(booking.pk, self.interpreter)
        self.extra = self.book(at=time(16, 0), duration=60, session_type="other", by=make_user(User.Role.DEAF_HOH))

    def test_eight_hours_are_counted(self):
        self.assertEqual(scheduling.booked_minutes_on(self.interpreter, self.day), 480)
        self.assertTrue(scheduling.over_daily_limit(self.interpreter, self.extra))

    def test_another_day_is_not_affected(self):
        other = self.book(
            at=time(10, 0),
            duration=60,
            session_type="other",
            day=self.day + timedelta(days=1),
            by=make_user(User.Role.DEAF_HOH),
        )
        self.assertFalse(scheduling.over_daily_limit(self.interpreter, other))

    def test_a_full_day_interpreter_is_not_offered_more(self):
        self.assertNotIn(self.interpreter, scheduling.candidates_for(self.extra))
        offered = ScheduledSessionOffer.objects.filter(session=self.extra, interpreter=self.interpreter)
        self.assertFalse(offered.exists())

    def test_under_the_limit_is_fine(self):
        with override_settings(INTERPRETER_MAX_MINUTES_PER_DAY=600):
            self.assertIn(self.interpreter, scheduling.candidates_for(self.extra))

    def test_accepting_past_the_limit_is_refused(self):
        ScheduledSessionOffer.objects.create(
            session=self.extra, interpreter=self.interpreter, offered_at=self.extra.created_at
        )
        with self.assertRaisesMessage(scheduling.BookingNotAvailable, "at most 8 hours"):
            scheduling.accept_offer(self.extra.pk, self.interpreter)

    def test_an_admin_cannot_assign_past_the_limit(self):
        with self.assertRaisesMessage(scheduling.BookingNotAvailable, "at most 8 hours"):
            scheduling.assign_session(self.extra.pk, self.interpreter)
