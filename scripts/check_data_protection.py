"""Read-only local diagnostics. No participant, account, server or file names are printed."""
import sys

from sqlalchemy.exc import SQLAlchemyError

from app.core.config import settings
from app.db.data_protection import encryption_status
from app.db.session import engine


def main() -> int:
    try:
        with engine.connect() as connection:
            status = encryption_status(connection)
    except SQLAlchemyError:
        print("No se pudo consultar SQL Server. Verifique la conexión y el certificado.", file=sys.stderr)
        return 1

    labels = {True: "confirmado", False: "no activo o incompleto", None: "sin confirmar"}
    print("Cifrado de esta conexión SQL —", labels[status["connection"]])
    required = settings.DB_ENCRYPT in {"yes", "mandatory", "strict"}
    print("Cifrado SQL en la configuración —", "exigido" if required else "no exigido")
    cert = (required and settings.DB_TRUST_CERT == "no") or settings.DB_ENCRYPT == "strict"
    print("Verificación del certificado configurada —", "sí" if cert else "no")
    print("Cifrado de base de datos con TDE —", labels[status["database"]])
    print("Cifrado del último respaldo completo registrado en msdb —", labels[status["backup"]])
    print("HTTPS exigido por la aplicación —", "sí" if settings.REQUIRE_HTTPS else "no")
    print("Estos indicadores no comprueban el cifrado del disco ni de copias externas.")
    if status["connection"] is False:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
