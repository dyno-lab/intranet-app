"""Create the first settings administrator explicitly, after schema initialization."""
from getpass import getpass
import sys

from sqlalchemy import select

from app.core.config import settings
from app.core.platform_permissions import MANAGE_PLATFORM_SETTINGS, bootstrap_platform_settings_user
from app.db.session import SessionLocal
from app.models.platform_permission import PlatformPermission
from app.models.residential import Residential  # noqa: F401  Register User.residential.
from app.models.user_platform_permission import UserPlatformPermission


def main() -> int:
    email = (settings.PLATFORM_SETTINGS_BOOTSTRAP_EMAIL or "").strip().lower()
    local, _, domain = email.partition("@")
    if (not local or not domain or domain != settings.GOOGLE_ALLOWED_DOMAIN.strip().lower()
            or len(email) > 100 or any(c.isspace() for c in email)):
        raise SystemExit("Configure PLATFORM_SETTINGS_BOOTSTRAP_EMAIL con un correo institucional válido.")

    configured = settings.PLATFORM_SETTINGS_BOOTSTRAP_PASSWORD
    if configured:
        password = configured.get_secret_value()
    elif sys.stdin.isatty():
        password = getpass("Contraseña inicial (solo para una cuenta nueva): ")
    else:
        raise SystemExit("Falta la contraseña inicial.")
    if len(password.strip()) < 12 or len(password.encode("utf-8")) > 72:
        raise SystemExit("La contraseña debe tener al menos 12 caracteres y como máximo 72 bytes.")

    with SessionLocal.begin() as db:
        permission_id = db.scalar(
            select(PlatformPermission.permission_id)
            .where(PlatformPermission.key == MANAGE_PLATFORM_SETTINGS, PlatformPermission.is_active)
            .with_hint(PlatformPermission, "WITH (UPDLOCK, HOLDLOCK)", dialect_name="mssql")
        )
        if permission_id is None:
            raise SystemExit("Primero inicialice el catálogo de permisos de la plataforma.")
        if db.scalar(select(UserPlatformPermission.user_id).where(
            UserPlatformPermission.permission_id == permission_id
        )) is not None:
            raise SystemExit("Ya existe una asignación. Use Configuración de plataforma.")
        if bootstrap_platform_settings_user(db, email=email, password=password) is None:
            raise SystemExit("La cuenta existente debe ser administradora, estar activa y tener ese correo.")

    print("Permiso inicial de configuración asignado. Retire las variables temporales.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
