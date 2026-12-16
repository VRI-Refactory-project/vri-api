"""The Deaf Home extras: interpreter ratings and calls, and "Recent Sessions & Quick Rebook"."""

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.billing.models import SessionCharge
from apps.interpreters.models import (
    InterpreterAvailability,
    InterpreterProfile,
    VerificationStatus,
)
from apps.realtime.models import SessionFeedback, VideoSession
from apps.service_requests.models import ServiceRequest

User = get_user_model()
PASSWORD = "Sign-Connect-2026"


def make_user(role, phone, full_name="Test User"):
    return User.objects.create_user(phone, PASSWORD, full_name=full_name, role=role)


def make_interpreter(phone, name, **extra):
    user = make_user(User.Role.INTERPRETER, phone, full_name=name)
    profile = InterpreterProfile.objects.create(
        user=user,
        verification_status=VerificationStatus.APPROVED,
        is_available=True,
        sign_languages=["Ugandan Sign Language"],
        **extra,
    )
    now = timezone.now()
    InterpreterAvailability.objects.create(
        interpreter=profile,
        start_at=now - timedelta(hours=1),
        end_at=now + timedelta(hours=1),
    )
    return profile


def completed_call(requester, interpreter, *, ended_at=None, rating=None, rated_by=None, **extra):
    """A completed call, with feedback if `rating` is given."""
    ended_at = ended_at or timezone.now()
    request = ServiceRequest.objects.create(
        requester=requester,
        interpreter=interpreter,
        status=ServiceRequest.Status.COMPLETED,
        ended_at=ended_at,
        **extra,
    )
    if rating is not None:
        video = VideoSession.objects.create(
            service_request=request, status=VideoSession.Status.ENDED, ended_at=ended_at
        )
        SessionFeedback.objects.create(
            video_session=video,
            interpreter=interpreter,
            submitted_by=rated_by or requester,
            rating=rating,
        )
    return request


def charge(request, *, minutes, amount, trial=False):
    return SessionCharge.objects.create(
        service_request=request,
        payer=SessionCharge.Payer.DEAF_USER,
        deaf_user=request.requester,
        ended_at=request.ended_at,
        minutes=minutes,
        interpreter_rate=300,
        trial=trial,
        amount_due=amount,
    )


class InterpreterRatingsTests(TestCase):
    URL = "/api/v1/dashboard/deaf/available-interpreters/"

    def setUp(self):
        self.client = APIClient()
        self.deaf = make_user(User.Role.DEAF_HOH, "0700000700")
        self.other_deaf = make_user(User.Role.DEAF_HOH, "0700000701")
        self.client.force_authenticate(user=self.deaf)

    def row(self, name):
        return next(r for r in self.client.get(self.URL).json() if r["name"] == name)

    def test_rating_is_the_average_of_deaf_users_ratings_and_calls_are_counted(self):
        amina = make_interpreter("0700000710", "Amina Okafor")
        completed_call(self.deaf, amina, rating=5)
        completed_call(self.other_deaf, amina, rating=4)
        completed_call(self.deaf, amina)  # completed, not rated

        row = self.row("Amina Okafor")

        self.assertEqual(row["rating"], 4.5)
        self.assertEqual(row["ratings_count"], 2)
        self.assertEqual(row["completed_calls"], 3)

    def test_a_new_interpreter_has_no_rating_and_no_calls(self):
        make_interpreter("0700000720", "New Person")

        row = self.row("New Person")

        self.assertIsNone(row["rating"])
        self.assertEqual(row["ratings_count"], 0)
        self.assertEqual(row["completed_calls"], 0)

    def test_unfinished_calls_and_feedback_from_someone_else_do_not_count(self):
        amina = make_interpreter("0700000730", "Amina Okafor")
        ServiceRequest.objects.create(
            requester=self.deaf, interpreter=amina, status=ServiceRequest.Status.CANCELLED
        )
        interpreter_user = make_user(User.Role.INTERPRETER, "0700000731")
        completed_call(self.deaf, amina, rating=1, rated_by=interpreter_user)

        row = self.row("Amina Okafor")

        self.assertIsNone(row["rating"])
        self.assertEqual(row["completed_calls"], 1)

    def test_lists_the_specialisation_codes_for_the_filter(self):
        make_interpreter(
            "0700000740",
            "Amina Okafor",
            specialisation="MEDICAL",
            specialisations=["GENERAL", "MEDICAL", "EDUCATION"],
        )

        self.assertEqual(
            self.row("Amina Okafor")["specialisations"], ["GENERAL", "MEDICAL", "EDUCATION"]
        )

    def test_the_public_profile_has_the_rating_too(self):
        amina = make_interpreter("0700000750", "Amina Okafor")
        completed_call(self.deaf, amina, rating=4)

        data = self.client.get(f"/api/v1/dashboard/deaf/interpreters/{amina.pk}/").json()

        self.assertEqual(data["rating"], 4.0)
        self.assertEqual(data["completed_calls"], 1)


class RecentSessionsTests(TestCase):
    URL = "/api/v1/dashboard/deaf/recent-sessions/"

    def setUp(self):
        self.client = APIClient()
        self.deaf = make_user(User.Role.DEAF_HOH, "0700000800")
        self.client.force_authenticate(user=self.deaf)
        self.amina = make_interpreter("0700000810", "Amina Okafor")

    def test_only_deaf_users(self):
        self.client.force_authenticate(user=None)
        self.assertEqual(self.client.get(self.URL).status_code, 401)
        self.client.force_authenticate(user=make_user(User.Role.INTERPRETER, "0700000801"))
        self.assertEqual(self.client.get(self.URL).status_code, 403)

    def test_the_last_three_completed_calls_newest_first_with_minutes_and_cost(self):
        now = timezone.now()
        for days, minutes in ((10, 4), (3, 6), (20, 12), (1, 8)):
            request = completed_call(
                self.deaf,
                self.amina,
                ended_at=now - timedelta(days=days),
                specialisation_required="MEDICAL",
            )
            charge(request, minutes=minutes, amount=minutes * 400)

        data = self.client.get(self.URL).json()

        self.assertEqual([row["minutes"] for row in data], [8, 6, 4])
        self.assertEqual(data[0]["cost"], 3200)
        self.assertEqual(data[0]["interpreter_name"], "Amina Okafor")
        self.assertEqual(data[0]["interpreter_id"], self.amina.pk)
        self.assertEqual(data[0]["session_type"], "MEDICAL")
        self.assertEqual(data[0]["date"], timezone.localdate(now - timedelta(days=1)).isoformat())

    def test_a_free_trial_call_costs_nothing_and_an_uncharged_call_has_no_cost(self):
        now = timezone.now()
        trial = completed_call(self.deaf, self.amina, ended_at=now)
        charge(trial, minutes=5, amount=0, trial=True)
        completed_call(self.deaf, self.amina, ended_at=now - timedelta(days=1))

        data = self.client.get(self.URL).json()

        self.assertEqual((data[0]["minutes"], data[0]["cost"]), (5, 0))
        self.assertEqual((data[1]["minutes"], data[1]["cost"]), (None, None))

    def test_only_my_own_completed_calls_with_an_interpreter(self):
        someone_else = make_user(User.Role.DEAF_HOH, "0700000820")
        completed_call(someone_else, self.amina)
        ServiceRequest.objects.create(
            requester=self.deaf, interpreter=self.amina, status=ServiceRequest.Status.CANCELLED
        )
        ServiceRequest.objects.create(requester=self.deaf, status=ServiceRequest.Status.COMPLETED)

        self.assertEqual(self.client.get(self.URL).json(), [])
