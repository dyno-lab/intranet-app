"""One monthly Faro calendar, independent of proposals and residential scope."""
import hmac
import json
import secrets
from calendar import Calendar, SUNDAY, monthrange
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import get_db
from app.core.residential_scope import require_faro_access
from app.helpers.query_filters import OptionalQueryInt
from app.models.activity_code import ActivityCode
from app.models.user import User
from app.services.notifications import announce_work_plan
from app.services.participant_courses import MONTHS
from app.services.work_plan import (
    KINDS, PLAN_EDITOR_ROLES, SERVICES, WEEKDAYS, Change, catalog_groups, change_plan, empty_plan,
    individual_entries, primary_service, service_codes, weekly_dates,
)
from app.services.work_plan_pdf import build_work_plan_pdf
from app.services.work_plan_progress import monthly_progress
from app.services.work_plan_store import PlanConflict, read_plan, write_plan

router = APIRouter(prefix="/ui/plan-trabajo")
templates = Jinja2Templates(directory="app/templates")
HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
PR = timezone(timedelta(hours=-4))
EXAMPLE_MONTH = (2026, 12)
MESSAGES = {
    "save": "Borrador guardado. Solo los supervisores y administradores pueden ver los cambios.",
    "discard": "Borrador descartado.",
    "publish": "Plan publicado. Todos los residenciales de Faro pueden consultarlo.",
}


def _example(user, year, month):
    # This is the supplied document, never the unpublished edits.
    if user.role not in PLAN_EDITOR_ROLES:
        raise HTTPException(403, "La vista previa es para supervisión y administración.")
    if (year, month) != EXAMPLE_MONTH:
        raise HTTPException(422, "La copia corresponde a diciembre de 2026.")
    path = Path(__file__).resolve().parents[2] / "assets" / "work-plans" / "2026-12.json"
    return individual_entries(json.loads(path.read_text(encoding="utf-8")))


def _draft(state):
    return individual_entries(state.draft) if state.draft is not None else None


def _require_editor(user):
    if user.role not in PLAN_EDITOR_ROLES:
        raise HTTPException(403, "Solo los supervisores y administradores pueden editar el plan de trabajo.")


def _editor(request: Request, user: User = Depends(require_faro_access)):
    _require_editor(user)
    token = request.session.get("work_plan_csrf")
    supplied = request.headers.get("X-CSRF-Token", "")
    if not token or not hmac.compare_digest(token.encode(), supplied.encode()):
        raise HTTPException(403, "Actualiza el calendario antes de guardar.")
    return user


def _period(year, month):
    if not 2000 <= year <= 2100 or not 1 <= month <= 12:
        raise HTTPException(422, "Selecciona un mes y un año válidos.")


@router.get("", response_class=HTMLResponse)
def calendar_page(request: Request, year: OptionalQueryInt = None, month: OptionalQueryInt = None,
                  day: OptionalQueryInt = None, edit: bool = False, tab: str = "calendar", example: bool = False,
                  db: Session = Depends(get_db), user: User = Depends(require_faro_access)):
    can_edit = user.role in PLAN_EDITOR_ROLES
    if edit:
        _require_editor(user)
    today = datetime.now(PR).date()
    year = today.year if year is None else year
    month = today.month if month is None else month
    _period(year, month)
    state = read_plan(db, year, month)
    if example and edit:
        raise HTTPException(422, "Para editar la copia, úsala primero como borrador.")
    if not edit and state.revision == 0 and (year, month) == EXAMPLE_MONTH and can_edit:
        example = True
    editing_draft = edit and state.draft is not None
    plan = (state.draft if editing_draft else state.published) or empty_plan()
    if edit:
        plan = individual_entries(plan)
    if example:
        plan = _example(user, year, month)
    days = monthrange(year, month)[1]
    entries = {n: [] for n in range(1, days + 1)}
    for i, event in enumerate(plan["events"]):
        entries[event["day"]].append({**event, "index": i})
    current = today.day if (today.year, today.month) == (year, month) else None
    if day not in entries:
        day = current or next((n for n in entries if entries[n]), 1)
    status = "Enmendado" if state.version > 1 else "Publicado" if state.version else "Sin publicar"
    context = {
        "current_user": user, "can_edit": can_edit, "edit": edit,
        "year": year, "month": month, "months": MONTHS, "month_name": dict(MONTHS)[month],
        "day": day, "today": current, "days": days, "weekdays": WEEKDAYS,
        "weeks": Calendar(firstweekday=SUNDAY).monthdayscalendar(year, month),
        "plan": plan, "entries": entries, "services": SERVICES, "kinds": KINDS, "service_codes": service_codes,
        "primary_service": primary_service,
        "topic_services": (*SERVICES, "Otros") if any(
            primary_service(t["code"]) == "Otros" for t in plan["topics"]) else SERVICES,
        "status": "Vista previa" if example else "Borrador" if editing_draft else status,
        "example": example, "version": 0 if example else state.version,
        "can_copy": example and can_edit and not state.published and not state.draft,
        "published_at": state.published_at.astimezone(PR) if state.published_at else None,
        "tab": tab if tab == "topics" or (edit and tab == "settings") else "calendar",
        "notice": MESSAGES.get(request.query_params.get("result")) if can_edit else None,
    }
    if edit or context["can_copy"]:
        context.update(csrf=request.session.setdefault("work_plan_csrf", secrets.token_urlsafe(32)),
                       revision=state.revision)
    if edit:
        activities = db.scalars(select(ActivityCode).where(ActivityCode.is_active == True))  # noqa: E712
        context.update(
            has_draft=editing_draft, catalog=catalog_groups(activities),
            repeats={d: weekly_dates(plan, d, days) for d in entries},
        )
    return templates.TemplateResponse(request=request, name="ui/work_plan.html", context=context, headers=HEADERS)


@router.get("/cumplimiento", response_class=HTMLResponse)
def progress_page(request: Request, year: int, month: int, draft: bool = False, example: bool = False,
                  db: Session = Depends(get_db), user: User = Depends(require_faro_access)):
    if user.role not in PLAN_EDITOR_ROLES:
        raise HTTPException(403, "El seguimiento es para supervisión y administración.")
    _period(year, month)
    if example and draft:
        raise HTTPException(422, "Selecciona una sola versión para comparar.")
    if example:
        plan = _example(user, year, month)
        source = "Ejemplo de diciembre"
    else:
        state = read_plan(db, year, month)
        plan = _draft(state) if draft else state.published
        source = "Borrador guardado" if draft else f"Plan publicado · Versión {state.version}"
    if plan is None:
        raise HTTPException(404, "No hay un plan disponible para esa selección.")
    context = {
        "current_user": user, "year": year, "month": month, "month_name": dict(MONTHS)[month],
        "source": source, "draft": draft, "example": example,
        "report": monthly_progress(db, user, year, month, plan, today=datetime.now(PR).date()),
    }
    return templates.TemplateResponse(request=request, name="ui/work_plan_progress.html",
                                      context=context, headers=HEADERS)


@router.get("/pdf")
def plan_pdf(year: int, month: int, draft: bool = False, example: bool = False, db: Session = Depends(get_db),
             user: User = Depends(require_faro_access)):
    if draft:
        _require_editor(user)
    _period(year, month)
    if example:
        plan = _example(user, year, month)
        version = 0
    else:
        state = read_plan(db, year, month)
        plan = _draft(state) if draft else state.published
        version = 0 if draft else state.version
    if plan is None:
        raise HTTPException(404, "No hay un plan disponible para imprimir.")
    pdf = build_work_plan_pdf(year, month, plan, version)
    filename = f"plan_faro_{year}_{month:02d}{'_borrador' if not version else ''}.pdf"
    return Response(pdf, media_type="application/pdf", headers={
        **HEADERS, "Content-Disposition": f'inline; filename="{filename}"',
    })


@router.post("/{action}")
def update(action: str, change: Change, user: User = Depends(_editor), db: Session = Depends(get_db)):
    year, month = change.year, change.month
    try:
        state = read_plan(db, year, month)
        if state.revision != change.revision:
            raise PlanConflict
        operation = action if action in {"publish", "discard"} else "save"
        plan = None
        if action == "copy":
            if state.draft is not None or state.published is not None:
                raise HTTPException(409, "Ya hay un plan o borrador para este mes. Se conserva su contenido.")
            plan = _example(user, year, month)
        elif operation == "save":
            source = individual_entries(state.draft or state.published or empty_plan())
            activity = db.get(ActivityCode, change.activity_code_id) if change.activity_code_id else None
            try:
                plan = change_plan(source, action, change, activity=activity)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            if plan == source:
                raise HTTPException(422, "No hay cambios para guardar.")
        elif operation == "publish" and state.draft is not None:
            plan = _draft(state)
            if not any(state.draft[k] for k in ("events", "topics", "pay", "check")):
                raise HTTPException(422, "Añade contenido al plan antes de publicarlo.")
            if plan == state.published:
                raise HTTPException(422, "El borrador coincide con el plan publicado. Puedes descartarlo.")
        saved = write_plan(db, year, month, change.revision, operation, user.user_id, plan)
        if operation == "publish":
            announce_work_plan(db, user, year, month, saved.version)
        db.commit()
    except PlanConflict as exc:
        db.rollback()
        raise HTTPException(409, "El plan cambió. Actualiza la página para ver la última versión.") from exc
    except Exception:
        db.rollback()
        raise
    return {"result": operation}
