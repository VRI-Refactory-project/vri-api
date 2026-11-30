"""The administrator's Sessions page: the Upcoming and Past tabs (the Live tab is test_live_sessions.py)."""

import json
from datetime import time, timedelta

from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from apps.institutions.test_sessions import make_staff
from apps.institutions.test_staff import make_institution
from apps.interpreters.models import ScheduledSession
from apps.realtime.models import VideoSession
from apps.service_requests.models import ServiceRequest
from apps.service_requests.services import create_request, respond_to_offer
from apps.service_requests.test_offers import make_interpreter, make_user

User = get_user_model()
Booking = ScheduledSession.Status
UPCOMING_URL = reverse("admin-sessions-upcoming")
PAST_URL = reverse("admin-sessions-past")


def book(user, days, at=time(10, 0), status=Booking.PENDING, **extra):
    return ScheduledSession.objects.create(
        deaf_user=user,
        date=timezone.localdate() + timedelta(days=days),
        time=at,
        duration=45,
        session_type="medical",
        status=status,
        **extra,
    )


def finished_call(requester=None, status=ServiceRequest.Status.COMPLETED, minutes=30, **request_fields):
    """A request an interpreter took, whose call is over."""
    make_interpreter()
    request, _ = create_request(requester=requester or make_user(User.Role.DEAF_HOH), **request_fields)
    respond_to_offer(request.offers.get(), "accept")
    request.refresh_from_db()
    ended = request.assigned_at + timedelta(minutes=minutes)
    ServiceRequest.objects.filter(pk=request.pk).update(status=status, ended_at=ended)
    VideoSession.objects.filter(service_request=request).update(status=VideoSession.Status.ENDED, ended_at=ended)
    request.refresh_from_db()
    return request


class AdminBase(APITestCase):
    def setUp(self):
        self.admin = make_user(User.Role.ADMIN)
        self.client.force_authenticate(self.admin)
        self.deaf = make_user(User.Role.DEAF_HOH)

    def get(self, url, **params):
        response = self.client.get(url, params)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return response.data

    def ids(self, url, **params):
        return [row["id"] for row in self.get(url, **params)["results"]]


class UpcomingTests(AdminBase):
    def test_lists_bookings_that_have_not_started_soonest_first(self):
        later = book(self.deaf, 5)
        sooner = book(self.deaf, 2)
        book(self.deaf, 3, status=Booking.CANCELLED)
        book(self.deaf, -1)  # already happened

        self.assertEqual(self.ids(UPCOMING_URL), [sooner.pk, later.pk])

    def test_a_row_shows_who_when_and_the_interpreter(self):
        interpreter = make_interpreter()
        admin = make_institution("0700000700", "Mulago Hospital")
        nurse = make_staff(admin)
        booking = book(
            nurse,
            2,
            status=Booking.CONFIRMED,
            interpreter=interpreter,
            institution=admin.institution_staff.institution,
        )

        row = self.get(UPCOMING_URL)["results"][0]

        self.assertEqual(row["id"], booking.pk)
        self.assertEqual(row["booked_by"], {"name": nurse.full_name, "role_label": "Institution staff"})
        self.assertEqual(row["institution"], "Mulago Hospital")
        self.assertEqual(row["interpreter"], interpreter.user.full_name)
        self.assertEqual(row["status"], Booking.CONFIRMED)
        self.assertEqual(row["starts_at"], timezone.localtime(booking.starts_at).isoformat())

    def test_filter_by_status(self):
        pending = book(self.deaf, 2)
        book(self.deaf, 3, status=Booking.CONFIRMED, interpreter=make_interpreter())

        self.assertEqual(self.ids(UPCOMING_URL, status="PENDING"), [pending.pk])
        self.assertEqual(self.client.get(UPCOMING_URL, {"status": "LATE"}).status_code, 400)

    def test_search_by_name_or_number(self):
        mine = book(self.deaf, 2)
        other = book(make_user(User.Role.DEAF_HOH), 3)

        self.assertEqual(self.ids(UPCOMING_URL, search=self.deaf.full_name), [mine.pk])
        self.assertEqual(self.ids(UPCOMING_URL, search=f"#{other.pk}"), [other.pk])

    def test_25_to_a_page(self):
        for days in range(1, 28):
            book(make_user(User.Role.DEAF_HOH), days)

        first, second = self.get(UPCOMING_URL), self.get(UPCOMING_URL, page=2)

        self.assertEqual(first["count"], 27)
        self.assertEqual(len(first["results"]), 25)
        self.assertEqual(len(second["results"]), 2)
        self.assertEqual(self.client.get(UPCOMING_URL, {"page": "0"}).status_code, 400)

    def test_only_system_administrators(self):
        self.client.force_authenticate(self.deaf)

        self.assertEqual(self.client.get(UPCOMING_URL).status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.client.get(PAST_URL).status_code, status.HTTP_403_FORBIDDEN)


class PastTests(AdminBase):
    def outcome_of(self, kind, pk):
        rows = self.get(PAST_URL)["results"]
        return next(row for row in rows if row["kind"] == kind and row["id"] == pk)

    def test_a_completed_call_with_its_length_and_no_content(self):
        call = finished_call(self.deaf, minutes=30, description="The patient is in pain")

        row = self.outcome_of("request", call.pk)

        self.assertEqual(row["outcome"], "completed")
        self.assertEqual(row["outcome_label"], "Completed")
        self.assertEqual(row["channel"], "on_demand")
        self.assertEqual(row["duration_minutes"], 30)
        self.assertEqual(row["requested_by"]["name"], self.deaf.full_name)
        self.assertEqual(row["interpreter"], call.interpreter.user.full_name)
        self.assertNotIn("in pain", json.dumps(row))

    def test_how_each_call_ended(self):
        cancelled = finished_call(status=ServiceRequest.Status.CANCELLED)
        failed = finished_call(status=ServiceRequest.Status.FAILED)
        never_connected = finished_call()
        VideoSession.objects.filter(service_request=never_connected).update(status=VideoSession.Status.FAILED)

        self.assertEqual(self.outcome_of("request", cancelled.pk)["outcome"], "cancelled")
        self.assertEqual(self.outcome_of("request", failed.pk)["outcome"], "no_interpreter")
        self.assertEqual(self.outcome_of("request", never_connected.pk)["outcome"], "call_failed")

    def test_bookings_that_never_became_a_call(self):
        cancelled = book(self.deaf, 4, status=Booking.CANCELLED)  # cancelled ahead: in Past already
        nobody_took = book(self.deaf, -2)
        nobody_joined = book(self.deaf, -1, status=Booking.CONFIRMED, interpreter=make_interpreter())
        still_to_come = book(self.deaf, 3)

        self.assertEqual(self.outcome_of("booking", cancelled.pk)["outcome_label"], "Cancelled booking")
        self.assertEqual(self.outcome_of("booking", nobody_took.pk)["outcome"], "no_interpreter")
        self.assertEqual(self.outcome_of("booking", nobody_joined.pk)["outcome"], "missed")
        self.assertNotIn(
            ("booking", still_to_come.pk), [(r["kind"], r["id"]) for r in self.get(PAST_URL)["results"]]
        )

    def test_a_booked_call_nobody_turned_up_to_is_missed(self):
        call = finished_call(self.deaf)
        book(self.deaf, -1, status=Booking.CONFIRMED, service_request=call, no_show="booker")

        row = self.outcome_of("request", call.pk)

        self.assertEqual(row["channel"], "booked")
        self.assertEqual(row["outcome"], "missed")

    def test_open_requests_are_not_past(self):
        make_interpreter()
        waiting, _ = create_request(requester=self.deaf)

        self.assertNotIn(waiting.pk, [r["id"] for r in self.get(PAST_URL)["results"] if r["kind"] == "request"])

    def test_filter_by_outcome_and_search(self):
        done = finished_call(self.deaf)
        finished_call(status=ServiceRequest.Status.CANCELLED)

        self.assertEqual(self.ids(PAST_URL, outcome="completed"), [done.pk])
        self.assertEqual(self.ids(PAST_URL, search=self.deaf.full_name), [done.pk])
        self.assertEqual(self.client.get(PAST_URL, {"outcome": "great"}).status_code, 400)

    def test_filter_by_dates(self):
        recent = book(self.deaf, -1, status=Booking.CANCELLED)
        old = book(self.deaf, -10, status=Booking.CANCELLED)
        today = timezone.localdate()

        in_range = self.ids(PAST_URL, **{"from": str(today - timedelta(days=3)), "to": str(today)})

        self.assertIn(recent.pk, in_range)
        self.assertNotIn(old.pk, in_range)
        self.assertEqual(self.client.get(PAST_URL, {"from": "yesterday"}).status_code, 400)
        self.assertEqual(
            self.client.get(PAST_URL, {"from": str(today), "to": str(today - timedelta(days=1))}).status_code, 400
        )

    def test_newest_first(self):
        older = book(self.deaf, -5, status=Booking.CANCELLED)
        newer = book(self.deaf, -1, status=Booking.CANCELLED)

        self.assertEqual(self.ids(PAST_URL), [newer.pk, older.pk])
