"""GET billing/my-rate/: what a Deaf user's own sessions cost."""

from django.contrib.auth import get_user_model
from django.test import override_settings
from rest_framework.test import APITestCase

from apps.service_requests.test_offers import make_user

from .test_deaf_pricing import PRICING, use_trial_calls

User = get_user_model()
URL = "/api/v1/billing/my-rate/"


@override_settings(**PRICING)
class MyRateTests(APITestCase):
    def setUp(self):
        self.user = make_user(User.Role.DEAF_HOH)
        self.client.force_authenticate(self.user)

    def test_a_new_user_sees_the_starter_rate_and_five_trial_calls(self):
        self.assertEqual(
            self.client.get(URL).json(), {"rate_per_minute": 400, "trial_calls_left": 5, "trial_call_minutes": 10}
        )

    def test_trial_calls_count_down(self):
        use_trial_calls(self.user, 2)
        self.assertEqual(self.client.get(URL).json()["trial_calls_left"], 3)

    def test_only_deaf_users_see_it(self):
        for role in (User.Role.INTERPRETER, User.Role.INSTITUTION, User.Role.ADMIN):
            self.client.force_authenticate(make_user(role))
            self.assertEqual(self.client.get(URL).status_code, 403)
        self.client.force_authenticate(None)
        self.assertEqual(self.client.get(URL).status_code, 401)
