"""Create (or remove) demo users so the dashboards and the live demo are not empty.

    python manage.py seed_demo_users --password "SomePassword"        # 500 users
    python manage.py seed_demo_users --password "x" --total 200        # a different number
    python manage.py seed_demo_users --dry-run                        # show the plan only
    python manage.py seed_demo_users --remove                         # delete the demo users

Every demo user has an email ending in @demo.signconnect.test (a domain that can never receive
mail) and a phone number from +256790000001 upwards, so they are easy to tell from real users and
--remove deletes only them. Running it again adds only the users that are missing.
"""

from datetime import time

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from apps.accounts.models import User
from apps.institutions.models import (
    InstitutionProfile,
    InstitutionStaff,
    InstitutionStatus,
    OrganisationType,
    StaffRole,
)
from apps.interpreters.models import (
    InterpreterProfile,
    Specialisation,
    VerificationStatus,
    WeeklyAvailability,
)
from apps.users.models import UserProfile

DEMO_DOMAIN = "demo.signconnect.test"
PHONE_PREFIX = "+256790"

FIRST_NAMES = [
    "Amina", "Brian", "Cynthia", "David", "Esther", "Farouk", "Grace", "Hassan", "Irene", "Joseph",
    "Kevin", "Lydia", "Moses", "Naomi", "Owen", "Prossy", "Quinto", "Ritah", "Samuel", "Teddy",
    "Umar", "Violet", "Wilson", "Xavier", "Yusuf", "Zainab", "Allan", "Barbra", "Collins", "Doreen",
]
LAST_NAMES = [
    "Nakato", "Okello", "Mukasa", "Atim", "Ssemakula", "Namutebi", "Kiprotich", "Auma", "Byaruhanga",
    "Nabirye", "Opio", "Tumusiime", "Kato", "Achieng", "Mugisha", "Nansubuga", "Wasswa", "Akello",
    "Katende", "Namara",
]
PLACES = ["Kampala", "Wakiso", "Mukono", "Jinja", "Entebbe", "Mbarara", "Gulu", "Mbale", "Masaka", "Lira"]

# One in every 25 users: 16 Deaf / hard of hearing, 4 interpreters, 5 institution users.
PATTERN = ["deaf"] * 16 + ["interpreter"] * 4 + ["institution"] * 5
INSTITUTION_SIZE = 5  # users per institution: 1 administrator and 4 staff

SPECIALISATIONS = [Specialisation.GENERAL, Specialisation.MEDICAL, Specialisation.LEGAL]
EXTRA_SPECIALISATIONS = ["EDUCATION", "GOVERNMENT", "SECURITY", "EMPLOYMENT"]

ORG_TYPES = [
    (OrganisationType.HOSPITAL, "General Hospital"),
    (OrganisationType.COURT, "Magistrates Court"),
    (OrganisationType.SCHOOL, "Primary School"),
    (OrganisationType.POLICE, "Police Station"),
    (OrganisationType.GOVERNMENT, "District Office"),
    (OrganisationType.CHURCH, "Community Church"),
]
JOB_TITLES = ["Doctor", "Nurse", "Clerk", "Teacher", "Officer", "Receptionist"]


def phone_for(n):
    return f"{PHONE_PREFIX}{n:06d}"


def email_for(n):
    return f"demo{n}@{DEMO_DOMAIN}"


def name_for(n):
    return f"{FIRST_NAMES[n % len(FIRST_NAMES)]} {LAST_NAMES[(n * 7) % len(LAST_NAMES)]}"


def plan(total):
    """The list of (number, role) for users 1..total, and for each institution user, its
    institution number and whether it is the administrator."""
    users = []
    institution_users = 0
    for n in range(1, total + 1):
        role = PATTERN[(n - 1) % len(PATTERN)]
        entry = {"n": n, "role": role}
        if role == "institution":
            entry["institution"] = institution_users // INSTITUTION_SIZE
            entry["is_admin"] = institution_users % INSTITUTION_SIZE == 0
            institution_users += 1
        users.append(entry)
    return users


def demo_users():
    return User.objects.filter(email__endswith=f"@{DEMO_DOMAIN}")


class Command(BaseCommand):
    help = "Create or remove demo users (Deaf users, interpreters, institutions and their staff)."

    def add_arguments(self, parser):
        parser.add_argument("--total", type=int, default=500, help="How many demo users (default 500).")
        parser.add_argument("--password", help="Password every demo user signs in with.")
        parser.add_argument("--remove", action="store_true", help="Delete the demo users and their data.")
        parser.add_argument("--dry-run", action="store_true", help="Show what would happen; change nothing.")

    def handle(self, *args, **options):
        if options["remove"]:
            return self.remove(options["dry_run"])
        total = options["total"]
        if total < 1 or total > 5000:
            raise CommandError("--total must be between 1 and 5000.")
        if not options["dry_run"] and not options["password"]:
            raise CommandError("A password is required: --password 'SomePassword'.")
        self.create(total, options["password"], options["dry_run"])

    def remove(self, dry_run):
        users = demo_users()
        count = users.count()
        institutions = InstitutionProfile.objects.filter(user__in=users)
        if dry_run:
            self.stdout.write(f"Would delete {count} demo users and {institutions.count()} institutions.")
            return
        with transaction.atomic():
            institutions.delete()
            demo_users().delete()
        self.stdout.write(self.style.SUCCESS(f"Deleted {count} demo users."))

    def create(self, total, password, dry_run):
        entries = plan(total)
        counts = {"deaf": 0, "interpreter": 0, "institution": 0}
        for e in entries:
            counts[e["role"]] += 1
        institutions = len({e["institution"] for e in entries if e["role"] == "institution"})
        existing = set(demo_users().values_list("phone_number", flat=True))
        existing = {str(p) for p in existing}
        missing = [e for e in entries if phone_for(e["n"]) not in existing]

        self.stdout.write(
            f"Plan for {total} demo users: {counts['deaf']} Deaf / hard of hearing, "
            f"{counts['interpreter']} interpreters, {counts['institution']} institution users "
            f"in {institutions} institutions. {len(existing)} already exist, {len(missing)} to add."
        )
        if dry_run:
            return

        now = timezone.now()
        created = 0
        institution_profiles = {}
        for e in entries:
            if e["role"] == "institution" and e["institution"] not in institution_profiles:
                institution_profiles[e["institution"]] = None
        # Institutions that already exist from an earlier run are reused, in creation order.
        for index, profile in enumerate(
            InstitutionProfile.objects.filter(user__email__endswith=f"@{DEMO_DOMAIN}").order_by("id")
        ):
            if index in institution_profiles:
                institution_profiles[index] = profile

        for e in missing:
            with transaction.atomic():
                self.make_user(e, password, now, institution_profiles)
            created += 1
        self.stdout.write(self.style.SUCCESS(f"Created {created} demo users. Password: the one you gave."))
        self.stdout.write(f"Sign in with phone numbers from {phone_for(1)} upwards.")

    def make_user(self, e, password, now, institution_profiles):
        n = e["n"]
        role = e["role"]
        user_role = {
            "deaf": User.Role.DEAF_HOH,
            "interpreter": User.Role.INTERPRETER,
            "institution": User.Role.INSTITUTION,
        }[role]
        user = User.objects.create_user(
            phone_number=phone_for(n),
            password=password,
            full_name=name_for(n),
            email=email_for(n),
            role=user_role,
            terms_accepted_at=now,
            email_verified_at=now,
        )
        if role == "deaf":
            UserProfile.objects.create(
                user=user,
                preferred_name=name_for(n).split()[0],
                location=PLACES[n % len(PLACES)],
                communication_methods=["Ugandan Sign Language", "English (text)"],
                preferred_domains=["healthcare"] if n % 3 == 0 else [],
            )
        elif role == "interpreter":
            self.make_interpreter(user, n)
        else:
            self.make_institution_user(user, e, institution_profiles)

    def make_interpreter(self, user, n):
        main = SPECIALISATIONS[n % len(SPECIALISATIONS)]
        covered = sorted({main.value, "GENERAL", EXTRA_SPECIALISATIONS[n % len(EXTRA_SPECIALISATIONS)]})
        profile = InterpreterProfile.objects.create(
            user=user,
            verification_status=VerificationStatus.APPROVED,
            is_available=n % 2 == 0,
            specialisation=main,
            specialisations=covered,
            sign_languages=["Ugandan Sign Language"],
            years_experience_value=1 + n % 12,
            years_experience_set_at=timezone.now(),
        )
        WeeklyAvailability.objects.bulk_create(
            [
                WeeklyAvailability(
                    interpreter=profile,
                    weekday=day,
                    is_available=day < 5,
                    start_time=time(8, 0) if day < 5 else None,
                    end_time=time(17, 0) if day < 5 else None,
                )
                for day in range(7)
            ]
        )

    def make_institution_user(self, user, e, institution_profiles):
        number = e["institution"]
        institution = institution_profiles.get(number)
        if institution is None:
            org_type, suffix = ORG_TYPES[number % len(ORG_TYPES)]
            institution = InstitutionProfile.objects.create(
                user=user,
                organisation_name=f"{PLACES[number % len(PLACES)]} {suffix} {number + 1}",
                organisation_type=org_type,
                description="Demo institution created for the presentation.",
                status=InstitutionStatus.APPROVED,
            )
            institution_profiles[number] = institution
            InstitutionStaff.objects.create(
                institution=institution, user=user, role=StaffRole.ADMIN, job_title="Administrator"
            )
            return
        InstitutionStaff.objects.create(
            institution=institution,
            user=user,
            role=StaffRole.STAFF,
            job_title=JOB_TITLES[e["n"] % len(JOB_TITLES)],
            created_by=institution.user,
        )
