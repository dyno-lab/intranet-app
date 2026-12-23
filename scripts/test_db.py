"""Read-only connection check. Run from the project root with python -m scripts.test_db."""
from pathlib import Path
import sys

from sqlalchemy.exc import SQLAlchemyError


def main() -> int:
    from app.db.session import engine

    try:
        with engine.connect() as connection:
            if connection.exec_driver_sql("SELECT 1").scalar_one() != 1:
                return 1
    except SQLAlchemyError:
        print("No se pudo conectar. Verifique el servidor, el certificado y las credenciales.", file=sys.stderr)
        return 1
    print("Conexión a SQL Server verificada.")
    return 0


if __name__ == "__main__":
    if not __package__:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    sys.exit(main())
