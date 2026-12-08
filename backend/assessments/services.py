from collections import defaultdict
from decimal import Decimal

from academics.models import ClassArm, Subject
from academics.services.offerings import offered_subject_map
from accounts.models import StudentProfile
from assessments.models import AssessmentScore


def class_subjects_for_arm(class_arm: ClassArm):
    return list(
        Subject.objects.filter(
            class_level_id=class_arm.class_level_id,
            is_active=True,
            subject_type=Subject.SubjectType.SUBJECT,
        )
        .order_by("order", "name")
        .only("id", "name")
    )


def class_publish_blockers(term, class_arm: ClassArm) -> list[str]:
    """Requirements before a class can be published for a term."""
    blockers: list[str] = []

    if not term.next_term_resumption:
        blockers.append("Next term begins date has not been set for this term.")

    subjects = class_subjects_for_arm(class_arm)
    if not subjects:
        blockers.append(
            f"Number of subjects has not been set up for {class_arm.label or class_arm}."
        )

    students = list(
        StudentProfile.objects.filter(class_arm=class_arm, is_active=True).only("id", "full_name")
    )
    if not students:
        blockers.append(f"No active students in {class_arm.label or class_arm}.")

    if subjects and students:
        subject_ids = [s.id for s in subjects]
        offered = offered_subject_map([s.id for s in students], term.session_id)
        expected_pairs = {
            (student.id, subject.id)
            for student in students
            for subject in subjects
            if offered[student.id] is None or subject.id in offered[student.id]
        }
        existing = {
            (row["student_id"], row["subject_id"])
            for row in AssessmentScore.objects.filter(
                term=term,
                class_arm=class_arm,
                student_id__in=[s.id for s in students],
                subject_id__in=subject_ids,
            ).values("student_id", "subject_id")
        }
        expected = len(expected_pairs)
        have = len(existing & expected_pairs)
        if have < expected:
            blockers.append(
                f"Not all results have been entered "
                f"({have}/{expected} student–subject scores)."
            )

    return blockers


def term_publish_blockers(term) -> list[str]:
    """Blockers for publishing every class arm with students in a term."""
    blockers: list[str] = []
    if not term.next_term_resumption:
        blockers.append("Next term begins date has not been set for this term.")

    arms = (
        ClassArm.objects.select_related("class_level")
        .filter(students__is_active=True)
        .distinct()
        .order_by("class_level__order", "name")
    )
    for arm in arms:
        class_blockers = class_publish_blockers(term, arm)
        # Avoid repeating the shared next-term message for every class.
        class_blockers = [
            b for b in class_blockers if "Next term begins" not in b
        ]
        for b in class_blockers:
            blockers.append(f"{arm.label or arm}: {b}")
    return blockers


def score_total(score: AssessmentScore) -> Decimal:
    return (score.ca1 or Decimal("0")) + (score.ca2 or Decimal("0")) + (score.exam or Decimal("0"))


def resolve_term_for_report(student=None, term_id=None, class_arm_id=None):
    """
    Pick the term a report card should use.

    Prefer an explicit term_id. Otherwise use the school-wide active session
    and that session's active term (else First Term).
    """
    from academics.models import Term
    from academics.services.terms import active_session_and_term

    if term_id:
        term = Term.objects.select_related("session").filter(id=term_id).first()
        if term:
            return term

    _session, term = active_session_and_term()
    return term


def class_arm_for_student_term(student, term):
    """Class arm recorded on scores for this term, else the student's current class."""
    arm_id = (
        AssessmentScore.objects.filter(student_id=student.id, term_id=term.id)
        .values_list("class_arm_id", flat=True)
        .first()
    )
    if arm_id:
        return (
            ClassArm.objects.select_related("class_level").filter(id=arm_id).first()
        )
    return getattr(student, "class_arm", None)


def grade_for_score(score) -> tuple[str, str]:
    """Return (letter, word) using PCIMS key to gradings."""
    try:
        value = float(score)
    except (TypeError, ValueError):
        return ("—", "—")
    if value >= 70:
        return ("A", "EXCELLENT")
    if value >= 60:
        return ("B", "VERY GOOD")
    if value >= 50:
        return ("C", "GOOD")
    if value >= 45:
        return ("D", "FAIR")
    if value >= 40:
        return ("E", "PASS")
    if value > 0:
        return ("F", "FAIL")
    return ("—", "—")


def ordinal(n: int) -> str:
    if n <= 0:
        return "—"
    if 10 <= (n % 100) <= 20:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def report_band_title(class_level_name: str) -> str:
    name = (class_level_name or "").strip().lower()
    if (
        "day care" in name
        or "creche" in name
        or "pre-nursery" in name
        or "pre nursery" in name
        or "nursery" in name
    ):
        return "Pupil's Progressive Report (Nursery)"
    if name.startswith("basic") or "primary" in name:
        return "Pupil's Progressive Report (Primary)"
    if name.startswith("jss") or name.startswith("ss"):
        return "Student's Progressive Report (Secondary)"
    return "Progressive Report Card"


def auto_remark_for_average(average) -> tuple[str, str]:
    """Teacher / principal style remarks from average."""
    letter, word = grade_for_score(average)
    if letter == "A":
        return ("An excellent result — keep it up.", "Excellent result, keep it up.")
    if letter == "B":
        return ("A very good result — keep working hard.", "Very good performance. Keep it up.")
    if letter == "C":
        return ("A good result — you can still do better.", "Good effort. Aim higher next term.")
    if letter == "D":
        return ("A fair result — more effort is needed.", "Fair performance. Improve next term.")
    if letter in ("E", "F"):
        return ("Needs serious improvement next term.", "Weak result. Extra support recommended.")
    return ("", "")


def subject_positions_for_arm(class_arm_id: int, term_id: int, published_only: bool = True) -> dict[int, dict[int, int]]:
    """Map subject_id -> {student_id: position} for the class arm/term."""
    from academics.models import Term

    qs = AssessmentScore.objects.filter(class_arm_id=class_arm_id, term_id=term_id)
    if published_only:
        qs = qs.filter(status=AssessmentScore.Status.PUBLISHED)
    rows_in = list(qs.only("student_id", "subject_id", "ca1", "ca2", "exam"))
    term = Term.objects.filter(id=term_id).only("session_id").first()
    offered = (
        offered_subject_map({row.student_id for row in rows_in}, term.session_id)
        if term is not None
        else {}
    )
    by_subject: dict[int, list[tuple[int, Decimal]]] = defaultdict(list)
    for row in rows_in:
        allowed = offered.get(row.student_id)
        if allowed is not None and row.subject_id not in allowed:
            continue
        by_subject[row.subject_id].append((row.student_id, score_total(row)))

    result: dict[int, dict[int, int]] = {}
    for subject_id, rows in by_subject.items():
        rows.sort(key=lambda item: item[1], reverse=True)
        positions: dict[int, int] = {}
        position = 0
        last_total = None
        for index, (student_id, total) in enumerate(rows, start=1):
            if last_total is None or total != last_total:
                position = index
                last_total = total
            positions[student_id] = position
        result[subject_id] = positions
    return result


def compute_progressive_report(student, term, published_only: bool = False):
    """
    Rich progressive report payload used by the branded report-card PDF.
    Includes prior-term totals in the same session, subject positions, and grades.
    """
    from academics.models import Term

    session_terms = list(
        Term.objects.filter(session_id=term.session_id).order_by("number")
    )
    term_by_number = {t.number: t for t in session_terms}
    include_prior_terms = term.number == 3

    # Whole session, so a later term can average in earlier term totals.
    score_qs = AssessmentScore.objects.filter(
        student_id=student.id, term__session_id=term.session_id
    ).select_related("subject", "term")
    if published_only:
        score_qs = score_qs.filter(status=AssessmentScore.Status.PUBLISHED)

    # subject_id -> term_number -> score components
    by_subject: dict[int, dict] = {}
    for score in score_qs:
        entry = by_subject.setdefault(
            score.subject_id,
            {
                "subject_id": score.subject_id,
                "subject_name": score.subject.name,
                "subject_type": score.subject.subject_type,
                "order": score.subject.order,
                "terms": {},
            },
        )
        entry["terms"][score.term.number] = {
            "ca1": score.ca1,
            "ca2": score.ca2,
            "exam": score.exam,
            "total": score_total(score),
            "status": score.status,
        }

    # Prefer class subject order from the class the student was in this term.
    class_arm = class_arm_for_student_term(student, term)
    class_subjects = []
    offering_saved = False
    if class_arm:
        class_subjects = class_subjects_for_arm(class_arm)
        allowed = offered_subject_map([student.id], term.session_id).get(student.id)
        if allowed is not None:
            offering_saved = True
            class_subjects = [subject for subject in class_subjects if subject.id in allowed]
    if class_subjects or offering_saved:
        ordered_ids = [s.id for s in class_subjects]
        for subject in class_subjects:
            by_subject.setdefault(
                subject.id,
                {
                    "subject_id": subject.id,
                    "subject_name": subject.name,
                    "subject_type": subject.subject_type,
                    "order": subject.order,
                    "terms": {},
                },
            )
        subject_rows_raw = [by_subject[sid] for sid in ordered_ids if sid in by_subject]
    else:
        subject_rows_raw = sorted(
            by_subject.values(),
            key=lambda r: (r.get("order") or 0, r["subject_name"]),
        )

    positions = {}
    class_arm_id = class_arm.id if class_arm else None
    if class_arm_id:
        positions = subject_positions_for_arm(
            class_arm_id,
            term.id,
            published_only=published_only,
        )

    current_n = term.number
    rows = []
    current_total = Decimal("0")
    scored_count = 0
    for entry in subject_rows_raw:
        terms = entry["terms"]
        current = terms.get(current_n, {})
        ca1 = current.get("ca1")
        ca2 = current.get("ca2")
        exam = current.get("exam")
        t_cur = current.get("total")

        t1 = terms.get(1, {}).get("total") if 1 in terms else None
        t2 = terms.get(2, {}).get("total") if 2 in terms else None
        cum_parts = []
        for n in range(1, current_n + 1):
            if n in terms and terms[n].get("total") is not None:
                cum_parts.append(terms[n]["total"])
        cumulative = sum(cum_parts, Decimal("0")) if cum_parts else None
        average_total = (
            (cumulative / len(cum_parts)) if cum_parts else None
        )

        # Grade and remark follow the Average column (mean of term totals so far).
        letter, word = (
            grade_for_score(average_total)
            if average_total is not None
            else ("—", "—")
        )

        if t_cur is not None and entry.get("subject_type") == Subject.SubjectType.SUBJECT:
            current_total += t_cur
            scored_count += 1

        pos = positions.get(entry["subject_id"], {}).get(student.id)
        rows.append(
            {
                "subject_id": entry["subject_id"],
                "subject_name": entry["subject_name"],
                "term1_total": t1,
                "term2_total": t2,
                "ca1": ca1,
                "ca2": ca2,
                "exam": exam,
                "term_total": t_cur,
                "cumulative": cumulative,
                "average_total": average_total,
                "grade_word": word,
                "grade_letter": letter,
                "position": ordinal(pos) if pos else "—",
            }
        )

    average = (current_total / scored_count) if scored_count else Decimal("0")
    subject_averages = [
        row["average_total"] for row in rows if row["average_total"] is not None
    ]
    student_average = (
        sum(subject_averages, Decimal("0")) / len(subject_averages)
        if subject_averages
        else Decimal("0")
    )
    student_average = Decimal(student_average).quantize(Decimal("0.01"))
    class_rankings = (
        rank_class_arm(class_arm_id, term.id, published_only=published_only)
        if class_arm_id
        else []
    )
    position = next(
        (r["position"] for r in class_rankings if r["student_id"] == student.id),
        None,
    )
    if class_rankings:
        class_average = (
            sum((Decimal(str(row["average"])) for row in class_rankings), Decimal("0"))
            / len(class_rankings)
        ).quantize(Decimal("0.01"))
    else:
        class_average = student_average

    return {
        "student_id": student.id,
        "term_id": term.id,
        "include_prior_terms": include_prior_terms,
        "session_terms": session_terms,
        "term_by_number": term_by_number,
        "total": current_total,
        "average": average,
        "student_average": student_average,
        "class_average": class_average,
        "subject_count": scored_count,
        "class_position": ordinal(position) if position else "—",
        "subjects": rows,
        "band_title": report_band_title(
            getattr(getattr(class_arm, "class_level", None), "name", "")
            or getattr(getattr(student.class_arm, "class_level", None), "name", "")
            or ""
        ),
        "class_arm_label": (class_arm.label if class_arm else "")
        or getattr(student.class_arm, "label", "")
        or "",
    }


def compute_student_result(student_id: int, term_id: int, scores=None):
    if scores is None:
        scores = list(
            AssessmentScore.objects.filter(student_id=student_id, term_id=term_id).select_related(
                "subject"
            )
        )
    total = Decimal("0")
    subject_count = 0
    subject_rows = []
    for s in scores:
        t = score_total(s)
        total += t
        if s.subject.subject_type == Subject.SubjectType.SUBJECT:
            subject_count += 1
        subject_rows.append(
            {
                "subject_id": s.subject_id,
                "subject_name": s.subject.name,
                "subject_type": s.subject.subject_type,
                "ca1": s.ca1,
                "ca2": s.ca2,
                "exam": s.exam,
                "total": t,
                "status": s.status,
            }
        )
    average = (total / subject_count) if subject_count else Decimal("0")
    return {
        "student_id": student_id,
        "term_id": term_id,
        "total": total,
        "average": average,
        "subject_count": subject_count,
        "subjects": subject_rows,
    }


def students_for_class_term(
    class_arm_id: int, term_id: int, published_only: bool = True
):
    """Students who have scores for this class arm in this term (historical class)."""
    qs = AssessmentScore.objects.filter(class_arm_id=class_arm_id, term_id=term_id)
    if published_only:
        qs = qs.filter(status=AssessmentScore.Status.PUBLISHED)
    student_ids = list(qs.values_list("student_id", flat=True).distinct())
    if not student_ids:
        return []
    return list(
        StudentProfile.objects.filter(id__in=student_ids)
        .select_related("class_arm", "class_arm__class_level")
        .order_by("full_name", "student_id")
    )


def rank_class_arm(class_arm_id: int, term_id: int, published_only: bool = True):
    """Rank a class on the same average the report card prints.

    That average is the mean of each official subject's term totals from
    First Term through the term being ranked. Ties share a place and the
    next place is skipped (1, 2, 2, 4).
    """
    from academics.models import Term

    term = Term.objects.select_related("session").filter(id=term_id).first()
    if term is None:
        return []

    current = AssessmentScore.objects.filter(
        class_arm_id=class_arm_id,
        term_id=term_id,
        subject__subject_type=Subject.SubjectType.SUBJECT,
    )
    if published_only:
        current = current.filter(status=AssessmentScore.Status.PUBLISHED)
    student_ids = list(current.values_list("student_id", flat=True).distinct())
    if not student_ids:
        return []

    scores = AssessmentScore.objects.filter(
        student_id__in=student_ids,
        term__session_id=term.session_id,
        term__number__lte=term.number,
        subject__subject_type=Subject.SubjectType.SUBJECT,
    ).select_related("student", "term")
    if published_only:
        scores = scores.filter(status=AssessmentScore.Status.PUBLISHED)

    by_student: dict[int, dict[int, dict[int, Decimal]]] = defaultdict(
        lambda: defaultdict(dict)
    )
    students = {}
    for score in scores:
        by_student[score.student_id][score.subject_id][score.term.number] = score_total(score)
        students[score.student_id] = score.student

    offered = offered_subject_map(student_ids, term.session_id)
    results = []
    for student_id in student_ids:
        subject_averages = []
        current_total = Decimal("0")
        current_count = 0
        allowed = offered.get(student_id)
        for subject_id, by_term in by_student.get(student_id, {}).items():
            if allowed is not None and subject_id not in allowed:
                continue
            parts = [
                by_term[number]
                for number in range(1, term.number + 1)
                if number in by_term
            ]
            if not parts:
                continue
            subject_averages.append(sum(parts, Decimal("0")) / len(parts))
            if term.number in by_term:
                current_total += by_term[term.number]
                current_count += 1
        if not subject_averages:
            continue
        sheet_average = (
            sum(subject_averages, Decimal("0")) / len(subject_averages)
        ).quantize(Decimal("0.01"))
        student = students.get(student_id)
        results.append(
            {
                "student_id": student_id,
                "term_id": term_id,
                "total": current_total,
                "average": sheet_average,
                "subject_count": current_count,
                "student_name": student.full_name if student else "",
                "student_code": student.student_id if student else "",
            }
        )

    results.sort(key=lambda row: (row["average"], row["total"]), reverse=True)
    position = 0
    last_average = None
    for index, row in enumerate(results, start=1):
        if last_average is None or row["average"] != last_average:
            position = index
            last_average = row["average"]
        row["position"] = position
    return results


def build_general_report(class_arm_id: int, term_id: int, published_only: bool = True):
    """Matrix report for General Report Sheet: all students × class subjects."""
    from academics.models import ClassArm, Term

    class_arm = (
        ClassArm.objects.select_related("class_level").filter(id=class_arm_id).first()
    )
    term = Term.objects.select_related("session").filter(id=term_id).first()
    if not class_arm or not term:
        return None

    subjects = class_subjects_for_arm(class_arm)
    students = list(
        StudentProfile.objects.filter(class_arm_id=class_arm_id, is_active=True)
        .order_by("full_name")
        .only("id", "full_name", "student_id")
    )
    offered = offered_subject_map([student.id for student in students], term.session_id)
    if any(allowed is not None for allowed in offered.values()):
        used_ids = set()
        for student in students:
            allowed = offered[student.id]
            if allowed is None:
                used_ids.update(subject.id for subject in subjects)
            else:
                used_ids.update(allowed)
        subjects = [subject for subject in subjects if subject.id in used_ids]

    qs = AssessmentScore.objects.filter(
        class_arm_id=class_arm_id, term_id=term_id
    ).select_related("subject")
    if published_only:
        qs = qs.filter(status=AssessmentScore.Status.PUBLISHED)

    scores_by_student: dict[int, dict[int, dict]] = defaultdict(dict)
    for score in qs:
        scores_by_student[score.student_id][score.subject_id] = {
            "ca1": float(score.ca1 or 0),
            "ca2": float(score.ca2 or 0),
            "exam": float(score.exam or 0),
            "total": float(score_total(score)),
            "status": score.status,
        }

    rows = []
    for student in students:
        by_subject = scores_by_student.get(student.id, {})
        allowed = offered.get(student.id)
        total = Decimal("0")
        offered_count = 0
        cells: dict[str, dict] = {}
        for subject in subjects:
            if allowed is not None and subject.id not in allowed:
                cells[str(subject.id)] = {"offered": False}
                continue
            offered_count += 1
            cell = by_subject.get(subject.id)
            if cell:
                total += Decimal(str(cell["total"]))
                cells[str(subject.id)] = {**cell, "offered": True}
            else:
                cells[str(subject.id)] = {
                    "ca1": 0,
                    "ca2": 0,
                    "exam": 0,
                    "total": 0,
                    "status": None,
                    "offered": True,
                }
        average = (total / offered_count) if offered_count else Decimal("0")
        rows.append(
            {
                "student_id": student.id,
                "student_name": student.full_name,
                "student_code": student.student_id,
                "total": float(total),
                "average": float(round(average, 2)),
                "by_subject": cells,
            }
        )

    ranked = {
        row["student_id"]: row
        for row in rank_class_arm(class_arm_id, term_id, published_only=published_only)
    }
    next_position = max((row["position"] for row in ranked.values()), default=0) + 1
    for row in rows:
        match = ranked.get(row["student_id"])
        if match:
            row["position"] = match["position"]
            row["average"] = float(match["average"])
        else:
            row["position"] = next_position
    rows.sort(key=lambda r: (r["position"], r["student_name"]))

    return {
        "session": {"id": term.session_id, "name": term.session.name},
        "term": {"id": term.id, "name": term.name, "number": term.number},
        "class_level": {
            "id": class_arm.class_level_id,
            "name": class_arm.class_level.name,
        },
        "class_arm": {
            "id": class_arm.id,
            "name": class_arm.name,
            "label": class_arm.label or str(class_arm),
        },
        "subjects": [{"id": s.id, "name": s.name} for s in subjects],
        "rows": rows,
    }
