import io
import zipfile
from pathlib import Path

import barcode
import qrcode
from barcode.writer import ImageWriter
from django.conf import settings
from django.core.files.base import ContentFile
from pypdf import PdfReader, PdfWriter
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_LEFT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas
from reportlab.platypus import (
    Flowable,
    Image as RLImage,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

from accounts.models import AccountType, StaffProfile
from assessments.models import StudentFormRecord
from assessments.services import (
    auto_remark_for_average,
    class_arm_for_student_term,
    compute_progressive_report,
)
from identity.models import StudentIdCard

BRAND_BLUE = colors.HexColor("#1450A3")
BRAND_BLUE_DEEP = colors.HexColor("#0B3575")
BRAND_PINK = colors.HexColor("#E85A8C")
BRAND_PINK_SOFT = colors.HexColor("#FCE8F0")
BRAND_BLUE_SOFT = colors.HexColor("#E8F0FB")
INK = colors.HexColor("#1A2332")
MUTED = colors.HexColor("#5B6573")
LINE = colors.HexColor("#C9D2DE")
ROW_ALT = colors.HexColor("#F7F9FC")

SCHOOL_NAME = "Peace Concept International Mission Schools"
SCHOOL_ADDRESS = "No. 3 John Chukwu Crescent, Iboloji Layout, Rumuigbo, Port Harcourt"
SCHOOL_MOTTO = "Unlocking Potentials, Achieving Greatness"


def _logo_path() -> Path | None:
    base = Path(settings.BASE_DIR).resolve()
    parent = base.parent
    candidates = [
        base / "pcims-logo.jpeg",
        parent / "frontend" / "public" / "pcims-logo.jpeg",
        parent / "pcims logo.jpeg",
        parent / "pcims-logo.jpeg",
    ]
    for path in candidates:
        if path.is_file():
            return path
    return None


def _fmt_score(value) -> str:
    if value is None:
        return ""
    try:
        num = float(value)
    except (TypeError, ValueError):
        return str(value)
    if num == int(num):
        return str(int(num))
    return f"{num:.2f}".rstrip("0").rstrip(".")


def _promotion_label(student) -> str:
    status = (getattr(student, "promotion_status", None) or "").lower()
    mapping = {
        "promoted": "Promoted",
        "retained": "Retained",
        "graduated": "Graduated",
        "pending": "—",
    }
    return mapping.get(status, "—")


def merge_pdfs(pdf_bytes_list: list[bytes]) -> bytes:
    """Combine multiple PDF byte streams into one multi-page PDF."""
    writer = PdfWriter()
    for pdf_bytes in pdf_bytes_list:
        reader = PdfReader(io.BytesIO(pdf_bytes))
        for page in reader.pages:
            writer.add_page(page)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def zip_pdfs(entries: list[tuple[str, bytes]]) -> bytes:
    """Build a ZIP archive from (filename, pdf_bytes) pairs."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for filename, pdf_bytes in entries:
            zf.writestr(filename, pdf_bytes)
    return buffer.getvalue()


def generate_barcode_for_student(student) -> StudentIdCard:
    value = student.student_id
    code128 = barcode.get_barcode_class("code128")
    buffer = io.BytesIO()
    code128(value, writer=ImageWriter()).write(buffer)
    card, _ = StudentIdCard.objects.get_or_create(
        student=student,
        defaults={"barcode_value": value},
    )
    card.barcode_value = value
    card.barcode_image.save(f"{value}.png", ContentFile(buffer.getvalue()), save=False)

    qr_buffer = io.BytesIO()
    qr = qrcode.QRCode(version=1, box_size=8, border=2)
    qr.add_data(value)
    qr.make(fit=True)
    qr_img = qr.make_image(fill_color="black", back_color="white")
    qr_img.save(qr_buffer, format="PNG")
    card.qr_image.save(f"{value}-qr.png", ContentFile(qr_buffer.getvalue()), save=False)
    card.save()
    return card


class _SchoolStamp(Flowable):
    """Circular school stamp used on the report sheet."""

    def __init__(self, size):
        super().__init__()
        self.size = size

    def wrap(self, availWidth, availHeight):
        return self.size, self.size

    def draw(self):
        c = self.canv
        purple = colors.HexColor("#6B3FA0")
        c.saveState()
        c.setStrokeColor(purple)
        c.setFillColor(purple)
        c.setLineWidth(1.1)
        radius = self.size / 2 - 1.5
        c.circle(self.size / 2, self.size / 2, radius, stroke=1, fill=0)
        c.setLineWidth(0.6)
        c.circle(self.size / 2, self.size / 2, radius - 2.4, stroke=1, fill=0)
        c.setFont("Times-Bold", 5)
        c.drawCentredString(self.size / 2, self.size / 2 + 6, "PEACE CONCEPT")
        c.setFont("Times-Bold", 4.2)
        c.drawCentredString(self.size / 2, self.size / 2 + 0.5, "INTERNATIONAL")
        c.setFont("Times-Roman", 3.6)
        c.drawCentredString(self.size / 2, self.size / 2 - 5, "MISSION SCHOOLS")
        c.restoreState()


def _report_asset_image(filename, width, height):
    """Report artwork, drawn at the given box without altering the file."""
    path = Path(__file__).resolve().parent / "assets" / filename
    if not path.is_file():
        return None
    try:
        return RLImage(
            str(path),
            width=width,
            height=height,
            kind="proportional",
            mask="auto",
            hAlign="CENTER",
        )
    except Exception:
        return None


def _principal_signature_flow(width, height):
    staff = (
        StaffProfile.objects.select_related("user")
        .filter(user__account_type=AccountType.PRINCIPAL, user__is_active=True)
        .exclude(signature="")
        .exclude(signature__isnull=True)
        .order_by("id")
        .first()
    )
    if staff is None:
        return None
    try:
        with staff.signature.open("rb") as handle:
            payload = handle.read()
        return RLImage(io.BytesIO(payload), width=width, height=height, kind="proportional")
    except Exception:
        return None


def _faint_logo(path: Path):
    """Pale centre crest. Falls back to the original file if Pillow is absent."""
    try:
        from PIL import Image as PILImage
    except Exception:
        return str(path)
    try:
        image = PILImage.open(path).convert("RGBA")
        red, green, blue, alpha = image.split()
        alpha = alpha.point(lambda pixel: int(pixel * 0.14))
        faded = PILImage.merge("RGBA", (red, green, blue, alpha))
        payload = io.BytesIO()
        faded.save(payload, format="PNG")
        payload.seek(0)
        return ImageReader(payload)
    except Exception:
        return str(path)


def _corner_ribbon(canv: canvas.Canvas, origin_x, origin_y, color, flip_x=1, flip_y=1):
    canv.setFillColor(color)
    path = canv.beginPath()
    path.moveTo(origin_x, origin_y)
    path.curveTo(
        origin_x + 28 * mm * flip_x,
        origin_y + 4 * mm * flip_y,
        origin_x + 8 * mm * flip_x,
        origin_y + 34 * mm * flip_y,
        origin_x + 2 * mm * flip_x,
        origin_y + 52 * mm * flip_y,
    )
    path.curveTo(
        origin_x - 6 * mm * flip_x,
        origin_y + 28 * mm * flip_y,
        origin_x + 10 * mm * flip_x,
        origin_y + 8 * mm * flip_y,
        origin_x,
        origin_y,
    )
    path.close()
    canv.drawPath(path, stroke=0, fill=1)


def _paint_report_page(canv: canvas.Canvas, _doc):
    canv.saveState()
    width, height = A4
    blue = colors.Color(0.62, 0.82, 0.96, alpha=0.55)
    pink = colors.Color(0.96, 0.62, 0.78, alpha=0.5)
    _corner_ribbon(canv, 0, height, blue, flip_x=1, flip_y=-1)
    _corner_ribbon(canv, 6 * mm, height, pink, flip_x=1, flip_y=-1)
    _corner_ribbon(canv, width, height, pink, flip_x=-1, flip_y=-1)
    _corner_ribbon(canv, width - 8 * mm, height, blue, flip_x=-1, flip_y=-1)
    _corner_ribbon(canv, 0, 0, pink, flip_x=1, flip_y=1)
    _corner_ribbon(canv, 10 * mm, 0, blue, flip_x=1, flip_y=1)
    _corner_ribbon(canv, width, 0, blue, flip_x=-1, flip_y=1)
    _corner_ribbon(canv, width - 6 * mm, 0, pink, flip_x=-1, flip_y=1)

    logo_file = _logo_path()
    if logo_file:
        try:
            canv.drawImage(
                _faint_logo(logo_file),
                width / 2 - 32 * mm,
                height / 2 - 32 * mm,
                64 * mm,
                64 * mm,
                preserveAspectRatio=True,
                mask="auto",
                anchor="c",
            )
        except Exception:
            pass
    canv.restoreState()


def build_report_card_pdf(student, term) -> bytes:
    """Branded progressive report card (PCIMS layout, polished)."""
    report = compute_progressive_report(student, term, published_only=False)
    form = (
        StudentFormRecord.objects.filter(student=student, term=term)
        .select_related("class_arm")
        .first()
    )

    session_name = getattr(getattr(term, "session", None), "name", "") or str(term)
    term_name = {1: "First", 2: "Second", 3: "Third"}.get(term.number, term.name or "")
    report_arm = class_arm_for_student_term(student, term)
    if report_arm and report_arm.class_level_id:
        class_label = f"{report_arm.class_level.name} {report_arm.name}".strip()
    elif student.class_arm:
        class_label = student.class_arm.label or str(student.class_arm)
    else:
        class_label = ""
    next_term = ""
    if term.next_term_resumption:
        next_term = term.next_term_resumption.strftime("%m/%d/%Y")

    attendance = ""
    if form:
        attendance = str(form.days_present)

    teacher_auto, principal_auto = auto_remark_for_average(
        report.get("student_average", report["average"])
    )
    teacher_comment = (
        form.teacher_remark.strip() if form and form.teacher_remark else ""
    ) or teacher_auto
    principal_comment = principal_auto

    styles = {
        "school": ParagraphStyle(
            "school",
            fontName="Times-BoldItalic",
            fontSize=16,
            leading=18,
            textColor=colors.black,
            alignment=TA_CENTER,
        ),
        "school_sub": ParagraphStyle(
            "school_sub",
            fontName="Times-BoldItalic",
            fontSize=15,
            leading=17,
            textColor=colors.black,
            alignment=TA_CENTER,
        ),
        "address": ParagraphStyle(
            "address",
            fontName="Times-Italic",
            fontSize=8,
            leading=10,
            textColor=colors.black,
            alignment=TA_CENTER,
        ),
        "info": ParagraphStyle(
            "info",
            fontName="Times-Bold",
            fontSize=8,
            leading=10,
            textColor=colors.black,
        ),
        "title": ParagraphStyle(
            "title",
            fontName="Helvetica-Bold",
            fontSize=11,
            leading=13,
            textColor=BRAND_PINK,
            alignment=TA_CENTER,
            spaceBefore=2,
            spaceAfter=2,
        ),
        "meta_label": ParagraphStyle(
            "meta_label",
            fontName="Helvetica",
            fontSize=6.5,
            leading=8,
            textColor=MUTED,
        ),
        "meta_value": ParagraphStyle(
            "meta_value",
            fontName="Helvetica-Bold",
            fontSize=8,
            leading=10,
            textColor=INK,
        ),
        "th": ParagraphStyle(
            "th",
            fontName="Times-Bold",
            fontSize=7,
            leading=8,
            textColor=colors.black,
            alignment=TA_CENTER,
        ),
        "td": ParagraphStyle(
            "td",
            fontName="Helvetica",
            fontSize=7,
            leading=8.5,
            textColor=INK,
            alignment=TA_CENTER,
        ),
        "td_left": ParagraphStyle(
            "td_left",
            fontName="Helvetica",
            fontSize=7,
            leading=8.5,
            textColor=INK,
            alignment=TA_LEFT,
        ),
        "section": ParagraphStyle(
            "section",
            fontName="Helvetica-Bold",
            fontSize=8,
            leading=10,
            textColor=BRAND_BLUE_DEEP,
        ),
        "small": ParagraphStyle(
            "small",
            fontName="Helvetica",
            fontSize=6.5,
            leading=8,
            textColor=INK,
        ),
        "comment": ParagraphStyle(
            "comment",
            fontName="Helvetica",
            fontSize=8,
            leading=10,
            textColor=INK,
        ),
        "footer": ParagraphStyle(
            "footer",
            fontName="Helvetica",
            fontSize=6.5,
            leading=8,
            textColor=MUTED,
            alignment=TA_CENTER,
        ),
    }

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=10 * mm,
        rightMargin=10 * mm,
        topMargin=8 * mm,
        bottomMargin=8 * mm,
    )
    story = []
    page_width = A4[0] - 20 * mm

    # --- Header: logo | school name | photo ---
    logo_flow = Spacer(18 * mm, 18 * mm)
    logo_file = _logo_path()
    if logo_file:
        try:
            logo_flow = RLImage(
                str(logo_file), width=18 * mm, height=18 * mm, kind="proportional"
            )
        except Exception:
            pass

    identity = Table(
        [
            [Paragraph("Peace Concept International", styles["school"])],
            [Paragraph("Mission Schools", styles["school_sub"])],
            [Paragraph(SCHOOL_ADDRESS, styles["address"])],
        ],
        colWidths=[page_width - 46 * mm],
    )
    identity.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("ALIGN", (0, 0), (-1, -1), "CENTER"),
                ("TOPPADDING", (0, 0), (-1, -1), 0),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 1),
                ("LEFTPADDING", (0, 0), (-1, -1), 2),
                ("RIGHTPADDING", (0, 0), (-1, -1), 2),
            ]
        )
    )

    photo_inner = Spacer(18 * mm, 22 * mm)
    if getattr(student, "passport_photo", None):
        try:
            with student.passport_photo.open("rb") as fh:
                photo_bytes = fh.read()
            photo_inner = RLImage(
                io.BytesIO(photo_bytes),
                width=18 * mm,
                height=22 * mm,
                kind="proportional",
            )
        except Exception:
            pass

    photo_box = Table([[photo_inner]], colWidths=[20 * mm], rowHeights=[24 * mm])
    photo_box.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("ALIGN", (0, 0), (-1, -1), "CENTER"),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                ("TOPPADDING", (0, 0), (-1, -1), 0),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
            ]
        )
    )

    header = Table(
        [[logo_flow, identity, photo_box]],
        colWidths=[22 * mm, page_width - 44 * mm, 22 * mm],
    )
    header.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                ("TOPPADDING", (0, 0), (-1, -1), 0),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
            ]
        )
    )
    story.append(header)
    story.append(Spacer(1, 2 * mm))

    def info_line(parts: list[tuple[str, str]]) -> Paragraph:
        bits = [
            f"<b>{label}:</b> {value or ''}"
            for label, value in parts
        ]
        return Paragraph("&nbsp;&nbsp;&nbsp;".join(bits), styles["info"])

    gender = (student.gender or "").strip().title()
    student_average = _fmt_score(report.get("student_average", report["average"]))
    if include_prior_preview := bool(report.get("include_prior_terms")):
        info = [
            info_line(
                [
                    ("NAME", student.full_name or ""),
                    ("Admission No.", student.student_id or ""),
                    ("Gender", gender),
                ]
            ),
            info_line(
                [
                    ("Class", class_label),
                    ("Session", session_name),
                    ("Term", term_name),
                    ("Next Term Begins", next_term),
                    ("Attendance", attendance),
                    ("Position", report.get("class_position") or ""),
                ]
            ),
        ]
    else:
        info = [
            info_line(
                [
                    ("NAME", student.full_name or ""),
                    ("Admission No.", student.student_id or ""),
                    ("Gender", gender),
                    ("Class", class_label),
                ]
            ),
            info_line(
                [
                    ("Average", student_average),
                    ("Position", report.get("class_position") or ""),
                    ("Session", session_name),
                    ("Term", term_name),
                    ("Next Term Begins", next_term),
                    ("Attendance", attendance),
                ]
            ),
        ]
    for line in info:
        story.append(line)
    story.append(Spacer(1, 2 * mm))
    include_prior = include_prior_preview

    # --- Academic table ---
    include_prior = bool(report.get("include_prior_terms"))

    def score_cell(value, style="td"):
        return Paragraph("" if value is None else str(value), styles[style])

    def average_text(value) -> str:
        if value is None:
            return ""
        number = float(value)
        if number == int(number):
            return str(int(number))
        return f"{number:.2f}"

    if include_prior:
        headers = [
            Paragraph("SUBJECTS", styles["th"]),
            Paragraph("1st Term<br/>Total", styles["th"]),
            Paragraph("2nd Term<br/>Total", styles["th"]),
            Paragraph("CA 1", styles["th"]),
            Paragraph("CA 2", styles["th"]),
            Paragraph("EXAM", styles["th"]),
            Paragraph("3rd Term<br/>Total", styles["th"]),
            Paragraph("Average", styles["th"]),
            Paragraph("GRADE", styles["th"]),
            Paragraph("Remark", styles["th"]),
        ]
        col_w = [page_width * part for part in (
            0.16, 0.09, 0.09, 0.07, 0.07, 0.08, 0.10, 0.09, 0.08, 0.17,
        )]
        total_index = 6
        blank_tail = 9
    else:
        headers = [
            Paragraph("SUBJECTS", styles["th"]),
            Paragraph("CA 1", styles["th"]),
            Paragraph("CA 2", styles["th"]),
            Paragraph("EXAM", styles["th"]),
            Paragraph("Total", styles["th"]),
            Paragraph("Average", styles["th"]),
            Paragraph("GRADE", styles["th"]),
            Paragraph("Remark", styles["th"]),
        ]
        col_w = [page_width * part for part in (
            0.20, 0.09, 0.09, 0.09, 0.10, 0.11, 0.10, 0.22,
        )]
        total_index = 4
        blank_tail = 7

    data = [headers]
    for row in report["subjects"]:
        grade_word = row["grade_word"] if row["grade_word"] != "—" else ""
        grade_letter = row["grade_letter"] if row["grade_letter"] != "—" else ""
        if grade_word:
            grade_word = grade_word.title()
        shared = [
            score_cell(row["subject_name"], "td_left"),
        ]
        if include_prior:
            shared.extend(
                [
                    score_cell(_fmt_score(row["term1_total"])),
                    score_cell(_fmt_score(row["term2_total"])),
                ]
            )
        shared.extend(
            [
                score_cell(_fmt_score(row["ca1"])),
                score_cell(_fmt_score(row["ca2"])),
                score_cell(_fmt_score(row["exam"])),
                score_cell(_fmt_score(row["term_total"])),
                score_cell(average_text(row["average_total"])),
                score_cell(grade_letter),
                score_cell(grade_word, "td_left"),
            ]
        )
        data.append(shared)

    if len(data) == 1:
        data.append(
            [Paragraph("No subjects set up for this class yet.", styles["td_left"])]
            + [Paragraph("", styles["td"])] * blank_tail
        )

    class_average = average_text(report.get("class_average"))
    footer = [Paragraph("<b>TOTAL:</b>", styles["td_left"])]
    footer.extend([Paragraph("", styles["td"])] * (total_index - 1))
    footer.append(Paragraph(f"<b>{_fmt_score(report['total'])}</b>", styles["td"]))
    footer.append(Paragraph("<b>Class Average:</b>", styles["td"]))
    footer.append(Paragraph(f"<b>{class_average}</b>", styles["td"]))
    while len(footer) < len(headers):
        footer.append(Paragraph("", styles["td"]))
    data.append(footer)

    scores_table = Table(data, colWidths=col_w, repeatRows=1)
    scores_table.setStyle(
        TableStyle(
            [
                ("ALIGN", (1, 0), (-2, -1), "CENTER"),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("GRID", (0, 0), (-1, -1), 0.6, colors.black),
                ("BOX", (0, 0), (-1, -1), 1, colors.black),
                ("BACKGROUND", (0, 0), (-1, 0), colors.white),
                ("BACKGROUND", (0, -1), (-1, -1), colors.white),
                ("TOPPADDING", (0, 0), (-1, -1), 2),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
                ("LEFTPADDING", (0, 0), (-1, -1), 2),
                ("RIGHTPADDING", (0, 0), (-1, -1), 2),
            ]
        )
    )
    story.append(scores_table)
    story.append(Spacer(1, 2.5 * mm))

    # --- Traits + keys ---
    left_traits = [
        ("Reading", "reading"),
        ("Verbal Fluency", "verbal_fluency"),
        ("Games", "games"),
        ("Handling Tools", "tool_handling"),
        ("Handwriting", "handwriting"),
        ("Leadership", "leadership"),
        ("Punctuality", "punctuality"),
    ]
    right_traits = [
        ("Neatness", "neatness"),
        ("Obedience", "obedience"),
        ("Honesty", "honesty"),
        ("Creativity", "creativity"),
        ("Attentiveness", "attentiveness"),
        ("Self Control", "self_control"),
        ("Politeness", "politeness"),
    ]

    tick_style = ParagraphStyle(
        "tick",
        fontName="ZapfDingbats",
        fontSize=8,
        leading=9,
        alignment=TA_CENTER,
    )

    def traits_table(pairs):
        header = [Paragraph("<b>Traits</b>", styles["small"])]
        header.extend(Paragraph(f"<b>{n}</b>", styles["small"]) for n in (5, 4, 3, 2, 1))
        rows = [header]
        for label, attr in pairs:
            rating = None
            if form:
                rating = getattr(form, attr, None)
            marks = []
            for score in (5, 4, 3, 2, 1):
                marks.append(
                    Paragraph("4", tick_style)
                    if rating == score
                    else Paragraph("", styles["small"])
                )
            rows.append([Paragraph(label, styles["small"]), *marks])
        name_w = page_width * 0.16
        mark_w = page_width * 0.028
        t = Table(rows, colWidths=[name_w, mark_w, mark_w, mark_w, mark_w, mark_w])
        t.setStyle(
            TableStyle(
                [
                    ("GRID", (0, 0), (-1, -1), 0.4, colors.black),
                    ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                    ("ALIGN", (1, 0), (-1, -1), "CENTER"),
                    ("TOPPADDING", (0, 0), (-1, -1), 1),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 1),
                    ("LEFTPADDING", (0, 0), (-1, -1), 2),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 1),
                    ("BACKGROUND", (0, 0), (-1, -1), colors.white),
                ]
            )
        )
        return t

    grade_key = Table(
        [
            [
                Paragraph("<b>Keys to Gradings:</b>", styles["small"]),
                "",
                "",
                "",
            ],
            [
                Paragraph("70-100", styles["small"]),
                Paragraph("<b>A</b>", styles["small"]),
                Paragraph("45-49", styles["small"]),
                Paragraph("<b>D</b>", styles["small"]),
            ],
            [
                Paragraph("60-69", styles["small"]),
                Paragraph("<b>B</b>", styles["small"]),
                Paragraph("40-44", styles["small"]),
                Paragraph("<b>E</b>", styles["small"]),
            ],
            [
                Paragraph("50-59", styles["small"]),
                Paragraph("<b>C</b>", styles["small"]),
                Paragraph("1-39", styles["small"]),
                Paragraph("<b>F</b>", styles["small"]),
            ],
        ],
        colWidths=[
            page_width * 0.07,
            page_width * 0.025,
            page_width * 0.06,
            page_width * 0.025,
        ],
    )
    grade_key.setStyle(
        TableStyle(
            [
                ("SPAN", (0, 0), (-1, 0)),
                ("GRID", (0, 1), (-1, -1), 0.4, colors.black),
                ("BOX", (0, 1), (-1, -1), 0.6, colors.black),
                ("BACKGROUND", (0, 0), (-1, -1), colors.white),
                ("ALIGN", (1, 1), (1, -1), "CENTER"),
                ("ALIGN", (3, 1), (3, -1), "CENTER"),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("TOPPADDING", (0, 0), (-1, -1), 1),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 1),
                ("LEFTPADDING", (0, 0), (-1, -1), 2),
                ("RIGHTPADDING", (0, 0), (-1, -1), 2),
            ]
        )
    )
    rating_lines = [
        "<b>Keys to Ratings:</b>",
        "5. Maintains an Excellent Degree of Observable traits.",
        "4. Maintains high level of the Observable traits.",
        "3. Acceptable level of the Observable traits.",
        "2. Shows minimal regard for the observable trait.",
        "1. Has no regard for the observable trait.",
    ]
    rating_key = Table(
        [[Paragraph(line, styles["small"])] for line in rating_lines]
        + [[Spacer(1, 1.5 * mm)], [grade_key]],
        colWidths=[page_width * 0.30],
    )
    rating_key.setStyle(
        TableStyle(
            [
                ("LEFTPADDING", (0, 0), (-1, -1), 3),
                ("RIGHTPADDING", (0, 0), (-1, -1), 2),
                ("TOPPADDING", (0, 0), (-1, -1), 0.4),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 0.4),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("BOX", (0, 0), (-1, -1), 0.6, colors.black),
                ("BACKGROUND", (0, 0), (-1, -1), colors.white),
            ]
        )
    )

    traits_row = Table(
        [[traits_table(left_traits), traits_table(right_traits), rating_key]],
        colWidths=[page_width * 0.34, page_width * 0.34, page_width * 0.32],
    )
    traits_row.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 1),
                ("RIGHTPADDING", (0, 0), (-1, -1), 1),
                ("BOX", (0, 0), (-1, -1), 0.8, colors.black),
                ("LINEAFTER", (0, 0), (0, 0), 0.4, colors.black),
                ("LINEAFTER", (1, 0), (1, 0), 0.4, colors.black),
                ("BACKGROUND", (0, 0), (-1, -1), colors.white),
            ]
        )
    )
    story.append(traits_row)
    story.append(Spacer(1, 3 * mm))

    story.append(
        Paragraph(
            f"<b>CLASS TEACHER'S COMMENT:</b> {teacher_comment or ''}",
            styles["comment"],
        )
    )
    story.append(Spacer(1, 1.2 * mm))
    story.append(
        Paragraph(
            f"<b>PRINCIPAL'S COMMENT:</b> {principal_comment or ''}",
            styles["comment"],
        )
    )
    story.append(Spacer(1, 4 * mm))

    signature = _report_asset_image(
        "principal-signature.png", 52 * mm, 14 * mm
    ) or _principal_signature_flow(42 * mm, 14 * mm) or Paragraph(
        "______________________________",
        styles["small"],
    )
    stamp = _report_asset_image("school-stamp.png", 46 * mm, 29 * mm) or _SchoolStamp(
        22 * mm
    )
    sig = Table(
        [
            [signature, stamp],
            [
                Paragraph("<b>PRINCIPAL'S SIGNATURE</b>", styles["meta_label"]),
                Paragraph("<b>SCHOOL'S STAMP</b>", styles["meta_label"]),
            ],
        ],
        colWidths=[page_width * 0.55, page_width * 0.45],
    )
    sig.setStyle(
        TableStyle(
            [
                ("ALIGN", (0, 0), (-1, -1), "CENTER"),
                ("VALIGN", (0, 0), (-1, 0), "BOTTOM"),
                ("TOPPADDING", (0, 0), (-1, -1), 1),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 1),
            ]
        )
    )
    story.append(sig)

    doc.build(story, onFirstPage=_paint_report_page, onLaterPages=_paint_report_page)
    return buffer.getvalue()


def _draw_image_safe(c, source, x, y, width, height):
    """Draw an image from path, bytes, or file-like; return True on success."""
    try:
        if isinstance(source, (bytes, bytearray)):
            reader = ImageReader(io.BytesIO(source))
        elif hasattr(source, "read"):
            reader = ImageReader(source)
        else:
            reader = ImageReader(str(source))
        c.drawImage(
            reader,
            x,
            y,
            width=width,
            height=height,
            preserveAspectRatio=True,
            mask="auto",
            anchor="c",
        )
        return True
    except Exception:
        return False


def _draw_circular_photo(c, source, cx, cy, radius, ring_color, ring_width=2):
    """Draw a circular clipped photo (or placeholder) with a ring."""
    c.saveState()
    path = c.beginPath()
    path.circle(cx, cy, radius)
    c.clipPath(path, stroke=0)
    c.setFillColor(BRAND_BLUE_SOFT)
    c.circle(cx, cy, radius, fill=1, stroke=0)
    drawn = False
    if source is not None:
        size = radius * 2
        drawn = _draw_image_safe(c, source, cx - radius, cy - radius, size, size)
    if not drawn:
        c.setFillColor(MUTED)
        c.setFont("Helvetica", 6)
        c.drawCentredString(cx, cy - 2, "PHOTO")
    c.restoreState()
    c.setStrokeColor(ring_color)
    c.setLineWidth(ring_width)
    c.setFillColor(colors.Color(0, 0, 0, alpha=0))
    c.circle(cx, cy, radius, fill=0, stroke=1)
    # Outer thin white ring
    c.setStrokeColor(colors.white)
    c.setLineWidth(1)
    c.circle(cx, cy, radius + 1.2, fill=0, stroke=1)


def build_id_card_pdf(student) -> bytes:
    """Landscape CR80 ID card — modern blue & pink diagonal layout."""
    card = generate_barcode_for_student(student)
    buffer = io.BytesIO()
    page = (85.6 * mm, 53.98 * mm)
    c = canvas.Canvas(buffer, pagesize=page)
    w, h = page

    # Brand palette — mostly blue with pink accents
    BLUE = BRAND_BLUE
    BLUE_DEEP = BRAND_BLUE_DEEP
    BLUE_MID = colors.HexColor("#1A63C4")
    BLUE_MIST = colors.HexColor("#F3F7FC")
    PINK = BRAND_PINK
    PINK_DEEP = colors.HexColor("#D4477A")
    PINK_SOFT = BRAND_PINK_SOFT
    PINK_MIST = colors.HexColor("#FFF5F9")

    class_label = ""
    if student.class_arm:
        class_label = student.class_arm.label or str(student.class_arm)
    gender = (student.gender or "—").title()
    name = (student.full_name or "").strip() or "—"
    student_code = student.student_id or card.barcode_value
    display_name = name if len(name) <= 26 else name[:25] + "…"

    photo_bytes = None
    if getattr(student, "passport_photo", None):
        try:
            with student.passport_photo.open("rb") as fh:
                photo_bytes = fh.read()
        except Exception:
            photo_bytes = None

    # ---------- FRONT ----------
    c.setFillColor(BLUE_MIST)
    c.rect(0, 0, w, h, fill=1, stroke=0)

    # Soft pink wash on the right panel
    c.setFillColor(PINK_MIST)
    wash = c.beginPath()
    wash.moveTo(w * 0.40, 0)
    wash.lineTo(w, 0)
    wash.lineTo(w, h)
    wash.lineTo(w * 0.54, h)
    wash.close()
    c.drawPath(wash, fill=1, stroke=0)

    # Deep blue left panel with elegant diagonal cut
    c.setFillColor(BLUE_DEEP)
    path = c.beginPath()
    path.moveTo(0, 0)
    path.lineTo(0, h)
    path.lineTo(w * 0.40, h)
    path.lineTo(w * 0.26, 0)
    path.close()
    c.drawPath(path, fill=1, stroke=0)

    # Mid-blue inner diagonal for depth
    c.setFillColor(BLUE_MID)
    inner = c.beginPath()
    inner.moveTo(w * 0.18, 0)
    inner.lineTo(w * 0.32, h)
    inner.lineTo(w * 0.40, h)
    inner.lineTo(w * 0.26, 0)
    inner.close()
    c.drawPath(inner, fill=1, stroke=0)

    # Soft pink accent band along the diagonal
    c.setFillColor(PINK)
    band = c.beginPath()
    band.moveTo(w * 0.26, 0)
    band.lineTo(w * 0.40, h)
    band.lineTo(w * 0.455, h)
    band.lineTo(w * 0.315, 0)
    band.close()
    c.drawPath(band, fill=1, stroke=0)

    # Fine white highlight along the pink edge
    c.setStrokeColor(colors.white)
    c.setLineWidth(0.9)
    c.line(w * 0.26, 0, w * 0.40, h)

    # Logo + school name in blue zone
    logo = _logo_path()
    if logo:
        _draw_image_safe(c, logo, 3 * mm, h - 14 * mm, 10 * mm, 10 * mm)
    c.setFillColor(colors.white)
    c.setFont("Helvetica-Bold", 6.2)
    c.drawString(14.5 * mm, h - 7.5 * mm, "PEACE CONCEPT")
    c.drawString(14.5 * mm, h - 10.5 * mm, "INT'L MISSION SCHOOLS")
    c.setFillColor(PINK_SOFT)
    c.setFont("Helvetica", 5)
    c.drawString(14.5 * mm, h - 13.5 * mm, "Student Identity Card")

    # Circular photo on the diagonal seam
    photo_cx, photo_cy, photo_r = 29.5 * mm, h * 0.46, 11.8 * mm
    _draw_circular_photo(c, photo_bytes, photo_cx, photo_cy, photo_r, PINK, ring_width=2.4)
    # Soft outer blue halo
    c.setStrokeColor(BLUE)
    c.setLineWidth(0.8)
    c.circle(photo_cx, photo_cy, photo_r + 2.4, fill=0, stroke=1)

    # Details on the light panel
    text_x = 46 * mm
    c.setFillColor(BLUE_DEEP)
    c.setFont("Helvetica-Bold", 11)
    c.drawString(text_x, h - 15 * mm, display_name)
    # Pink accent underline under name
    c.setStrokeColor(PINK)
    c.setLineWidth(1.3)
    name_w = c.stringWidth(display_name, "Helvetica-Bold", 11)
    c.line(text_x, h - 16.2 * mm, text_x + min(name_w, 28 * mm), h - 16.2 * mm)

    def _field(label_y, value_y, label, value, value_color=INK):
        c.setFillColor(PINK_DEEP)
        c.setFont("Helvetica", 5.5)
        c.drawString(text_x, label_y, label)
        c.setFillColor(value_color)
        c.setFont("Helvetica-Bold", 8.2)
        c.drawString(text_x, value_y, value)

    _field(h - 21.5 * mm, h - 25.5 * mm, "STUDENT ID", student_code, BLUE_DEEP)
    _field(h - 30.5 * mm, h - 34.5 * mm, "CLASS", (class_label or "—")[:20], INK)
    _field(h - 39.5 * mm, h - 43.5 * mm, "GENDER", gender, INK)

    # Front QR — soft pink frame
    qr_size = 14 * mm
    qr_x = w - qr_size - 3 * mm
    qr_y = 4.5 * mm
    c.setFillColor(colors.white)
    c.setStrokeColor(PINK)
    c.setLineWidth(1.0)
    c.roundRect(
        qr_x - 1.2 * mm,
        qr_y - 0.5 * mm,
        qr_size + 2.4 * mm,
        qr_size + 4.2 * mm,
        1.4 * mm,
        fill=1,
        stroke=1,
    )
    if card.qr_image:
        try:
            with card.qr_image.open("rb") as fh:
                qr_bytes = fh.read()
            _draw_image_safe(c, qr_bytes, qr_x, qr_y + 2 * mm, qr_size, qr_size)
        except Exception:
            pass
    c.setFillColor(PINK_DEEP)
    c.setFont("Helvetica-Bold", 4.5)
    c.drawCentredString(qr_x + qr_size / 2, qr_y - 0.1 * mm, "GATE SCAN")

    # Motto in blue zone
    c.setFillColor(PINK_SOFT)
    c.setFont("Helvetica-Oblique", 5)
    c.drawString(3 * mm, 3 * mm, f"“{SCHOOL_MOTTO}”")

    c.showPage()

    # ---------- BACK ----------
    c.setFillColor(BLUE_DEEP)
    c.rect(0, 0, w, h, fill=1, stroke=0)

    # Soft blue mid wash for depth
    c.setFillColor(BLUE)
    mid_wash = c.beginPath()
    mid_wash.moveTo(w * 0.35, 0)
    mid_wash.lineTo(w, 0)
    mid_wash.lineTo(w, h * 0.55)
    mid_wash.close()
    c.drawPath(mid_wash, fill=1, stroke=0)

    # Soft pink / white diagonal corner
    c.setFillColor(PINK_MIST)
    corner = c.beginPath()
    corner.moveTo(0, h)
    corner.lineTo(w * 0.38, h)
    corner.lineTo(0, h * 0.34)
    corner.close()
    c.drawPath(corner, fill=1, stroke=0)

    c.setFillColor(PINK)
    stripe = c.beginPath()
    stripe.moveTo(0, h * 0.34)
    stripe.lineTo(w * 0.38, h)
    stripe.lineTo(w * 0.46, h)
    stripe.lineTo(0, h * 0.21)
    stripe.close()
    c.drawPath(stripe, fill=1, stroke=0)

    c.setStrokeColor(colors.white)
    c.setLineWidth(1.0)
    c.line(0, h * 0.34, w * 0.38, h)

    # Small logo on soft corner
    if logo:
        _draw_image_safe(c, logo, 2.5 * mm, h - 12 * mm, 8.5 * mm, 8.5 * mm)
    c.setFillColor(BLUE_DEEP)
    c.setFont("Helvetica-Bold", 5)
    c.drawString(12 * mm, h - 6.5 * mm, "PEACE CONCEPT")
    c.setFont("Helvetica", 4.5)
    c.drawString(12 * mm, h - 9.2 * mm, "SCHOOLS")

    c.setFillColor(colors.white)
    c.setFont("Helvetica-Bold", 8)
    c.drawString(40 * mm, h - 8 * mm, "Scan at the gate")
    c.setFillColor(PINK_SOFT)
    c.setFont("Helvetica-Bold", 7)
    c.drawString(40 * mm, h - 12 * mm, student_code)

    back_qr = 18.5 * mm
    back_x = (w - back_qr) / 2 + 4 * mm
    back_y = 18.5 * mm
    c.setFillColor(colors.white)
    c.setStrokeColor(PINK)
    c.setLineWidth(1.1)
    c.roundRect(
        back_x - 2 * mm,
        back_y - 2 * mm,
        back_qr + 4 * mm,
        back_qr + 4 * mm,
        2 * mm,
        fill=1,
        stroke=1,
    )
    if card.qr_image:
        try:
            with card.qr_image.open("rb") as fh:
                qr_bytes = fh.read()
            _draw_image_safe(c, qr_bytes, back_x, back_y, back_qr, back_qr)
        except Exception:
            pass

    if card.barcode_image:
        try:
            with card.barcode_image.open("rb") as fh:
                bar_bytes = fh.read()
            bar_w, bar_h = 40 * mm, 5 * mm
            bar_y = 8.6 * mm
            c.setFillColor(colors.white)
            c.roundRect(
                (w - bar_w) / 2 + 2 * mm - 1 * mm,
                bar_y - 0.6 * mm,
                bar_w + 2 * mm,
                bar_h + 1.4 * mm,
                1 * mm,
                fill=1,
                stroke=0,
            )
            _draw_image_safe(
                c,
                bar_bytes,
                (w - bar_w) / 2 + 2 * mm,
                bar_y,
                bar_w,
                bar_h,
            )
        except Exception:
            pass

    c.setFillColor(colors.white)
    c.setFont("Helvetica", 5)
    c.drawCentredString(w / 2, 5.8 * mm, "If found, please return to the school office.")
    c.setFont("Helvetica", 4.6)
    c.drawCentredString(w / 2, 3.4 * mm, SCHOOL_ADDRESS[:72])
    c.setFillColor(PINK_SOFT)
    c.setFont("Helvetica-Oblique", 4.6)
    c.drawCentredString(w / 2, 1.2 * mm, f"Property of {SCHOOL_NAME}")

    c.showPage()
    c.save()
    return buffer.getvalue()
