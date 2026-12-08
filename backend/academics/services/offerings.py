from collections import defaultdict

from django.db import transaction

from academics.models import StudentSubjectList, StudentSubjectOffering, Subject
from accounts.models import StudentProfile


def catalogue_for_level(class_level_id):
    return list(
        Subject.objects.filter(
            class_level_id=class_level_id,
            is_active=True,
            subject_type=Subject.SubjectType.SUBJECT,
        ).order_by("order", "name")
    )


def offered_subject_map(student_ids, session_id) -> dict[int, set[int] | None]:
    """Subject ids each student is taking this session.

    None means no list has been saved, so callers keep the full class catalogue.
    An empty set means a list was saved and the student is taking no subjects.
    """
    if not student_ids:
        return {}
    configured = set(
        StudentSubjectList.objects.filter(
            student_id__in=student_ids, session_id=session_id
        ).values_list("student_id", flat=True)
    )
    grouped: dict[int, set[int]] = defaultdict(set)
    for student_id, subject_id in StudentSubjectOffering.objects.filter(
        student_id__in=student_ids, session_id=session_id
    ).values_list("student_id", "subject_id"):
        grouped[student_id].add(subject_id)
    return {
        student_id: (grouped[student_id] if student_id in configured else None)
        for student_id in student_ids
    }


def offering_payload(class_arm, session) -> dict:
    catalogue = catalogue_for_level(class_arm.class_level_id)
    students = list(
        StudentProfile.objects.filter(class_arm=class_arm, is_active=True).order_by(
            "full_name", "student_id"
        )
    )
    chosen = offered_subject_map([student.id for student in students], session.id)
    return {
        "class_arm": class_arm.id,
        "session": session.id,
        "catalogue": [{"id": subject.id, "name": subject.name} for subject in catalogue],
        "students": [
            {
                "student": student.id,
                "configured": chosen[student.id] is not None,
                "subject_ids": sorted(chosen[student.id] or []),
            }
            for student in students
        ],
    }


def _clean_subject_ids(class_level_id, subject_ids) -> list[int]:
    allowed = {subject.id for subject in catalogue_for_level(class_level_id)}
    chosen: list[int] = []
    for raw in subject_ids or []:
        try:
            subject_id = int(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError("Each subject must be a number from this class list.") from exc
        if subject_id not in allowed:
            raise ValueError("Choose subjects from this class list.")
        if subject_id not in chosen:
            chosen.append(subject_id)
    return chosen


@transaction.atomic
def replace_student_subjects(student, session, subject_ids) -> list[int]:
    if student.class_arm_id is None:
        raise ValueError("This student is not in a class yet.")
    chosen = _clean_subject_ids(student.class_arm.class_level_id, subject_ids)
    StudentSubjectList.objects.update_or_create(student=student, session=session)
    StudentSubjectOffering.objects.filter(student=student, session=session).exclude(
        subject_id__in=chosen
    ).delete()
    existing = set(
        StudentSubjectOffering.objects.filter(
            student=student, session=session
        ).values_list("subject_id", flat=True)
    )
    StudentSubjectOffering.objects.bulk_create(
        [
            StudentSubjectOffering(
                student=student, subject_id=subject_id, session=session
            )
            for subject_id in chosen
            if subject_id not in existing
        ]
    )
    return chosen


@transaction.atomic
def replace_class_subjects(class_arm, session, subject_ids) -> tuple[int, list[int]]:
    chosen = _clean_subject_ids(class_arm.class_level_id, subject_ids)
    students = list(
        StudentProfile.objects.filter(class_arm=class_arm, is_active=True).order_by("id")
    )
    for student in students:
        replace_student_subjects(student, session, chosen)
    return len(students), chosen
