"""Independent global service report for authorized Faro supervisors and administrators."""
from __future__ import annotations

import hmac
import logging
import secrets
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile

from app.api.deps import get_db
from app.api.routes.full_monthly_report import (
    MAX_FILE_BYTES, MAX_TOTAL_BYTES, PDF_FIELDS, SIGNED_BONAFIDE_PREFIX, _BoundedReportRoute, templates,
)
from app.core.auth import require_admin_or_supervisor
from app.core.roles import report_authorized_name
from app.models.user import User
from app.services.consolidated_audit import build_audit
from app.services.consolidated_report import build_details, build_summary, catalogue, select_period

router = APIRouter(route_class=_BoundedReportRoute)
logger = logging.getLogger(__name__)
TOKEN_KEY = "consolidated_report_token"
HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}


@router.get("/consolidado", response_class=HTMLResponse)
def prepare(request: Request, db: Session = Depends(get_db),
            current_user: User = Depends(require_admin_or_supervisor)):
    from app.api.routes.reports import _latest_report_proposal_id
    from app.services.consolidated_charts import chart_data
    from app.services.full_monthly_report_data import _GlobalReportUser

    options = catalogue(db)
    proposals, groups = options
    params = request.query_params
    today = date.today()
    submitted_filters = any(key in params for key in ("proposal_id", "start", "end"))
    default_month = "" if submitted_filters else today.strftime("%Y-%m")
    start = params.get("start", default_month)
    end = params.get("end", default_month)
    selected = [_latest_report_proposal_id(proposals)]
    report, audit, error = None, None, None
    if submitted_filters:
        submitted = params.getlist("proposal_id")
        selected = [p.proposal_id for p in proposals if str(p.proposal_id) in submitted]
        try:
            selection = select_period(db, submitted, start, end, options=options, values=params)
            selected = selection["selected_proposal_ids"]
            report = build_summary(db, current_user, selection)
            report["charts"] = chart_data(db, _GlobalReportUser(current_user), selection, report["goals"])
            if params.get("audit") == "1":
                audit = build_audit(db, current_user, report)
        except HTTPException as exc:
            if exc.status_code != 422:
                raise
            error = exc.detail
    return templates.TemplateResponse(
        request=request, name="ui/reports/consolidated.html", headers=HEADERS,
        context={"request": request, "current_user": current_user, "proposals": proposals,
                 "groups": groups, "selected_proposal_ids": selected, "start": start, "end": end,
                 "error": error, "report": report, "audit": audit, "today": today.isoformat(),
                 "token": request.session.setdefault(TOKEN_KEY, secrets.token_urlsafe(32))},
        status_code=422 if error else 200,
    )


def _supplements(form, selection, user):
    values = {"files": {}, "photos": [], "signed_bonafides": {}, "targets": dict(selection["fixed_targets"])}
    for key, maximum in (("authorized_name", 200), ("letter_date", 10), ("letter_signer_name", 200),
                         ("letter_signer_title", 200), ("letter_copy", 500), ("narrative", 20000),
                         ("centers_notes", 10000)):
        value = form.get(key, "")
        if not isinstance(value, str) or len(value) > maximum:
            raise HTTPException(400, "Revisa los datos de la carta y su extensión.")
        values[key] = value.strip()
    if values["letter_date"]:
        try:
            date.fromisoformat(values["letter_date"])
        except ValueError as exc:
            raise HTTPException(400, "La fecha de la carta no es válida.") from exc
    values["authorized_name"] = report_authorized_name(user, values["authorized_name"])
    targets = {f"target_{r.residential_id}": r.residential_id for r in selection["sites"]}
    for key, value in form.multi_items():
        if key.startswith("target_") and value:
            site = targets.get(key)
            if not site or not isinstance(value, str) or not value.isascii() or not value.isdecimal() or len(value) > 7:
                raise HTTPException(400, "Revisa la meta de participantes y el residencial.")
            target = int(value)
            if target > 1000000 or values["targets"].get(site, target) != target:
                raise HTTPException(400, "La meta excede el límite o difiere del plan aprobado.")
            values["targets"][site] = target
    return values


async def _attachments(form, selection, supplements):
    from app.services.full_monthly_report_pdf import validate_supplement_file

    signed = {f"{SIGNED_BONAFIDE_PREFIX}{site.residential_id}": site.residential_id for site in selection["sites"]}
    size = 0
    for field, upload in form.multi_items():
        if not isinstance(upload, UploadFile) or not upload.filename:
            continue
        if field == "photos":
            valid = len(supplements["photos"]) < 20
        elif field in signed:
            valid = signed[field] not in supplements["signed_bonafides"]
        else:
            valid = field in PDF_FIELDS and field not in supplements["files"]
        if not valid:
            raise HTTPException(400, "Verifica la cantidad y el destino de los anexos del período.")
        content = await upload.read(MAX_FILE_BYTES + 1)
        size += len(content)
        if len(content) > MAX_FILE_BYTES or size > MAX_TOTAL_BYTES:
            raise HTTPException(413, "Máximo 15 MB por archivo y 60 MB en total.")
        try:
            item = await run_in_threadpool(validate_supplement_file, content, field == "photos")
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if field == "photos":
            supplements["photos"].append(item)
        elif field in signed:
            supplements["signed_bonafides"][signed[field]] = item
        else:
            supplements["files"][field] = item


def _generate(db, user, selection, supplements):
    from app.services.consolidated_pdf import render_pdf

    data = build_summary(db, user, selection, supplements["authorized_name"])
    build_details(db, user, data, supplements["authorized_name"])
    return render_pdf(data, supplements)


@router.post("/consolidado/pdf")
async def pdf(request: Request, db: Session = Depends(get_db),
              current_user: User = Depends(require_admin_or_supervisor)):
    from app.services.report_pdf import PDFBackendUnavailableError, PDFRenderError

    async with request.form(max_fields=250, max_files=200, max_part_size=256 * 1024) as form:
        expected = request.session.get(TOKEN_KEY, "")
        token = form.get("token", "")
        if not expected or not isinstance(token, str) or not hmac.compare_digest(expected.encode(), token.encode()):
            raise HTTPException(403, "Vuelve a abrir el Informe Consolidado de Servicios.")
        disposition = form.get("disposition", "inline")
        if disposition not in ("inline", "attachment"):
            raise HTTPException(400, "Formato de salida inválido.")
        selection = await run_in_threadpool(select_period, db, form.getlist("proposal_id"),
                                            form.get("start"), form.get("end"), values=form)
        supplements = _supplements(form, selection, current_user)
        try:
            await _attachments(form, selection, supplements)
            content = await run_in_threadpool(_generate, db, current_user, selection, supplements)
        except (ImportError, PDFBackendUnavailableError) as exc:
            raise HTTPException(503, "El generador de PDF del informe consolidado no está disponible.") from exc
        except PDFRenderError as exc:
            logger.error("No se pudo generar una sección del informe consolidado.")
            raise HTTPException(500, "No se pudo generar el informe consolidado.") from exc
    filename = f"servicios_{selection['start']:%Y_%m}_a_{selection['end']:%Y_%m}.pdf"
    return Response(content, media_type="application/pdf", headers={
        **HEADERS, "Content-Disposition": f'{disposition}; filename="{filename}"',
    })
