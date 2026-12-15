from io import StringIO

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from apps.accounts.models import User
from apps.institutions.models import (
    InstitutionProfile,
    InstitutionStaff,
    InstitutionStatus,
    StaffRole,
)
from apps.interpreters.models import InterpreterProfile, VerificationStatus

DEMO = "@demo.signconnect.test"


def seed(*args, **kwargs):
    out = StringIO()
    call_command("seed_demo_users", *args, stdout=out, **kwargs)
    return out.getvalue()


class SeedDemoUsersTests(TestCase):
    def demo(self):
        return User.objects.filter(email__endswith=DEMO)

    def test_creates_the_requested_mix(self):
        seed(password="Demo-pass-123", total=100)
        self.assertEqual(self.demo().count(), 100)
        self.assertEqual(self.demo().filter(role=User.Role.DEAF_HOH).count(), 64)
        self.assertEqual(self.demo().filter(role=User.Role.INTERPRETER).count(), 16)
        self.assertEqual(self.demo().filter(role=User.Role.INSTITUTION).count(), 20)

    def test_interpreters_are_approved_with_five_working_days(self):
        seed(password="Demo-pass-123", total=50)
        profiles = InterpreterProfile.objects.filter(user__email__endswith=DEMO)
        self.assertEqual(profiles.count(), 8)
        for profile in profiles:
            self.assertEqual(profile.verification_status, VerificationStatus.APPROVED)
            self.assertEqual(profile.weekly_availability.filter(is_available=True).count(), 5)
        self.assertTrue(profiles.filter(is_available=True).exists())

    def test_institutions_are_approved_with_one_admin_each(self):
        seed(password="Demo-pass-123", total=100)
        institutions = InstitutionProfile.objects.filter(user__email__endswith=DEMO)
        self.assertEqual(institutions.count(), 4)
        for institution in institutions:
            self.assertEqual(institution.status, InstitutionStatus.APPROVED)
            self.assertEqual(institution.staff.filter(role=StaffRole.ADMIN).count(), 1)
            self.assertEqual(institution.staff.count(), 5)
        self.assertEqual(InstitutionStaff.objects.count(), 20)

    def test_running_again_adds_nothing(self):
        seed(password="Demo-pass-123", total=50)
        seed(password="Demo-pass-123", total=50)
        self.assertEqual(self.demo().count(), 50)

    def test_a_bigger_total_adds_only_the_missing(self):
        seed(password="Demo-pass-123", total=50)
        seed(password="Demo-pass-123", total=100)
        self.assertEqual(self.demo().count(), 100)
        self.assertEqual(
            InstitutionProfile.objects.filter(user__email__endswith=DEMO).count(), 4
        )

    def test_password_is_required(self):
        with self.assertRaises(CommandError):
            seed(total=10)

    def test_demo_users_can_sign_in_with_the_password(self):
        seed(password="Demo-pass-123", total=10)
        user = self.demo().first()
        self.assertTrue(user.check_password("Demo-pass-123"))

    def test_dry_run_creates_nothing(self):
        text = seed(total=500, dry_run=True)
        self.assertIn("500", text)
        self.assertEqual(self.demo().count(), 0)

    def test_remove_deletes_only_demo_users(self):
        real = User.objects.create_user(
            phone_number="+256700000001",
            password="x-Real-pass-1",
            role=User.Role.DEAF_HOH,
            full_name="Real Person",
            email="real@example.com",
        )
        seed(password="Demo-pass-123", total=50)
        seed(remove=True)
        self.assertEqual(self.demo().count(), 0)
        self.assertEqual(InstitutionProfile.objects.count(), 0)
        self.assertTrue(User.objects.filter(pk=real.pk).exists())

    def test_default_total_is_500(self):
        seed(password="Demo-pass-123")
        self.assertEqual(self.demo().count(), 500)
        self.assertEqual(self.demo().filter(role=User.Role.DEAF_HOH).count(), 320)
        self.assertEqual(self.demo().filter(role=User.Role.INTERPRETER).count(), 80)
        self.assertEqual(self.demo().filter(role=User.Role.INSTITUTION).count(), 100)
