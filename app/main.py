from __future__ import annotations

from fastapi import Depends, FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from app.api.routes.auth import router as auth_router
from app.core.access_log import install_access_log_filter
from app.core.data_privacy import unexpected_error, validation_error
from app.core.rate_limits import enforce_user_rate_limit
from app.core.web_security import add_web_protection
from app.core.config import require_session_secret, settings
from app.core.session_security import SessionCacheControl, enforce_browser_session
from app.api.routes.institutional_reports import router as institutional_reports_router
from app.api.routes.faro_satisfaction import router as faro_satisfaction_router
from app.api.routes.portal import router as portal_router
from app.api.routes.platform_settings import router as platform_settings_router
from app.api.routes.residential_context import router as residential_context_router
from app.api.routes.community import router as community_router
from app.api.routes.community_settings import router as community_settings_router
from app.api.routes.community_catalogs import router as community_catalogs_router
from app.api.routes.community_activities import router as community_activities_router
from app.api.routes.community_fiscal import router as community_fiscal_router
from app.api.routes.community_operations import router as community_operations_router
from app.api.routes.community_reports import router as community_reports_router
from app.api.routes.community_identity import router as community_identity_router
from app.api.routes.community_alerts import router as community_alerts_router
from app.api.routes.ui import router as ui_router
from app.api.routes.admin import router as admin_router
from app.api.routes.catalogs import router as catalogs_router
from app.api.routes.consolidado_mensual_global import router as consolidado_mensual_global_router
from app.api.routes.plantilla_duplicado import router as plantilla_duplicado_router
from app.api.routes.hoja_cotejo_admin import router as hoja_cotejo_admin_router
from app.api.routes.school_grades import router as school_grades_router
from app.api.routes.student_progress import router as student_progress_router
from app.api.routes.school_dropout import router as school_dropout_router
from app.api.routes.pregnancy import router as pregnancy_router
from app.api.routes.reports import router as reports_router
from app.api.routes.certification import router as certification_router
from app.api.routes.full_monthly_report import router as full_monthly_report_router
from app.api.routes.consolidated_report import router as consolidated_report_router
from app.api.routes.participant_courses import router as participant_courses_router
from app.api.routes.participant_transfers import router as participant_transfers_router
from app.api.routes.notifications import router as notifications_router
from app.api.routes.work_plan import router as work_plan_router
from app.api.routes.monthly_attendance import router as monthly_attendance_router
from app.api.routes.data_validation import router as data_validation_router
from app.api.routes.farogpt import router as farogpt_router
from app.api.routes.automation_reports import router as automation_reports_router

# ✅ API routers (no rompen FASE 1 porque van bajo /api)
from app.api.routes.sessions import router as sessions_router
from app.api.routes.participants import router as participants_router
from app.api.routes.attendance import router as attendance_router
from app.api.routes.employees import router as employees_router
from app.api.routes.activity_codes import router as activity_codes_router
from app.db.schema import ensure_schema_updates
from app.db.session import SessionLocal
from app.services.platform_security_log import install_security_log
from app.core.platform_permissions import (
    ACCESS_INSTITUTIONAL_REPORTS,
    require_platform_permission,
)
from app.core.residential_scope import require_faro_access

# Importa modelos nuevos para registrar mappers/relationships
import app.models.residential  # noqa: F401
import app.models.vca_column  # noqa: F401
import app.models.vca_column_activity_code  # noqa: F401
import app.models.proposal_report_program_population  # noqa: F401
import app.models.proposal_report_program_population_activity_code  # noqa: F401
import app.models.person  # noqa: F401
import app.models.proposal_participant  # noqa: F401
import app.models.proposal_activity_code  # noqa: F401
import app.models.activity_productivity_goal  # noqa: F401
import app.models.report_template  # noqa: F401
import app.models.participant_profile_field  # noqa: F401
import app.models.participant_profile_field_value  # noqa: F401
import app.models.platform_permission  # noqa: F401
import app.models.platform_user_audit  # noqa: F401
import app.models.user_platform_permission  # noqa: F401
import app.models.user_residential  # noqa: F401

install_access_log_filter()
app = FastAPI(
    title="Intranet App",
    openapi_url=None if settings.REQUIRE_HTTPS else "/openapi.json",
    dependencies=[Depends(enforce_browser_session), Depends(enforce_user_rate_limit)],
)
app.add_exception_handler(RequestValidationError, validation_error)
app.add_exception_handler(Exception, unexpected_error)
app.mount("/static", StaticFiles(directory="app/static"), name="static")

# Session middleware (LOGIN)
app.add_middleware(SessionCacheControl)
app.add_middleware(
    SessionMiddleware,
    secret_key=require_session_secret(),
    max_age=settings.SESSION_MAX_HOURS * 3600,
    same_site="lax",
    https_only=True,
)
add_web_protection(app, settings)

# Routers
faro_dependencies = [Depends(require_faro_access)]
institutional_report_dependencies = [
    Depends(require_platform_permission(ACCESS_INSTITUTIONAL_REPORTS))
]

app.include_router(portal_router)             # /home
app.include_router(platform_settings_router)  # /platform/settings
app.include_router(community_settings_router)
app.include_router(community_router)
app.include_router(community_catalogs_router)
app.include_router(community_activities_router)
app.include_router(community_fiscal_router)
app.include_router(community_operations_router)
app.include_router(community_reports_router)
app.include_router(community_identity_router)
app.include_router(community_alerts_router)
app.include_router(
    institutional_reports_router,
    dependencies=institutional_report_dependencies,
)  # /reporteinstitucionales/...
app.include_router(faro_satisfaction_router, dependencies=institutional_report_dependencies)
app.include_router(auth_router)               # /login, /logout
app.include_router(residential_context_router)  # /ui/context/residential
app.include_router(ui_router, prefix="/ui", dependencies=faro_dependencies)   # /ui/...
app.include_router(admin_router, prefix="/ui/admin", dependencies=faro_dependencies)  # /ui/admin/...
app.include_router(catalogs_router, prefix="/ui/admin/catalogs", dependencies=faro_dependencies)  # /ui/admin/catalogs/...
app.include_router(consolidado_mensual_global_router, prefix="/ui/admin", dependencies=faro_dependencies)  # /ui/admin/consolidado-mensual-global/...
app.include_router(plantilla_duplicado_router, prefix="/ui/admin", dependencies=faro_dependencies)  # /ui/admin/plantilla-duplicado/...
app.include_router(hoja_cotejo_admin_router, prefix="/ui/admin", dependencies=faro_dependencies)  # /ui/admin/hoja-cotejo/...
app.include_router(school_grades_router, prefix="/ui/school-grades", dependencies=faro_dependencies)
app.include_router(school_dropout_router, prefix="/ui/school-dropout", dependencies=faro_dependencies)
app.include_router(pregnancy_router, prefix="/ui/pregnancy", dependencies=faro_dependencies)
app.include_router(reports_router, prefix="/ui/reports", dependencies=faro_dependencies)
app.include_router(student_progress_router, prefix="/ui/reports", dependencies=faro_dependencies)
app.include_router(certification_router, prefix="/ui/reports", dependencies=faro_dependencies)
app.include_router(full_monthly_report_router, prefix="/ui/reports", dependencies=faro_dependencies)
app.include_router(consolidated_report_router, prefix="/ui/reports", dependencies=faro_dependencies)
app.include_router(participant_courses_router, prefix="/ui/reports", dependencies=faro_dependencies)
app.include_router(participant_transfers_router, dependencies=faro_dependencies)
app.include_router(notifications_router)
app.include_router(work_plan_router)
app.include_router(monthly_attendance_router)
app.include_router(data_validation_router)
app.include_router(farogpt_router)
app.include_router(automation_reports_router, prefix="/api/automation", tags=["automation"])

# ✅ API (para Postman / integraciones)
app.include_router(sessions_router, prefix="/api/sessions", tags=["sessions"], dependencies=faro_dependencies)
app.include_router(participants_router, prefix="/api/participants", tags=["participants"], dependencies=faro_dependencies)
app.include_router(attendance_router, prefix="/api/attendance", tags=["attendance"], dependencies=faro_dependencies)
app.include_router(employees_router, prefix="/api/employees", tags=["employees"], dependencies=faro_dependencies)
app.include_router(activity_codes_router, prefix="/api/activity-codes", tags=["activity-codes"], dependencies=faro_dependencies)


@app.on_event("startup")
def startup_schema_updates():
    ensure_schema_updates()


# Audit the outermost HTTP decision and start the writer after schema updates.
install_security_log(app, SessionLocal)


@app.get("/")
def root():
    return RedirectResponse(url="/home")
