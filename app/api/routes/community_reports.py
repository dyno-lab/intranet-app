from calendar import monthrange
from datetime import date
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session
from app.api.deps import get_db
from app.core.community_access import CommunityContext, require_community_context, require_programs, csrf_token
from app.services.community_period_scope import visible_fiscal_years
from app.services.community_reports import REPORT_TYPES, build_report, excel_bytes, pdf_bytes

router = APIRouter(prefix="/community/reports", tags=["community-reports"])
templates = Jinja2Templates(directory="app/templates")


@router.get("")
def reports(request: Request, fiscal_year_id: int | None = None, program_ids: list[int] = Query(default=[]),
            report_type: str = "no-duplicados", output: str = "screen", period_type: str = "fiscal",
            month: int | None = None, year: int | None = None,
            start_date: date | None = None, end_date: date | None = None,
            db: Session = Depends(get_db), context: CommunityContext = Depends(require_community_context)):
    result = None
    error = None
    if context.role == "viewer" and (fiscal_year_id is not None or output != "screen"):
        raise HTTPException(403, "El rol Viewer puede revisar las opciones, pero no generar ni descargar reportes.")
    if output not in {"screen", "excel", "pdf"}:
        raise HTTPException(422, "Formato inválido.")
    years = visible_fiscal_years(db, context.visible_program_ids)
    if fiscal_year_id is not None:
        require_programs(context, program_ids)
        # Zero is the form's explicit cross-period option. No selection is just the landing page.
        fiscal = next((year for year in years if year.fiscal_year_id == fiscal_year_id), None)
        if fiscal_year_id != 0 and fiscal is None:
            raise HTTPException(404, "Período fiscal no disponible.")
        try:
            if period_type == "fiscal":
                if fiscal is None:
                    raise ValueError("Seleccione un mes o un rango de fechas para el consolidado.")
                start_date, end_date = fiscal.start_date, fiscal.end_date
            elif period_type == "monthly":
                if not month or not year:
                    raise ValueError("Seleccione mes y año calendario.")
                start_date, end_date = date(year, month, 1), date(year, month, monthrange(year, month)[1])
                if fiscal:
                    start_date, end_date = max(fiscal.start_date, start_date), min(fiscal.end_date, end_date)
            elif period_type != "custom" or start_date is None or end_date is None:
                raise ValueError("Seleccione un período válido.")
            result = build_report(db, report_type=report_type, fiscal_year_id=fiscal.fiscal_year_id if fiscal else None,
                                  program_ids=set(program_ids), start_date=start_date, end_date=end_date)
        except ValueError as exc:
            if output != "screen":
                raise HTTPException(422, str(exc))
            error = str(exc)
        if result and output != "screen":
            payload = excel_bytes(result) if output == "excel" else pdf_bytes(result)
            extension, media = ("xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet") if output == "excel" else ("pdf", "application/pdf")
            suffix = fiscal_year_id or f'consolidado-{start_date}-{end_date}'
            return Response(payload, media_type=media, headers={"Content-Disposition": f'attachment; filename="comunidad-{report_type}-{suffix}.{extension}"'})
    elif output != "screen":
        raise HTTPException(422, "Seleccione un año fiscal y programas antes de descargar.")
    return templates.TemplateResponse(request=request, name="community/reports.html", context={
        "request": request, "cp": context, "current_user": context.user, "csrf_token": csrf_token(request),
        "error": error, "result": result, "types": REPORT_TYPES,
        "years": years, "program_codes": {p.program_id: p.code for p in context.visible_programs},
        "selected_fiscal": fiscal_year_id, "selected_programs": program_ids, "report_type": report_type,
        "period_type": period_type, "month": month, "year": year or date.today().year,
        "start_date": start_date, "end_date": end_date,
    })
