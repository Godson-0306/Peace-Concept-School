from decimal import Decimal

from django.test import TestCase
from rest_framework.test import APIClient

from academics.models import AcademicSession, ClassArm, ClassLevel, Subject, Term
from academics.services.offerings import offered_subject_map
from accounts.models import (
    AccountType,
    PositionAssignment,
    PositionType,
    StaffProfile,
    StudentProfile,
    User,
)
from assessments.models import AssessmentScore
from assessments.services import class_publish_blockers, compute_progressive_report, rank_class_arm


class SubjectOfferingTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.session = AcademicSession.objects.create(
            name="2025/2026", start_year=2025, is_active=True
        )
        self.term = Term.objects.create(
            session=self.session, number=1, is_active=True, results_entry_open=True
        )
        self.level = ClassLevel.objects.create(name="SS1", order=20)
        self.arm = ClassArm.objects.create(class_level=self.level, name="A")
        self.other_arm = ClassArm.objects.create(class_level=self.level, name="B")
        self.maths = Subject.objects.create(name="Mathematics", class_level=self.level, order=1)
        self.english = Subject.objects.create(name="English", class_level=self.level, order=2)
        self.admin = User.objects.create_user(
            email="admin@test.local",
            password="AdminPass123!",
            username="admin",
            account_type=AccountType.ADMIN,
            must_change_password=False,
        )
        student_user = User.objects.create_user(
            email="student@test.local",
            password="StudentPass123!",
            username="PCS025111",
            account_type=AccountType.STUDENT,
            must_change_password=False,
        )
        self.student = StudentProfile.objects.create(
            user=student_user,
            student_id="PCS025111",
            full_name="Ada Student",
            admission_year=2025,
            class_arm=self.arm,
            gender="female",
        )
        teacher = User.objects.create_user(
            email="form@test.local",
            password="TeacherPass123!",
            username="form_teacher",
            account_type=AccountType.TEACHER,
            must_change_password=False,
        )
        self.form_staff = StaffProfile.objects.create(user=teacher, full_name="Form Teacher")
        PositionAssignment.objects.create(
            staff=self.form_staff,
            position=PositionType.FORM_TEACHER,
            class_arm=self.arm,
        )
        other = User.objects.create_user(
            email="other@test.local",
            password="TeacherPass123!",
            username="other_form",
            account_type=AccountType.TEACHER,
            must_change_password=False,
        )
        other_staff = StaffProfile.objects.create(user=other, full_name="Other Form")
        PositionAssignment.objects.create(
            staff=other_staff,
            position=PositionType.FORM_TEACHER,
            class_arm=self.other_arm,
        )
        self.other_teacher = other

    def test_unsaved_list_keeps_the_full_catalogue(self):
        self.assertIsNone(offered_subject_map([self.student.id], self.session.id)[self.student.id])
        report = compute_progressive_report(self.student, self.term)
        names = [row["subject_name"] for row in report["subjects"]]
        self.assertEqual(names, ["Mathematics", "English"])

    def test_form_teacher_saves_a_list_and_a_zero_stays_visible(self):
        self.client.force_authenticate(user=self.form_staff.user)
        saved = self.client.put(
            "/api/subject-offerings/student/",
            {
                "student": self.student.id,
                "session": self.session.id,
                "subject_ids": [self.maths.id],
            },
            format="json",
        )
        self.assertEqual(saved.status_code, 200, saved.data)
        AssessmentScore.objects.create(
            student=self.student,
            subject=self.maths,
            term=self.term,
            class_arm=self.arm,
            ca1=Decimal("0"),
            ca2=Decimal("0"),
            exam=Decimal("0"),
            status=AssessmentScore.Status.PUBLISHED,
        )
        AssessmentScore.objects.create(
            student=self.student,
            subject=self.english,
            term=self.term,
            class_arm=self.arm,
            ca1=Decimal("10"),
            ca2=Decimal("10"),
            exam=Decimal("20"),
            status=AssessmentScore.Status.PUBLISHED,
        )
        report = compute_progressive_report(self.student, self.term, published_only=True)
        rows = {row["subject_name"]: row for row in report["subjects"]}
        self.assertEqual(list(rows), ["Mathematics"])
        self.assertEqual(rows["Mathematics"]["term_total"], Decimal("0"))
        blockers = class_publish_blockers(self.term, self.arm)
        self.assertFalse(any("Not all results" in item for item in blockers))

    def test_other_form_teacher_cannot_edit(self):
        self.client.force_authenticate(user=self.other_teacher)
        denied = self.client.put(
            "/api/subject-offerings/student/",
            {
                "student": self.student.id,
                "session": self.session.id,
                "subject_ids": [self.english.id],
            },
            format="json",
        )
        self.assertEqual(denied.status_code, 403)

    def test_apply_to_class_and_ranking_ignore_unticked_subjects(self):
        self.client.force_authenticate(user=self.admin)
        applied = self.client.put(
            "/api/subject-offerings/class-arm/",
            {
                "class_arm": self.arm.id,
                "session": self.session.id,
                "subject_ids": [self.english.id],
            },
            format="json",
        )
        self.assertEqual(applied.status_code, 200, applied.data)
        self.assertEqual(applied.data["student_count"], 1)
        AssessmentScore.objects.create(
            student=self.student,
            subject=self.maths,
            term=self.term,
            class_arm=self.arm,
            ca1=Decimal("20"),
            ca2=Decimal("20"),
            exam=Decimal("40"),
            status=AssessmentScore.Status.PUBLISHED,
        )
        AssessmentScore.objects.create(
            student=self.student,
            subject=self.english,
            term=self.term,
            class_arm=self.arm,
            ca1=Decimal("10"),
            ca2=Decimal("10"),
            exam=Decimal("20"),
            status=AssessmentScore.Status.PUBLISHED,
        )
        ranked = rank_class_arm(self.arm.id, self.term.id, published_only=True)
        self.assertEqual(len(ranked), 1)
        self.assertEqual(ranked[0]["average"], Decimal("40.00"))
        self.assertEqual(ranked[0]["subject_count"], 1)
