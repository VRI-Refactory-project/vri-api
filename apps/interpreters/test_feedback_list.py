"""V2-069: an interpreter reads the feedback Deaf users gave their own sessions."""

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from apps.interpreters.models import InterpreterProfile
from apps.realtime.models import SessionFeedback, VideoSession
from apps.service_requests.models import ServiceRequest
from apps.service_requests.test_offers import make_interpreter, make_user

User = get_user_model()


class FeedbackBase(APITestCase):
    def setUp(self):
        self.interpreter = make_interpreter()
        self.deaf = make_user(User.Role.DEAF_HOH)
        self.url = reverse("interpreters:interpreter-feedback")
        self.client.force_authenticate(self.interpreter.user)

    def feedback(
        self, rating, *, interpreter=None, by=None, state=None, ended=True, **extra
    ):
        """One piece of feedback on a session between `by` (a Deaf user) and `interpreter`."""
        interpreter = interpreter or self.interpreter
        requester = by or self.deaf
        request = ServiceRequest.objects.create(
            requester=requester,
            interpreter=interpreter,
            status=state or ServiceRequest.Status.COMPLETED,
        )
        video = VideoSession.objects.create(
            service_request=request,
            status=VideoSession.Status.ENDED
            if ended
            else VideoSession.Status.CONNECTED,
            ended_at=timezone.now() if ended else None,
        )
        return SessionFeedback.objects.create(
            video_session=video,
            interpreter=interpreter,
            submitted_by=extra.pop("submitted_by", requester),
            rating=rating,
            **extra,
        )


class ReadingMyFeedbackTests(FeedbackBase):
    def test_nothing_yet_gives_an_empty_page_and_no_average(self):
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["results"], [])
        self.assertEqual(response.data["count"], 0)
        self.assertEqual(
            response.data["summary"],
            {
                "average_rating": None,
                "total": 0,
                "with_comment": 0,
                "distribution": {"1": 0, "2": 0, "3": 0, "4": 0, "5": 0},
            },
        )

    def test_lists_ratings_and_comments_newest_first(self):
        old = self.feedback(3, comment="Too fast at times")
        SessionFeedback.objects.filter(pk=old.pk).update(
            created_at=timezone.now() - timedelta(days=2)
        )
        self.feedback(
            5,
            comment="Very clear",
            accuracy_comment="Every word was right",
            clarity_comment="Easy to follow",
            category="Audio",
            issues=["Echo"],
        )

        response = self.client.get(self.url)

        first, second = response.data["results"]
        self.assertEqual((first["rating"], second["rating"]), (5, 3))
        self.assertEqual(first["comment"], "Very clear")
        self.assertEqual(first["accuracy_comment"], "Every word was right")
        self.assertEqual(first["clarity_comment"], "Easy to follow")
        self.assertEqual(first["category"], "Audio")
        self.assertEqual(first["issues"], ["Echo"])
        self.assertEqual(first["session_date"], timezone.now().date().isoformat())
        self.assertEqual(first["session_type"], "General")

    def test_summary_counts_everything_even_when_the_list_is_filtered(self):
        self.feedback(5, comment="Great")
        self.feedback(5)
        self.feedback(2, clarity_comment="Hard to follow")

        response = self.client.get(self.url, {"rating": 5})

        self.assertEqual([r["rating"] for r in response.data["results"]], [5, 5])
        self.assertEqual(response.data["count"], 2)
        summary = response.data["summary"]
        self.assertEqual(summary["total"], 3)
        self.assertEqual(summary["with_comment"], 2)
        self.assertEqual(summary["average_rating"], 4.0)
        self.assertEqual(
            summary["distribution"], {"1": 0, "2": 1, "3": 0, "4": 0, "5": 2}
        )

    def test_the_average_matches_the_one_on_the_profile_page(self):
        for rating in (5, 4, 4):
            self.feedback(rating)

        mine = self.client.get(self.url).data["summary"]["average_rating"]
        profile = self.client.get(reverse("interpreters:interpreter-profile-metrics"))

        self.assertEqual(mine, round(profile.data["average_rating"], 2))

    def test_pages_with_limit_and_offset(self):
        for rating in (1, 2, 3, 4, 5):
            self.feedback(rating)

        page = self.client.get(self.url, {"limit": 2, "offset": 2}).data

        self.assertEqual(len(page["results"]), 2)
        self.assertEqual(page["count"], 5)
        self.assertEqual([r["rating"] for r in page["results"]], [3, 2])

    def test_bad_filters_are_refused(self):
        for params in (
            {"rating": 6},
            {"rating": "x"},
            {"limit": 0},
            {"limit": 101},
            {"offset": -1},
        ):
            response = self.client.get(self.url, params)
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, params)

    def test_only_what_deaf_users_gave_on_finished_sessions_counts(self):
        self.feedback(5)
        # Given by the interpreter, not the Deaf person.
        self.feedback(1, submitted_by=self.interpreter.user)
        # A session that is not over, and one that was cancelled.
        self.feedback(1, ended=False)
        self.feedback(1, state=ServiceRequest.Status.CANCELLED)

        response = self.client.get(self.url)

        self.assertEqual([r["rating"] for r in response.data["results"]], [5])

    def test_it_never_says_who_wrote_it_or_which_session(self):
        self.feedback(4, comment="Good")

        entry = self.client.get(self.url).data["results"][0]

        self.assertEqual(
            set(entry),
            {
                "id",
                "rating",
                "comment",
                "accuracy_comment",
                "clarity_comment",
                "category",
                "issues",
                "session_type",
                "session_date",
                "created_at",
            },
        )
        self.assertNotIn(self.deaf.full_name, str(self.client.get(self.url).content))


class OnlyMyFeedbackTests(FeedbackBase):
    def test_another_interpreters_feedback_never_shows(self):
        other = make_interpreter()
        self.feedback(5, comment="Mine")
        self.feedback(1, comment="Theirs", interpreter=other)

        response = self.client.get(self.url)

        self.assertEqual([r["comment"] for r in response.data["results"]], ["Mine"])
        self.assertEqual(response.data["summary"]["total"], 1)

    def test_nothing_in_the_request_can_widen_the_scope(self):
        other = make_interpreter()
        self.feedback(1, comment="Theirs", interpreter=other)

        for params in (
            {"interpreter": other.pk},
            {"interpreter_id": other.pk},
            {"user": other.user.pk},
            {"submitted_by": self.deaf.pk},
        ):
            response = self.client.get(self.url, params)
            self.assertEqual(response.data["results"], [], params)
            self.assertEqual(response.data["summary"]["total"], 0, params)

    def test_each_interpreter_reads_their_own(self):
        other = make_interpreter()
        self.feedback(5, comment="Mine")
        self.feedback(2, comment="Theirs", interpreter=other)

        self.client.force_authenticate(other.user)
        response = self.client.get(self.url)

        self.assertEqual([r["comment"] for r in response.data["results"]], ["Theirs"])

    def test_deaf_users_and_institutions_and_admins_are_refused(self):
        self.feedback(5)
        for role in (User.Role.DEAF_HOH, User.Role.INSTITUTION, User.Role.ADMIN):
            self.client.force_authenticate(make_user(role))
            response = self.client.get(self.url)
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN, role)

    def test_signing_in_is_required(self):
        self.client.force_authenticate(None)

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_the_list_cannot_be_changed(self):
        self.feedback(5)
        for method in (
            self.client.post,
            self.client.put,
            self.client.patch,
            self.client.delete,
        ):
            response = method(self.url, {"rating": 1}, format="json")
            self.assertEqual(response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)
        self.assertEqual(SessionFeedback.objects.count(), 1)

    def test_an_interpreter_with_no_profile_yet_sees_nothing_and_gets_none_made(self):
        newcomer = make_user(User.Role.INTERPRETER)
        self.client.force_authenticate(newcomer)

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["results"], [])
        self.assertFalse(InterpreterProfile.objects.filter(user=newcomer).exists())
