from sqlalchemy import URL, create_engine, event
from sqlalchemy.orm import sessionmaker

from app.core.config import settings


def build_connection_url() -> URL:
    # The pyodbc dialect quotes ODBC values and SQLAlchemy masks URL.password.
    return URL.create(
        "mssql+pyodbc",
        username=settings.DB_USER,
        password=settings.DB_PASSWORD.get_secret_value(),
        host=settings.DB_SERVER,
        database=settings.DB_NAME,
        query={
            "driver": settings.DB_DRIVER,
            "Encrypt": settings.DB_ENCRYPT,
            "TrustServerCertificate": settings.DB_TRUST_CERT,
        },
    )


engine = create_engine(build_connection_url(), pool_pre_ping=True, echo=False, hide_parameters=True)


@event.listens_for(engine, "do_connect")
def _connect(dialect, _record, args, kwargs):
    try:
        return dialect.connect(*args, **kwargs)
    except dialect.loaded_dbapi.Error as error:
        # Redact driver diagnostics before the connection pool can log them.
        password = engine.url.password
        if password:
            escaped = password.replace("}", "}}")
            error.args = tuple(
                arg.replace(escaped, "***").replace(password, "***") if isinstance(arg, str) else arg
                for arg in error.args
            )
        raise


SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
