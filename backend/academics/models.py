from django.conf import settings
from django.db import models, transaction


class AcademicSession(models.Model):
    name = models.CharField(max_length=32, unique=True)  # e.g. 2025/2026
    start_year = models.PositiveIntegerField()
    is_active = models.BooleanField(default=False)
    students_promoted_for_session = models.BooleanField(
        default=False,
        help_text="True after students were auto-promoted when this session became active.",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-start_year"]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        if self.is_active:
            AcademicSession.objects.exclude(pk=self.pk).update(is_active=False)
        super().save(*args, **kwargs)


class Term(models.Model):
    class TermNumber(models.IntegerChoices):
        FIRST = 1, "First Term"
        SECOND = 2, "Second Term"
        THIRD = 3, "Third Term"

    session = models.ForeignKey(AcademicSession, on_delete=models.CASCADE, related_name="terms")
    number = models.PositiveSmallIntegerField(choices=TermNumber.choices)
    name = models.CharField(max_length=32, blank=True)
    is_active = models.BooleanField(default=False)
    results_entry_open = models.BooleanField(
        default=False,
        help_text="When true, teachers may enter and edit scores for this term.",
    )
    start_date = models.DateField(null=True, blank=True)
    end_date = models.DateField(null=True, blank=True)
    next_term_resumption = models.DateField(null=True, blank=True)

    class Meta:
        unique_together = ("session", "number")
        ordering = ["session", "number"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(number__in=[1, 2, 3]),
                name="term_number_first_second_or_third",
            ),
        ]

    def __str__(self):
        return f"{self.session.name} — {self.get_number_display()}"

    def save(self, *args, **kwargs):
        if self.number not in Term.TermNumber.values:
            raise ValueError("A session may only have First, Second, or Third Term.")
        # Always keep the canonical display name for the term number.
        self.name = self.get_number_display()
        if self.is_active:
            Term.objects.exclude(pk=self.pk).update(is_active=False)
        super().save(*args, **kwargs)
        if self.is_active and self.session_id:
            session = self.session
            if not session.is_active:
                session.is_active = True
                session.save(update_fields=["is_active"])


class ClassLevel(models.Model):
    name = models.CharField(max_length=32, unique=True)  # JSS1, SSS2
    order = models.PositiveSmallIntegerField(default=0)
    fee_section = models.CharField(
        max_length=16,
        blank=True,
        default="",
        help_text="Bursary band: creche, pre_nursery, nursery, primary, jss, ss.",
    )

    class Meta:
        ordering = ["order", "name"]

    def __str__(self):
        return self.name


class ClassArm(models.Model):
    class_level = models.ForeignKey(ClassLevel, on_delete=models.CASCADE, related_name="arms")
    name = models.CharField(max_length=8)  # A, B
    label = models.CharField(max_length=32, blank=True)  # JSS1A

    class Meta:
        unique_together = ("class_level", "name")
        ordering = ["class_level__order", "name"]

    def __str__(self):
        return self.label or f"{self.class_level.name}{self.name}"

    def save(self, *args, **kwargs):
        if not self.label:
            self.label = f"{self.class_level.name}{self.name}"
        super().save(*args, **kwargs)


class Department(models.Model):
    name = models.CharField(max_length=100, unique=True)
    description = models.TextField(blank=True)

    def __str__(self):
        return self.name


class Subject(models.Model):
    class SubjectType(models.TextChoices):
        SUBJECT = "subject", "Subject"
        ADDITIONAL = "additional_assessment", "Additional Assessment"

    name = models.CharField(max_length=120)
    code = models.CharField(max_length=32, blank=True)
    class_level = models.ForeignKey(ClassLevel, on_delete=models.CASCADE, related_name="subjects")
    department = models.ForeignKey(
        Department, on_delete=models.SET_NULL, null=True, blank=True, related_name="subjects"
    )
    subject_type = models.CharField(
        max_length=32, choices=SubjectType.choices, default=SubjectType.SUBJECT
    )
    is_active = models.BooleanField(default=True)
    order = models.PositiveSmallIntegerField(
        default=0,
        help_text="Display order within the class level (lower first).",
    )

    class Meta:
        unique_together = ("name", "class_level")
        ordering = ["class_level__order", "order", "name"]

    def __str__(self):
        return f"{self.name} ({self.class_level.name})"


class TeacherAssignment(models.Model):
    staff = models.ForeignKey(
        "accounts.StaffProfile", on_delete=models.CASCADE, related_name="assignments"
    )
    class_arm = models.ForeignKey(ClassArm, on_delete=models.CASCADE, related_name="teacher_assignments")
    subject = models.ForeignKey(Subject, on_delete=models.CASCADE, related_name="teacher_assignments")
    session = models.ForeignKey(
        AcademicSession, on_delete=models.CASCADE, related_name="teacher_assignments"
    )
    is_active = models.BooleanField(default=True)

    class Meta:
        unique_together = ("staff", "class_arm", "subject", "session")
        ordering = ["staff__full_name", "class_arm__label", "subject__name"]

    def __str__(self):
        return f"{self.staff.full_name} → {self.class_arm} / {self.subject.name}"


class StudentSubjectList(models.Model):
    """Marks that a subject list has been saved for this student and session.

    StudentSubjectOffering rows are the chosen subjects. A saved list with no
    offering rows means the student is taking none of the class catalogue.
    Until this row exists, reports keep every active subject for the class.
    """

    student = models.ForeignKey(
        "accounts.StudentProfile",
        on_delete=models.CASCADE,
        related_name="subject_lists",
    )
    session = models.ForeignKey(
        AcademicSession, on_delete=models.CASCADE, related_name="subject_lists"
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ("student", "session")

    def __str__(self):
        return f"{self.student} subjects · {self.session}"


class StudentSubjectOffering(models.Model):
    """A subject this student is taking for the academic session."""

    student = models.ForeignKey(
        "accounts.StudentProfile",
        on_delete=models.CASCADE,
        related_name="subject_offerings",
    )
    subject = models.ForeignKey(
        Subject, on_delete=models.CASCADE, related_name="student_offerings"
    )
    session = models.ForeignKey(
        AcademicSession, on_delete=models.CASCADE, related_name="subject_offerings"
    )

    class Meta:
        unique_together = ("student", "subject", "session")
        ordering = ["subject__order", "subject__name"]

    def __str__(self):
        return f"{self.student} · {self.subject.name} · {self.session}"


class StudentIdSequence(models.Model):
    admission_year = models.PositiveIntegerField(unique=True)
    last_number = models.PositiveIntegerField(default=0)

    @classmethod
    def next_student_id(cls, admission_year: int) -> str:
        prefix = getattr(settings, "SCHOOL_STUDENT_ID_PREFIX", "PCS")
        yy = f"{admission_year % 100:02d}"
        with transaction.atomic():
            seq, _ = cls.objects.select_for_update().get_or_create(
                admission_year=admission_year,
                defaults={"last_number": 0},
            )
            seq.last_number += 1
            seq.save(update_fields=["last_number"])
            return f"{prefix}0{yy}{seq.last_number:03d}"
