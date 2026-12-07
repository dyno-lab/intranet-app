from __future__ import annotations

import csv
import io
from datetime import date
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from app.helpers.community_templates import templates
from app.helpers.community_dates import community_date
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.deps import get_db
from app.core.puerto_rico import MUNICIPALITIES
from app.core.community_access import (
    CONTEXT_KEY, CommunityContext, csrf_token, require_community_access,
    require_community_admin, require_community_context, require_community_writer, require_community_supervisor,
    require_programs, validate_csrf,
)
from app.models.community import CPFiscalYear, CPParticipant, CPParticipantProgram, CPProgram
from app.models.community_catalog import CPProfileField, CPProfileValue
from app.services.community import associate_participant_programs, create_fiscal_year, create_participant, create_program, update_participant
from app.services.community import delete_participant, delete_program, next_participant_number, program_usage, update_program
from app.services.community import INTAKE_FIELDS, INTAKE_ORIGINS
from app.services.community_catalog import form_catalogs, save_profile_values, validate_categories
from app.services.community_activity import copy_fiscal_configuration
from app.services.community_identity import linked_identity, has_identity_review, pending_identity_review
from app.services.community_identity_registration import prepare_registration_identity, save_registration_identity
from app.services.community_duplicates import confirmed_duplicate, duplicate_confirmation, duplicate_participants
from app.services.community_participants import (
    filtered_query, participant_query, participant_search, participant_sync_notices,
    program_links, registration_dashboard, roster_filters, roster_page,
)
from app.services.community_record import participant_record
from app.services.community_years import fiscal_year_management

router = APIRouter(prefix="/community", tags=["community"])
PERSONAL_FIELDS = (
    "nombre", "inicial", "apellido_paterno", "apellido_materno", "genero",
    "fecha_nacimiento", "primera_vez", "escolaridad_participante",
    "composicion_familiar", "grupo_familiar", "fuente_ingreso_principal",
    "rango_ingreso", "relacion_familiar", "estatus", "direccion_fisica",
    "pueblo", "telefono", "email",
    "fecha_solicitud", "procedencia_solicitud", "emergencia_nombre", "emergencia_relacion", "emergencia_telefono",
)


def _render(request: Request, name: str, context: CommunityContext, **values):
    return templates.TemplateResponse(request=request, name=f"community/{name}.html", context={
        "request": request, "current_user": context.user, "cp": context,
        "csrf_token": csrf_token(request), "message": request.query_params.get("msg"),
        "error": request.query_params.get("error"), "today": date.today(), **values,
    })


def _redirect(path: str, *, message: str | None = None, error: str | None = None):
    query = urlencode({"error": error} if error else {"msg": message})
    return RedirectResponse(f"{path}?{query}", status_code=303)


def _participant_form_response(request, context, db, **values):
    participant = values.get("participant")
    catalogs = form_catalogs(db, participant.participant_id if participant else None)
    catalogs['intake_origins'] = INTAKE_ORIGINS
    for field in catalogs["profile_fields"]:
        key = f"profile_{field.field_id}"
        if key in values.get("values", {}):
            catalogs["profile_values"][field.field_id] = values["values"][key]
    if participant is not None:
        return _render(request, "participant_form", context, **catalogs, **values)
    preview_year, record_preview = None, None
    if context.role != "viewer":
        try:
            preview_year = int(values.get("values", {}).get("exp_year", date.today().year))
            record_preview = next_participant_number(db, preview_year)
        except (ValueError, TypeError):
            preview_year = None
    return _render(request, "participants", context, **catalogs, **values,
                   record_preview=record_preview, record_preview_year=preview_year,
                   **roster_page(db, context, request.query_params), dashboard=registration_dashboard(db, context))


def _participant_query(context: CommunityContext):
    return participant_query(context)


@router.get("/login")
def entry(request: Request, access: CommunityContext = Depends(require_community_access)):
    return _render(request, "entry", access)


@router.post("/context")
def choose_context(request: Request, program: str = Form(...), token: str = Form(...),
                   access: CommunityContext = Depends(require_community_access)):
    validate_csrf(request, token)
    if program == "all":
        request.session[CONTEXT_KEY] = "all"
    else:
        try:
            program_id = int(program)
        except ValueError:
            raise HTTPException(403, "Programa no autorizado.")
        if program_id not in access.program_ids:
            raise HTTPException(403, "Programa no autorizado.")
        request.session[CONTEXT_KEY] = program_id
    return RedirectResponse("/community", status_code=303)


@router.get("")
def home(request: Request, db: Session = Depends(get_db),
         context: CommunityContext = Depends(require_community_context)):
    count = db.scalar(select(func.count()).select_from(_participant_query(context).subquery())) or 0
    program_counts = dict(db.execute(select(
        CPParticipantProgram.program_id, func.count(CPParticipantProgram.participant_id)
    ).where(CPParticipantProgram.program_id.in_(context.visible_program_ids)).group_by(
        CPParticipantProgram.program_id
    )).all())
    recent_participants = db.scalars(_participant_query(context).order_by(
        CPParticipant.created_at.desc(), CPParticipant.participant_id.desc()).limit(5)).all()
    recent_programs = program_links(db, context, [p.participant_id for p in recent_participants])
    return _render(request, "home", context, participant_count=count, program_counts=program_counts,
                   recent_participants=recent_participants, recent_programs=recent_programs)


@router.get("/programs")
def programs(request: Request, db: Session = Depends(get_db), context: CommunityContext = Depends(require_community_admin)):
    locked, used = program_usage(db, context.visible_program_ids)
    return _render(request, "programs", context, municipalities=MUNICIPALITIES,
                   locked_program_ids=locked, used_program_ids=used)


@router.post("/programs")
def add_program(request: Request, code: str = Form(...), name: str = Form(...),
                municipality: str = Form(""),
                token: str = Form(...), db: Session = Depends(get_db),
                context: CommunityContext = Depends(require_community_admin)):
    validate_csrf(request, token)
    try:
        create_program(db, code, name, municipality)
        db.commit()
    except ValueError as exc:
        db.rollback()
        return _redirect("/community/programs", error=str(exc))
    except IntegrityError:
        db.rollback()
        return _redirect("/community/programs", error="Ya existe un programa con ese código.")
    return _redirect("/community/programs", message="Programa creado correctamente.")


@router.post("/programs/{program_id}/edit")
def edit_program(request: Request, program_id: int, code: str = Form(...), name: str = Form(...),
                 municipality: str = Form(""), token: str = Form(...), db: Session = Depends(get_db),
                 context: CommunityContext = Depends(require_community_admin)):
    validate_csrf(request, token)
    require_programs(context, [program_id])
    try:
        update_program(db, program_id, code, name, municipality)
        db.commit()
    except ValueError as exc:
        db.rollback()
        return _redirect("/community/programs", error=str(exc))
    except IntegrityError:
        db.rollback()
        return _redirect("/community/programs", error="Ya existe un programa con ese código.")
    return _redirect("/community/programs", message="Programa actualizado correctamente.")


@router.post("/programs/{program_id}/delete")
def remove_program(request: Request, program_id: int, token: str = Form(...), db: Session = Depends(get_db),
                   context: CommunityContext = Depends(require_community_admin)):
    validate_csrf(request, token)
    require_programs(context, [program_id])
    try:
        delete_program(db, program_id)
        db.commit()
    except ValueError as exc:
        db.rollback()
        return _redirect("/community/programs", error=str(exc))
    except IntegrityError:
        db.rollback()
        return _redirect("/community/programs", error="No se puede eliminar: el programa tiene datos asociados.")
    if request.session.get(CONTEXT_KEY) == program_id:
        request.session[CONTEXT_KEY] = "all"
    return _redirect("/community/programs", message="Programa eliminado correctamente.")


@router.get("/fiscal-years")
def fiscal_years(request: Request, db: Session = Depends(get_db),
                 context: CommunityContext = Depends(require_community_admin)):
    return _render(request, "fiscal_years", context, **fiscal_year_management(db, context))


@router.post("/fiscal-years/program-period")
def add_program_period(request: Request, program_id: int = Form(...), code: str = Form(""),
                       name: str = Form(""), start_date: date | None = Form(None),
                       end_date: date | None = Form(None), calendar_from: int | None = Form(None),
                       copy_from: int | None = Form(None), token: str = Form(...),
                       db: Session = Depends(get_db), context: CommunityContext = Depends(require_community_admin)):
    validate_csrf(request, token)
    require_programs(context, [program_id])
    try:
        if calendar_from is not None:
            dates = db.execute(select(CPFiscalYear.start_date, CPFiscalYear.end_date).where(
                CPFiscalYear.fiscal_year_id == calendar_from)).one_or_none()
            if dates is None:
                raise ValueError("Seleccione un calendario existente.")
            if ((start_date is not None and start_date != dates.start_date) or
                    (end_date is not None and end_date != dates.end_date)):
                raise ValueError("Las fechas del calendario han cambiado. Actualice la página y vuelva a seleccionarlo.")
            start_date, end_date = dates
        if start_date is None or end_date is None:
            raise ValueError("Seleccione un calendario o indique las fechas de inicio y fin.")
        program = next(item for item in context.visible_programs if item.program_id == program_id)
        code = code.strip() or f"{program.code}-{start_date:%Y%m%d}-{end_date:%Y%m%d}"
        name = name.strip() or f"{program.code} · {community_date(start_date)} al {community_date(end_date)}"
        fiscal = create_fiscal_year(db, code, name, start_date, end_date, program_id=program_id)
        if copy_from is not None:
            copy_fiscal_configuration(db, copy_from, fiscal.fiscal_year_id)
        db.commit()
    except (ValueError, IntegrityError) as exc:
        db.rollback()
        return _redirect("/community/fiscal-years", error=str(exc) if isinstance(exc, ValueError)
                         else "Ya existe un período con ese código o calendario para el programa.")
    return _redirect("/community/fiscal-years", message="Período fiscal creado para el programa.")


@router.post("/fiscal-years")
def add_fiscal_year(request: Request, code: str = Form(...), name: str = Form(...),
                    start_date: date = Form(...), end_date: date = Form(...),
                    copy_from: str = Form(""),
                    program_id: int | None = Form(None),
                    token: str = Form(...), db: Session = Depends(get_db),
                    context: CommunityContext = Depends(require_community_admin)):
    # Compatibility with previously issued general-administration forms.
    validate_csrf(request, token)
    if program_id is not None:
        if copy_from and not copy_from.isdecimal():
            return _redirect("/community/fiscal-years", error="Seleccione un período de origen válido.")
        return add_program_period(request, program_id=program_id, code=code, name=name,
                                  start_date=start_date, end_date=end_date, calendar_from=None,
                                  copy_from=int(copy_from) if copy_from else None,
                                  token=token, db=db, context=context)
    if context.selected_program_id is not None:
        raise HTTPException(403, "Los períodos compartidos anteriores se administran desde Administración general.")
    try:
        if db.scalar(select(CPFiscalYear.fiscal_year_id).where(CPFiscalYear.program_id.is_not(None)).limit(1)) is not None:
            raise ValueError("Seleccione un programa en el formulario de períodos fiscales.")
        fiscal = create_fiscal_year(db, code, name, start_date, end_date)
        if copy_from:
            copy_fiscal_configuration(db, int(copy_from), fiscal.fiscal_year_id)
        db.commit()
    except ValueError as exc:
        db.rollback()
        return _redirect("/community/fiscal-years", error=str(exc))
    except IntegrityError:
        db.rollback()
        return _redirect("/community/fiscal-years", error="Ya existe un año fiscal con ese código.")
    return _redirect("/community/fiscal-years", message="Año fiscal creado para todos los programas de Comunidad.")


@router.get("/participants")
def participants(request: Request, db: Session = Depends(get_db),
                 context: CommunityContext = Depends(require_community_context)):
    return _participant_form_response(request, context, db, values={}, form_error=None)


@router.get("/participants/export.csv")
def export_participants(request: Request, db: Session = Depends(get_db),
                        context: CommunityContext = Depends(require_community_writer)):
    filters = roster_filters(request.query_params, context)
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(["Número de expediente", "Nombre", "Inicial", "Apellido paterno", "Apellido materno",
                     "Edad", "Género", "Estatus", "Jefe de familia", "Teléfono", "Email",
                     "Dirección física", "Pueblo", "Programas"])

    def safe_cell(value):
        text = str(value) if value is not None else ""
        # Preserve user text as text when CSV is opened in a spreadsheet.
        return "'" + text if text.lstrip().startswith(("=", "+", "-", "@")) or text.startswith(("\t", "\r", "\n")) else text

    records = db.scalars(filtered_query(context, filters).order_by(CPParticipant.participant_id.desc())).all()
    for offset in range(0, len(records), 500):
        batch = records[offset:offset + 500]
        links = program_links(db, context, [p.participant_id for p in batch])
        for p in batch:
            writer.writerow([safe_cell(value) for value in (
                p.expediente_num, p.nombre, p.inicial, p.apellido_paterno, p.apellido_materno, p.edad,
                p.genero, p.estatus, "Sí" if p.is_head_of_household else "No", p.telefono, p.email,
                p.direccion_fisica, p.pueblo, ", ".join(link["code"] for link in links[p.participant_id]))])
    return Response(content=output.getvalue().encode("utf-8-sig"), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="participantes_comunidad.csv"'})


@router.get("/participants/next-number")
def participant_number_preview(exp_year: int = Query(..., ge=1000, le=9999),
                               db: Session = Depends(get_db),
                               context: CommunityContext = Depends(require_community_writer)):
    return JSONResponse({"exp_year": exp_year, "expediente_num": next_participant_number(db, exp_year)},
                        headers={"Cache-Control": "no-store, max-age=0", "Pragma": "no-cache"})


@router.get("/participants/new")
def participant_form(request: Request, db: Session = Depends(get_db),
                     context: CommunityContext = Depends(require_community_context)):
    return _participant_form_response(request, context, db, values={}, form_error=None)


@router.post("/participants")
async def add_participant(request: Request, db: Session = Depends(get_db),
                          context: CommunityContext = Depends(require_community_writer)):
    form = await request.form()
    validate_csrf(request, str(form.get("token", "")))
    values = dict(form)
    values["program_ids"] = []
    try:
        program_ids = [int(value) for value in form.getlist("program_ids")]
        if not program_ids:
            return _participant_form_response(request, context, db, values=values,
                form_error="Seleccione al menos un programa para registrar al participante.")
        require_programs(context, program_ids)
        values["program_ids"] = program_ids
        exp_year = int(form.get("exp_year", ""))
    except (TypeError, ValueError):
        return _participant_form_response(request, context, db, values=values,
                       form_error="Revise el año de expediente y los programas seleccionados.")
    fields = {key: form.get(key) for key in PERSONAL_FIELDS}
    fields["is_head_of_household"] = form.get("is_head_of_household") == "on"
    if form.get("duplicate_action") == "review" or form.get("identity_action") == "edit":
        return _participant_form_response(request, context, db, values=values, form_error=None)
    try:
        validate_categories(db, fields)
        matches = duplicate_participants(db, fields)
        confirmation_context = {"user_id": context.user.user_id, "csrf": csrf_token(request)}
        if matches and not confirmed_duplicate(str(form.get("duplicate_confirmation", "")),
                                               fields, matches, **confirmation_context):
            return _participant_form_response(request, context, db, values=values, form_error=None,
                duplicate_matches=matches,
                duplicate_confirmation=duplicate_confirmation(fields, matches, **confirmation_context))
        identity_prompt, identity_decision = prepare_registration_identity(db, 'community', fields, form,
            actor_user_id=context.user.user_id, csrf=csrf_token(request))
        if identity_prompt:
            return _participant_form_response(request, context, db, values=values, form_error=None,
                                              identity_prompt=identity_prompt)
        participant = create_participant(db, actor_user_id=context.user.user_id,
                                         exp_year=exp_year, program_ids=program_ids, fields=fields)
        save_profile_values(db, participant.participant_id, form)
        save_registration_identity(db, 'community', participant.participant_id, identity_decision,
                                   actor_user_id=context.user.user_id)
        db.commit()
    except ValueError as exc:
        db.rollback()
        return _participant_form_response(request, context, db, values=values, form_error=str(exc))
    except IntegrityError:
        db.rollback()
        return _participant_form_response(request, context, db, values=values,
                       form_error="No se pudo guardar el expediente. Revise los datos e intente nuevamente.")
    message = 'Expediente creado correctamente.'
    if pending_identity_review(db, "community", participant.participant_id):
        message += ' Hay coincidencias con Faro para revisar desde el expediente.'
    return _redirect(f"/community/participants/{participant.participant_id}", message=message)


@router.get("/participants/lookup")
def participant_lookup(request: Request, q: str = "", db: Session = Depends(get_db),
                       context: CommunityContext = Depends(require_community_context)):
    rows = []
    term = q.strip()[:150]
    if len(term) >= 3:
        # Explicitly return only identity fields, never contact data or other programs.
        rows = db.execute(select(CPParticipant.participant_id, CPParticipant.expediente_num,
                                 CPParticipant.nombre, CPParticipant.inicial, CPParticipant.apellido_paterno,
                                 CPParticipant.apellido_materno, CPParticipant.fecha_nacimiento)
                          .where(participant_search(term))
                          .order_by(CPParticipant.apellido_paterno, CPParticipant.nombre).limit(50)).all()
    return _render(request, "participant_lookup", context, matches=rows, q=term)


@router.get("/participants/{participant_id}/edit")
def edit_participant_form(request: Request, participant_id: int, db: Session = Depends(get_db),
                          context: CommunityContext = Depends(require_community_context)):
    if context.role == "user":
        raise HTTPException(403, "Los datos personales comunes requieren Supervisor o Administrador de Comunidad.")
    participant = db.scalar(_participant_query(context).where(CPParticipant.participant_id == participant_id))
    if participant is None:
        raise HTTPException(404, "Expediente no disponible.")
    values = {key: getattr(participant, key) for key in PERSONAL_FIELDS}
    values.update(exp_year=participant.exp_year, is_head_of_household="on" if participant.is_head_of_household else "")
    return _participant_form_response(request, context, db, participant=participant, values=values, form_error=None)


@router.post("/participants/{participant_id}/edit")
async def edit_participant(request: Request, participant_id: int, db: Session = Depends(get_db),
                           context: CommunityContext = Depends(require_community_supervisor)):
    form = await request.form()
    validate_csrf(request, str(form.get("token", "")))
    participant = db.scalar(_participant_query(context).where(CPParticipant.participant_id == participant_id))
    if participant is None:
        raise HTTPException(404, "Expediente no disponible.")
    fields = {key: form.get(key) for key in PERSONAL_FIELDS if key not in INTAKE_FIELDS or key in form}
    fields["is_head_of_household"] = form.get("is_head_of_household") == "on"
    try:
        validate_categories(db, fields, participant)
        update_participant(db, participant_id=participant_id, fields=fields)
        save_profile_values(db, participant_id, form)
        db.commit()
    except ValueError as exc:
        db.rollback()
        return _participant_form_response(request, context, db, participant=participant,
                       values={**dict(form), "exp_year": participant.exp_year}, form_error=str(exc))
    return _redirect(f"/community/participants/{participant_id}", message="Datos personales actualizados.")


@router.post("/participants/{participant_id}/delete")
def remove_participant(request: Request, participant_id: int, token: str = Form(...),
                       db: Session = Depends(get_db), context: CommunityContext = Depends(require_community_supervisor)):
    validate_csrf(request, token)
    participant = db.scalar(_participant_query(context).where(CPParticipant.participant_id == participant_id))
    if participant is None:
        raise HTTPException(404, "Expediente no disponible.")
    try:
        number = delete_participant(db, participant_id=participant_id, allowed_program_ids=context.visible_program_ids)
        db.commit()
    except ValueError as exc:
        db.rollback()
        return _redirect("/community/participants", error=str(exc))
    except IntegrityError:
        db.rollback()
        return _redirect("/community/participants", error="El expediente conserva datos relacionados y no pudo eliminarse.")
    return _redirect("/community/participants", message=f"Expediente {number} eliminado correctamente.")


@router.post("/participants/{participant_id}/programs")
def associate_programs(request: Request, participant_id: int, token: str = Form(...),
                       program_ids: list[int] = Form(default=[]), db: Session = Depends(get_db),
                       context: CommunityContext = Depends(require_community_writer)):
    validate_csrf(request, token)
    require_programs(context, program_ids)
    try:
        associate_participant_programs(db, participant_id=participant_id,
                                      actor_user_id=context.user.user_id, program_ids=program_ids)
        db.commit()
    except ValueError as exc:
        db.rollback()
        return _redirect("/community/participants/lookup", error=str(exc))
    except IntegrityError:
        db.rollback()
        return _redirect("/community/participants/lookup", error="No se pudo guardar la asociación. Vuelva a consultar el expediente.")
    return _redirect(f"/community/participants/{participant_id}", message="Programas asociados al expediente existente.")


@router.get("/participants/{participant_id}")
def participant_detail(request: Request, participant_id: int, db: Session = Depends(get_db),
                       context: CommunityContext = Depends(require_community_context)):
    participant = db.scalar(_participant_query(context).where(CPParticipant.participant_id == participant_id))
    if participant is None:
        raise HTTPException(404, "Expediente no disponible.")
    associations = db.execute(select(CPParticipantProgram, CPProgram).join(
        CPProgram, CPProgram.program_id == CPParticipantProgram.program_id
    ).where(CPParticipantProgram.participant_id == participant_id,
            CPParticipantProgram.program_id.in_(context.visible_program_ids)).order_by(CPProgram.code)).all()
    profile = db.execute(select(CPProfileField.label, CPProfileValue.value).join(
        CPProfileValue, CPProfileValue.field_id == CPProfileField.field_id
    ).where(CPProfileValue.participant_id == participant_id).order_by(CPProfileField.sort_order)).all()
    return _render(request, "participant_detail", context, participant=participant,
                   associations=associations, profile=profile,
                   sync_notice=participant_sync_notices(db, context, [participant_id]).get(participant_id),
                   available_programs=[p for p in context.visible_programs if p.program_id not in
                                       {association.program_id for association, _ in associations}],
                   record=participant_record(db, context, participant_id, request.query_params),
                   identity_linked=linked_identity(db, "community", participant_id),
                   identity_reviewed=has_identity_review(db, 'community', participant_id),
                   identity_pending=pending_identity_review(db, "community", participant_id))
