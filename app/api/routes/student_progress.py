"""Faro student progress, separate from the monthly grade aggregates."""
import hmac
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.deps import get_db
from app.core.residential_scope import has_global_residential_access, require_faro_access, require_record_residential_id
from app.core.roles import ADMIN_ROLE, SUPERVISOR_ROLE, USER_ROLE
from app.helpers.query_filters import OptionalQueryInt
from app.helpers.report_selection import PROGRESS, VALIDATION, ids, return_link, selected
from app.core.platform_permissions import ACCESS_AUTOMATION, user_has_platform_permission
from app.models.school_outcome import SchoolOutcome
from app.models.user import User
from app.services import data_validation as validation
from app.services import student_progress as service

router = APIRouter()
templates = Jinja2Templates(directory="app/templates")
PATH = PROGRESS
PR_TZ = timezone(timedelta(hours=-4))


def local_today():
    return datetime.now(PR_TZ).date()


def scope(request, user, site):
    if user.role not in (USER_ROLE, SUPERVISOR_ROLE, ADMIN_ROLE):
        raise HTTPException(403, "Rol sin acceso al progreso estudiantil.")
    if has_global_residential_access(user):
        return site, True
    active = require_record_residential_id(request, user)
    if site is not None and ids(site) != (active,):
        raise HTTPException(403, "Residencial fuera del alcance de la sesión.")
    return active, False


def grade_scope(proposal_id, site, today):
    # Grade checks span school years. The month only limits attendance checks.
    return dict(proposal_id=proposal_id, residential_id=site, year=today.year, months=(today.month,), today=today)


def display_number(value, signed=False):
    if value is None:
        return "—"
    return format(value, "+.2f" if signed and value > 0 else ".2f").rstrip("0").rstrip(".")


templates.env.filters["grade_number"] = display_number
templates.env.filters["pr_stamp"] = lambda value: value.replace(tzinfo=timezone.utc).astimezone(PR_TZ).strftime("%d/%m/%Y %I:%M %p")


@router.get("/progreso-estudiantil", response_class=HTMLResponse)
def report(
    request: Request, year: OptionalQueryInt = None, participant_id: OptionalQueryInt = None,
    focus: OptionalQueryInt = None, subject: str = "average_grade", view: str = "", review_grade: bool = False,
    compare: str = "auto", user: User = Depends(require_faro_access), db: Session = Depends(get_db),
):
    proposal_id = selected(request.query_params, "proposal_id")
    site, global_view = scope(request, user, selected(request.query_params, "residential_id"))
    today = local_today()
    if (subject not in service.SUBJECTS or view not in ("", "summary", "student")
            or compare not in ("auto", "previous", "within")):
        raise HTTPException(422, "Materia o vista inválida.")
    years, proposals, sites = service.options(db, today, None if global_view else site)
    if year is None:
        year = years[0] if years else service.default_year(today)
    if year not in years and year != service.default_year(today):
        raise HTTPException(422, "Año escolar no disponible.")
    if any(pid not in proposals for pid in ids(proposal_id)):
        raise HTTPException(422, "Propuesta no disponible.")
    if global_view and any(rid not in sites for rid in ids(site)):
        raise HTTPException(422, "Residencial no disponible.")
    if year not in years:
        years.insert(0, year)
    if not global_view:
        sites.setdefault(site, request.session.get("active_residential_name", "Mi residencial"))
    records = service.deliveries(db, today, site, year=year, proposal_id=proposal_id)
    students = service.roster(records, subject, today)
    reviews = service.grade_reviews(db, site)
    service.decisions(db, students, today, reviews, year=year, site=site)
    previous = []
    if students and year - 1 in years:
        previous = service.roster(service.deliveries(
            db, today, site, year=year - 1, proposal_id=proposal_id
        ), subject, today)
    service.compare_years(students, previous, reviews)
    comparable = sum(row["annual"]["change"] is not None for row in students)
    open_year = service.is_open(year, today)
    # If nobody has two marks in the current cycle, show the available comparison.
    annual = bool(previous) and (compare == "previous" or (
        compare == "auto" and open_year and comparable > 0
        and not any(row["metric"]["change"] is not None for row in students)))
    students.sort(key=lambda row: (annual and row["annual"]["change"] is None,
                                   row["name"].casefold(), row["id"]))
    student = None
    if participant_id is not None:
        student = next((row for row in students if row["id"] == participant_id), None)
        if not student:
            raise HTTPException(404, "Participante no disponible en este período.")
    elif students and (view == "student" or (not view and not global_view)):
        student = students[0]
    if student:
        focus = student["site"]
    groups = {}
    for row in students:
        groups.setdefault(row["site"], []).append(row)
    groups = dict(sorted(groups.items(), key=lambda pair: sites[pair[0]]))
    if focus not in groups:
        focus = next((rid for rid, rows in groups.items()
                      if not annual or rows[0]["annual"]["change"] is not None), next(iter(groups), None))
    decision = None
    history, points, ticks = [], [], []
    if student:
        history = service.roster(service.deliveries(
            db, today, site, participant_id=student["id"], proposal_id=proposal_id
        ), subject, today)
        service.decisions(db, history, today, reviews, participant_id=student["id"], site=site)
        decision = service.decision_context(db, today, student, user)
        points, ticks = service.plot_data(student)

    back = return_link(request.query_params.get("back"), VALIDATION)
    origin = return_link(request.query_params.get("origin"), PATH)
    if origin and "participant_id=" in origin:
        origin = None

    def url(**changes):
        params = dict(year=year, proposal_id=proposal_id, residential_id=site if global_view else None,
                      subject=subject, participant_id=student["id"] if student else None,
                      focus=focus, compare=compare, view="student" if student else "summary",
                      back=back, origin=origin)
        params.update(changes)
        return PATH + "?" + urlencode({key: v for key, v in params.items() if v is not None}, doseq=True)

    summary_url = url(view="summary", participant_id=None, back=None, origin=None)
    list_url = (origin or summary_url) + (f"#estudiante-{student['id']}" if student else "#resumen")
    review_url = grade_review = None
    if student and student["annual"]["review_grade"]:
        ref = student["annual"]["grade_ref"]
        if user_has_platform_permission(db, user, ACCESS_AUTOMATION):
            review_url = VALIDATION + "?" + urlencode(dict(view="records", kind="grade",
                grade_ref=ref, back=url(back=None, origin=None)))
        elif user.role == USER_ROLE and student["grade_source"].current_site == site:
            # A Faro-only account can review this transition without opening the automation catalog.
            review_url = url(review_grade=1) + "#comparacion"
            if review_grade:
                filters = grade_scope(student["grade_source"].proposal_id, site, today)
                findings = validation.review(db, user, **filters)["findings"]
                grade_review = next((r for r in findings if r.get("grade_ref") == ref and
                                     r["source_present"] and validation.can_justify(user, r)), None)

    return templates.TemplateResponse(request=request, name="ui/reports/student_progress.html", context={
        "decision": decision, "csrf_token": request.session.setdefault("school_progress_token", secrets.token_urlsafe(32)),
        "current_user": user, "global_view": global_view, "sites": sites, "site": site,
        "groups": groups, "focus": focus, "proposals": proposals, "proposal_id": proposal_id,
        "proposal_ids": ids(proposal_id), "site_ids": ids(site) if global_view else (),
        "back": back, "origin": origin, "summary_url": summary_url, "list_url": list_url, "review_url": review_url,
        "review_requested": review_grade and user.role == USER_ROLE, "grade_review": grade_review,
        "subject": subject, "subjects": service.SUBJECTS, "months": service.MONTHS, "url": url,
        "year": year, "years": years, "open_year": open_year, "status": service.STATUS,
        "student": student, "history": history, "points": points, "ticks": ticks,
        "annual": annual, "can_compare": bool(previous), "comparable": comparable, "compare": compare,
        "previous": next((r for r in previous if student and r["id"] == student["id"]), None),
        "late": any(r["late"] for r in students),
        "students": students, "distribution": service.distribution(students, open_year, annual),
        "breakdowns": {rid: service.distribution(rows, open_year, annual) for rid, rows in groups.items()},
    }, headers={"Cache-Control": "private, no-store", "Referrer-Policy": "same-origin"})


@router.post("/progreso-estudiantil/revision")
def review_transition(
    request: Request, token: str = Form(...), grade_ref: str = Form(...), proposal_id: int = Form(...),
    csrf_token: str = Form(...), action: str = Form(...), verified: str = Form(""),
    note: str = Form(""), back: str = Form(""), user: User = Depends(require_faro_access),
    db: Session = Depends(get_db),
):
    if user.role != USER_ROLE or action not in ("exam", "justify"):
        raise HTTPException(403, "Acción no permitida.")
    site, _ = scope(request, user, None)
    expected = request.session.get("school_progress_token")
    if not expected or not hmac.compare_digest(expected.encode(), csrf_token.encode()):
        raise HTTPException(403, "Actualiza la ficha antes de confirmar.")
    try:
        validation.mutate(db, user, action, grade_scope(proposal_id, site, local_today()),
                          targets=[token], note=note, verified=verified == "yes", grade_ref=grade_ref)
        db.commit()
    except Exception:
        db.rollback()
        raise
    return RedirectResponse((return_link(back, PATH) or PATH) + "#comparacion", status_code=303)


@router.post("/progreso-estudiantil/resultado")
def confirm(
    request: Request, participant_id: int = Form(...), year: int = Form(...),
    residential_id: int = Form(...), grade: str = Form(...), revision: int = Form(...),
    outcome: str = Form(...), csrf_token: str = Form(...), verified: bool = Form(False),
    subject: str = Form("average_grade"), proposal_id: list[int] = Form([]),
    selected_site: list[int] = Form([]), compare: str = Form("auto"),
    back: str = Form(""), origin: str = Form(""), user: User = Depends(require_faro_access),
    db: Session = Depends(get_db),
):
    site, global_view = scope(request, user, residential_id)
    token = request.session.get("school_progress_token")
    if not token or not hmac.compare_digest(token.encode(), csrf_token.encode()):
        raise HTTPException(403, "Actualiza el reporte antes de confirmar.")
    today = local_today()
    if (not verified or subject not in service.SUBJECTS or not 1900 <= year < today.year
            or service.is_open(year, today) or (selected_site and (site not in selected_site or not global_view))
            or compare not in ("auto", "within", "previous")):
        raise HTTPException(422, "Revisa el período y confirma que verificaste el resultado escolar.")
    records = service.deliveries(db, today, site, year=year, participant_id=participant_id,
                                 proposal_id=tuple(proposal_id) or None)
    if not records:
        raise HTTPException(404, "Participante no disponible en este período.")
    student = service.summarize(records, subject, year, today)
    service.decisions(db, [student], today, service.grade_reviews(db, site),
                      year=year, participant_id=participant_id, site=site)
    decision = service.decision_context(db, today, student, user)
    if not decision or decision.get("reason") or not decision["can_confirm"]:
        raise HTTPException(403, "No tienes permiso para confirmar este resultado.")
    if revision != decision["revision"] or grade != student["grade"]:
        raise HTTPException(409, "El expediente cambió. Actualiza la página antes de confirmar.")
    if outcome not in decision["choices"]:
        raise HTTPException(422, "Selecciona un resultado válido para el grado.")
    db.add(SchoolOutcome(participant_id=participant_id, school_year=year, residential_id=site,
                         grade_level=grade, revision=revision + 1, outcome=outcome,
                         user_id=user.user_id, username=user.username,
                         confirmed_at=datetime.now(timezone.utc).replace(tzinfo=None)))
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, "No se guardó el resultado. Actualiza la página para verificarlo.") from exc
    params = dict(participant_id=participant_id, year=year, subject=subject, compare=compare,
                  residential_id=selected_site, proposal_id=proposal_id)
    for key, value in (("back", return_link(back, VALIDATION)), ("origin", return_link(origin, PATH))):
        if value:
            params[key] = value
    return RedirectResponse(PATH + "?" + urlencode(params, doseq=True) + "#resultado", status_code=303)
