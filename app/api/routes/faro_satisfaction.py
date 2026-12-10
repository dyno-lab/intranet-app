import logging
import secrets
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from app.api.deps import get_db
from app.core.auth import get_current_user, is_admin, require_admin
from app.core.platform_permissions import ACCESS_FARO, user_has_platform_permission
from app.models.user import User
from app.services import faro_satisfaction_store as store
from app.services.faro_satisfaction_excel import SatisfactionImportError, build_snapshot


REPORT_PATH = "/reporteinstitucionales/faro/satisfaccion"
router = APIRouter(prefix=REPORT_PATH, tags=["faro-satisfaccion"])
templates = Jinja2Templates(directory="app/templates")
logger = logging.getLogger(__name__)
CSRF_KEY = "faro_satisfaction_import_token"
SUCCESS_KEY = "faro_satisfaction_imported"
MAX_FILE_BYTES = 24 * 1024 * 1024
HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}


def _report(request: Request, *, can_import: bool, error: str | None = None, status_code: int = 200):
    try:
        snapshot = store.load_snapshot()
    except (OSError, ValueError) as exc:
        logger.exception("Could not load the Faro satisfaction snapshot")
        raise HTTPException(503, "El reporte de satisfacción no está disponible.", headers=HEADERS) from exc
    token = request.session.get(CSRF_KEY)
    if can_import and not token:
        token = secrets.token_urlsafe(32)
        request.session[CSRF_KEY] = token
    return templates.TemplateResponse(
        request=request, name="institutional_reports/faro_satisfaction.html",
        context={
            "snapshot": snapshot,
            "can_import": can_import,
            "csrf_token": token if can_import else None,
            "import_error": error,
            "import_success": request.session.pop(SUCCESS_KEY, False),
        },
        status_code=status_code, headers=HEADERS,
    )


@router.get("", response_class=HTMLResponse)
def satisfaction_report(request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return _report(request, can_import=is_admin(user) and user_has_platform_permission(db, user, ACCESS_FARO))


@router.post("/importar", response_class=HTMLResponse)
def import_satisfaction_excel(
    request: Request,
    user: User = Depends(require_admin),
    db: Session = Depends(get_db),
    csrf_token: str = Form(""),
    file: UploadFile = File(...),
):
    if not user_has_platform_permission(db, user, ACCESS_FARO):
        raise HTTPException(403, "Se requiere acceso administrativo a Faro.", headers=HEADERS)
    expected = request.session.get(CSRF_KEY)
    if (
        not isinstance(expected, str) or not expected
        or not secrets.compare_digest(expected.encode(), csrf_token.encode())
    ):
        raise HTTPException(403, "Recarga el reporte antes de actualizar los datos.", headers=HEADERS)
    if Path(file.filename or "").suffix.casefold() != ".xlsx":
        return _report(request, can_import=True, error="Selecciona el archivo Excel (.xlsx) de respuestas.", status_code=422)
    if file.size is not None and file.size > MAX_FILE_BYTES:
        return _report(request, can_import=True, error="El archivo supera el límite de 24 MB.", status_code=413)
    try:
        snapshot = build_snapshot(file.file)
    except SatisfactionImportError as exc:
        return _report(request, can_import=True, error=str(exc), status_code=422)
    try:
        store.replace_snapshot(snapshot)
    except OSError:
        logger.exception("Could not replace the Faro satisfaction snapshot")
        return _report(request, can_import=True, error="No se pudo guardar la carga. Se conserva la versión anterior.", status_code=503)
    request.session[SUCCESS_KEY] = True
    return RedirectResponse(REPORT_PATH, status_code=303, headers=HEADERS)
