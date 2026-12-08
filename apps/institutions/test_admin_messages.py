"""Staff reach their institution's administrators ("Message your administrator")."""

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import override_settings
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from apps.notifications.models import Notification
from apps.service_requests.test_offers import make_user

from .models import InstitutionAlert, StaffMessage
from .test_sessions import make_staff
from .test_staff import make_institution

User = get_user_model()


@override_settings(FRONTEND_URL="https://web.test")
class AdminMessageTests(APITestCase):
    def setUp(self):
        self.admin = make_institution("0700005000", "Mulago Hospital")
        self.institution = self.admin.institution_staff.institution
        self.staff = make_staff(self.admin, name="Nurse Akello")

    def send(self, user, subject="Minutes running low", message="Can we add minutes before Friday's clinic?"):
        self.client.force_authenticate(user)
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(
                reverse("institution-admin-messages"), {"subject": subject, "message": message}, format="json"
            )

    def test_staff_see_their_administrators(self):
        self.client.force_authenticate(self.staff)
        admins = self.client.get(reverse("institution-administrators")).data
        self.assertEqual(admins, [{"name": self.admin.full_name, "email": self.admin.email}])

    def test_a_message_reaches_every_administrator_and_replies_go_to_the_staff_member(self):
        response = self.send(self.staff)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["sent_to"], 1)
        saved = StaffMessage.objects.get()
        self.assertEqual((saved.sender, saved.institution), (self.staff, self.institution))
        notices = Notification.objects.filter(user=self.admin, title__startswith="Message from Nurse Akello")
        self.assertTrue(notices.exists())
        self.assertTrue(InstitutionAlert.objects.filter(title="Message from Nurse Akello").exists())
        email = next(m for m in mail.outbox if m.to == [self.admin.email])
        self.assertIn("Can we add minutes", email.body)
        self.assertEqual(email.reply_to, [self.staff.email])

    def test_only_staff_send_messages(self):
        self.assertEqual(self.send(self.admin).status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.send(make_user(User.Role.DEAF_HOH)).status_code, status.HTTP_403_FORBIDDEN)

    def test_an_empty_message_is_refused(self):
        self.assertEqual(self.send(self.staff, message="").status_code, status.HTTP_400_BAD_REQUEST)

    def test_another_institutions_staff_cannot_see_these_administrators(self):
        other_admin = make_institution("0700005001", "Nsambya Hospital")
        other_staff = make_staff(other_admin)
        self.client.force_authenticate(other_staff)
        admins = self.client.get(reverse("institution-administrators")).data
        self.assertEqual([a["email"] for a in admins], [other_admin.email])
