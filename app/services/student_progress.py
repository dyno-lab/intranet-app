"""Student progress from Faro's monthly grade deliveries, never carried forward."""
from collections import defaultdict
from datetime import date
from hashlib import sha256
import json

from sqlalchemy import and_, or_, select

from app.helpers.report_selection import ids
from app.models.data_validation import DataValidationIssue
from app.models.participant import Participant
from app.models.person import Person
from app.models.proposal import Proposal
from app.models.proposal_participant import ProposalParticipant as Snapshot
from app.models.residential import Residential
from app.models.school_outcome import SchoolOutcome
from app.models.school_grade_report import SchoolGradeReport as Report
from app.models.school_grade_report_item import SchoolGradeReportItem as Item
from app.services.participant_residency import monthly_snapshot_join


SUBJECTS = {
    "average_grade": "Promedio", "spanish_grade": "Español", "english_grade": "Inglés",
    "math_grade": "Matemáticas", "science_grade": "Ciencias",
    "social_studies_grade": "Estudios Sociales",
    **{f"elective_{n}_grade": f"Electiva {n}" for n in range(1, 5)},
}
MONTHS = {8: "Ago", 9: "Sep", 10: "Oct", 11: "Nov", 12: "Dic",
          1: "Ene", 2: "Feb", 3: "Mar", 4: "Abr", 5: "May"}
TRENDS = {"up": "Mejoraron", "down": "Bajaron", "flat": "Sin cambio", "missing": "Sin comparación"}
OUTCOMES = {"promoted": "Promovidos", "retained": "No promovidos",
            "graduated": "Graduados", "pending": "Por confirmar"}
STATUS = {"promoted": "Pasó de grado", "retained": "No promovido",
          "graduated": "Graduación", "pending": "Por confirmar", "open": "En curso"}


def school_year(year, month):
    if month not in MONTHS:
        return None
    return year if month >= 8 else year - 1


def default_year(today: date):
    return today.year if today.month >= 8 else today.year - 1


def is_open(year, today):
    return today < date(year + 1, 5, 31)


def comparison(values):
    points = [(i, value) for i, value in enumerate(values) if value is not None]
    first = points[0][1] if points else None
    last = points[-1][1] if points else None
    change = last - first if len(points) > 1 else None
    recent = last - points[-2][1] if len(points) > 1 else None
    trend = "missing" if change is None else "up" if change > 0 else "down" if change < 0 else "flat"
    return dict(first=first, last=last, change=change, recent=recent, trend=trend, points=points)


def closing_month(month):
    # Only the audited June 2026 backlog passes available_reports. It is one closing
    # period with May, never an additional summer observation.
    return 5 if month == 6 else month


def cycle_filter(year):
    return or_(and_(Report.report_year == year, Report.report_month >= 8),
               and_(Report.report_year == year + 1, Report.report_month <= 6))


def available_reports(today, residential_id):
    late_close = and_(
        Report.report_year == 2026, Report.report_month == 6,
        Report.proposal_id.in_(select(Proposal.proposal_id).where(Proposal.name == "2025-000094-B")),
    )
    criteria = [
        or_(Report.report_month.in_(MONTHS), late_close),
        Report.report_year * 12 + Report.report_month <= today.year * 12 + today.month,
    ]
    if residential_id is not None:
        criteria.append(Report.residential_id.in_(ids(residential_id)))
    return criteria


def options(db, today, residential_id):
    records = db.execute(
        select(Report.report_year, Report.report_month, Proposal.proposal_id, Proposal.name,
               Residential.residential_id, Residential.name)
        .select_from(Report).join(Proposal, Proposal.proposal_id == Report.proposal_id)
        .outerjoin(Residential, Residential.residential_id == Report.residential_id)
        .where(*available_reports(today, residential_id)).distinct()
    )
    years, proposals, sites = set(), {}, {}
    for year, month, pid, name, rid, site in records:
        years.add(school_year(year, closing_month(month)))
        proposals[pid] = name
        sites[rid or 0] = site or "Sin residencial"
    return sorted(years, reverse=True), dict(sorted(proposals.items(), key=lambda p: p[1])), sites


def delivery_order():
    return Report.report_year, Report.report_month, Item.updated_at, Item.report_item_id


def deliveries(db, today, residential_id, *, year=None, proposal_id=None, participant_id=None):
    # Use the residential recorded on each report, even after a transfer.
    criteria = available_reports(today, residential_id)
    if year is not None:
        criteria.append(cycle_filter(year))
    if proposal_id is not None:
        criteria.append(Report.proposal_id.in_(ids(proposal_id)))
    if participant_id is not None:
        criteria.append(Item.participant_id == participant_id)
    return db.execute(
        select(Item.participant_id, Item.grade_level, Item.report_item_id, Report.report_id,
               *[getattr(Item, field) for field in SUBJECTS],
               Report.report_year, Report.report_month, Report.residential_id, Report.proposal_id,
               Participant.nombre, Participant.apellido_paterno, Participant.apellido_materno,
               Participant.expediente_num, Participant.residential_id.label("current_site"),
               Snapshot.nombre.label("old_first"), Snapshot.apellido_paterno.label("old_last"),
               Snapshot.apellido_materno.label("old_second"), Snapshot.expediente_num.label("old_file"))
        .select_from(Report).join(Item, Item.report_id == Report.report_id)
        .join(Participant, Participant.participant_id == Item.participant_id)
        .outerjoin(Person, Person.legacy_participant_id == Participant.participant_id)
        .outerjoin(Snapshot, monthly_snapshot_join(Report.proposal_id, Report.residential_id,
                                                  Report.report_year, Report.report_month))
        .where(*criteria)
        .order_by(*delivery_order())
    ).all()


def summarize(rows, subject, year, today):
    """One participant per cycle. Same-month overlaps use the latest recorded mark per field."""
    latest = rows[-1]
    history = latest.residential_id != latest.current_site
    if history:
        name = (latest.old_first, latest.old_last, latest.old_second)
        file_number = latest.old_file
    else:
        name = (latest.nombre, latest.apellido_paterno, latest.apellido_materno)
        file_number = latest.expediente_num
    months = {}
    late_fields = set()
    for row in rows:
        values = months.setdefault(closing_month(row.report_month), {})
        for key in SUBJECTS:
            mark = getattr(row, key)
            if mark is None:
                continue
            if row.report_month == 6:
                if key in values:  # A real May mark, including zero, takes priority.
                    continue
                late_fields.add(key)
            values[key] = mark
    summaries = {}
    for key in SUBJECTS:
        marks = [month.get(key) for month in months.values()]
        stat = comparison(marks)
        month = list(months)[stat["points"][-1][0]] if stat["points"] else None
        label = "Jun 2026 · tardía" if key in late_fields else (
            f"{MONTHS[month]} {year if month >= 8 else year + 1}" if month else "Sin nota")
        summaries[key] = dict(marks=marks, label=label, late=key in late_fields, **stat)
    source = next((row for row in reversed(rows) if row.grade_level), None)
    grade = source.grade_level if source else None
    return dict(id=latest.participant_id, name=" ".join(s for s in name if s) or "Expediente histórico",
                file=file_number, grade=grade, grade_source=source, site=latest.residential_id or 0, year=year,
                months=list(months), late=any(r.report_month == 6 for r in rows), stats=summaries,
                overlap=len({row.report_month for row in rows}) < len(rows),
                status="open" if is_open(year, today) else "pending",
                metric=summaries[subject])


def roster(records, subject, today):
    by_student = defaultdict(list)
    for row in records:
        year = school_year(row.report_year, closing_month(row.report_month))
        by_student[(row.participant_id, year)].append(row)
    return [summarize(rows, subject, year, today) for (_, year), rows in by_student.items()]


def grade_needs_review(before, after):
    """A repeated grade is not evidence of a mistake. K, EE and blanks lack a numeric step."""
    return bool(before and after and before.isdecimal() and after.isdecimal()
                and int(after) - int(before) not in (0, 1))


def grade_reference(year, previous, current):
    # Identify the academic transition, not a monthly delivery, name or reusable file number.
    values = [current.participant_id, year, previous.proposal_id, previous.residential_id,
              previous.grade_level, current.proposal_id, current.residential_id, current.grade_level]
    return sha256(json.dumps(values).encode()).hexdigest()


def grade_reviews(db, site):
    """Both the comparison and the preceding May closure use the same verified transition."""
    reviews = {}
    query = select(DataValidationIssue.evidence_json).where(
        DataValidationIssue.kind == "grade", DataValidationIssue.status == "justified")
    if site is not None:
        query = query.where(DataValidationIssue.residential_id.in_(ids(site)),
                            DataValidationIssue.other_residential_id.in_(ids(site)))
    for evidence in db.scalars(query):
        data = json.loads(evidence)
        if data.get("grade_ref"):
            reviews[data["grade_ref"]] = "exam" if data.get("exam_confirmed") is True else "justified"
    return reviews


def latest_grades(db, today, residential_id, *criteria):
    """Use the same last non-empty grade across proposals for validation and promotion."""
    records = db.execute(
        select(Item.participant_id, Item.grade_level, Report.report_year, Report.report_month,
               Report.report_id, Report.proposal_id, Report.residential_id)
        .select_from(Report).join(Item, Item.report_id == Report.report_id)
        .where(*available_reports(today, residential_id), *criteria,
               Report.residential_id.is_not(None), Item.grade_level.is_not(None))
        .order_by(*delivery_order())
    )
    latest = {}
    for row in records:
        if row.grade_level:
            year = school_year(row.report_year, closing_month(row.report_month))
            latest[row.participant_id, year] = row
    return latest


def grade_transitions(db, today, residential_id, linked_ids):
    """Latest grade of two consecutive cycles. Admission to the later proposal scopes the finding."""
    latest = latest_grades(db, today, residential_id, Item.participant_id.in_(linked_ids))
    for (participant_id, year), current in latest.items():
        previous = latest.get((participant_id, year - 1))
        if previous and grade_needs_review(previous.grade_level, current.grade_level):
            yield year, previous, current


def compare_years(students, previous, reviews):
    prior = {row["id"]: row for row in previous}
    for row in students:
        before = prior.get(row["id"])
        metric = before["metric"] if before else None
        initial = metric["last"] if metric else None
        latest = row["metric"]["last"]
        old_grade = before["grade"] if before else None
        new_grade = row["grade"]
        review = grade_needs_review(old_grade, new_grade)
        ref = grade_reference(row["year"], before["grade_source"], row["grade_source"]) if review else None
        row["annual"] = dict(previous=initial, current=latest, review_grade=review and ref not in reviews,
                             grade_ref=ref, exam_confirmed=reviews.get(ref) == "exam", justified=ref in reviews,
                             label=metric["label"] if metric else "Sin nota",
                             grade=old_grade,
                             **comparison([initial, latest]))


def distribution(students, open_year, annual=False):
    labels = TRENDS if open_year or annual else OUTCOMES
    counts = dict.fromkeys(labels, 0)
    for student in students:
        key = student["annual"]["trend"] if annual else (
            student["metric"]["trend"] if open_year else student["status"])
        counts[key] += 1
    return [(key, label, counts[key]) for key, label in labels.items()]


def plot_data(student):
    points = student["metric"]["points"]
    if not points:
        return [], []
    floor = max(0, min(60, int(min(value for _, value in points) // 10) * 10 - 10))

    def y(value):
        return round((100 - float(value)) * 100 / (100 - floor), 3)

    def x(month):
        return round(list(MONTHS).index(month) * 100 / 9, 3)

    ticks = list(range(100, floor, -10 if floor >= 50 else -20)) + [floor]
    return ([(x(student["months"][i]), y(value), value) for i, value in points],
            [(y(value), value) for value in ticks])


def apply_progression(student, grades, reviews):
    """Derive the outcome of the earlier cycle. Never create a manual confirmation on read."""
    pid, year = student["id"], student["year"]
    before, after = grades.get((pid, year)), grades.get((pid, year + 1))
    if not before or (before.residential_id, before.grade_level) != (student["site"], student["grade"]):
        return
    if not after:
        if before.grade_level == "12":
            student["closing_label"] = "Confirmar graduación"
        return
    if not before.grade_level.isdecimal() or not after.grade_level.isdecimal():
        return
    old, new = int(before.grade_level), int(after.grade_level)
    if not (1 <= old <= 12 and 1 <= new <= 12):
        return
    student["next_grade"] = after.grade_level
    if new == old + 1:
        student.update(status="promoted", automatic=True, closing_label="Pasó de grado · Automático")
    elif new == old:
        student["closing_label"] = "Posible repetición · Revisar"
    elif new < old:
        student["closing_label"] = "Revisar grado"
    else:
        review = reviews.get(grade_reference(year + 1, before, after))
        if review == "exam":
            student.update(status="promoted", automatic=True, closing_label="Promovido por examen")
        elif not review:
            student["closing_label"] = "Verificar promoción por examen"


def decisions(db, students, today, reviews, *, year=None, participant_id=None, site=None):
    """A manual decision, including an explicit reopening, takes precedence over inference."""
    closed = [s for s in students if s["status"] != "open"]
    if not closed:
        return
    query = select(SchoolOutcome)
    criteria = []
    if year is not None:
        query = query.where(SchoolOutcome.school_year == year)
        criteria.append(or_(cycle_filter(year), cycle_filter(year + 1)))
    if participant_id is not None:
        query = query.where(SchoolOutcome.participant_id == participant_id)
        criteria.append(Item.participant_id == participant_id)
    if site is not None:
        query = query.where(SchoolOutcome.residential_id.in_(ids(site)))
    latest = {}
    for event in db.scalars(query.order_by(SchoolOutcome.revision)):
        latest[(event.participant_id, event.school_year)] = event
    grades = latest_grades(db, today, site, *criteria)
    for student in closed:
        event = latest.get((student["id"], student["year"]))
        if event and event.residential_id == student["site"] and event.grade_level == student["grade"]:
            student["status"] = event.outcome
        else:
            apply_progression(student, grades, reviews)


def decision_context(db, today, student, user):
    """Validation uses the latest source across proposals, independent of display filters."""
    if student["status"] == "open":
        return None
    if not student["site"] or not student["grade"]:
        return {"reason": "Falta el grado o el residencial para confirmar el resultado."}
    pid, year = student["id"], student["year"]
    latest = db.execute(
        select(Report.residential_id, Item.grade_level)
        .select_from(Report).join(Item, Item.report_id == Report.report_id)
        .where(*available_reports(today, None), Item.participant_id == pid,
               cycle_filter(year))
        .order_by(Report.report_year.desc(), Report.report_month.desc(),
                  Item.updated_at.desc(), Item.report_item_id.desc()).limit(1)
    ).first()
    if not latest or (latest.residential_id, latest.grade_level) != (student["site"], student["grade"]):
        return {"reason": "La confirmación corresponde al residencial y grado de la última entrega del año escolar."}
    events = list(db.scalars(select(SchoolOutcome).where(
        SchoolOutcome.participant_id == pid, SchoolOutcome.school_year == year
    ).order_by(SchoolOutcome.revision.desc())))
    revision = events[0].revision if events else 0
    choices = {"promoted": "Pasó de grado", "retained": "No promovido"}
    if student["grade"] == "12":
        choices = {"graduated": "Graduación", "retained": "No promovido"}
    if events or student.get("automatic"):
        choices["pending"] = "Por confirmar"
    if events:
        choices.pop(student["status"], None)
    visible = [event for event in events if event.residential_id == student["site"]]
    local = (user.role == "user" and getattr(user, "_active_residential_id", None) == student["site"]
             and student["grade_source"].current_site == student["site"]
             and (not events or events[0].residential_id == student["site"]))
    return {"events": visible, "revision": revision, "choices": choices,
            "can_confirm": local or user.role in ("admin", "supervisor")}
