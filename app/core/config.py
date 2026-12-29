import os
from pathlib import Path
from typing import Annotated

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


# Keep credentials out of repr, dumps and tracebacks. Reveal them only at use sites.
OptionalSecret = Annotated[SecretStr | None, Field(repr=False, exclude=True)]
PROJECT_ENV = Path(__file__).resolve().parents[2] / ".env"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file_encoding="utf-8-sig",
        hide_input_in_errors=True,
        validate_assignment=True,
    )

    APP_NAME: str = "IntranetApp"
    ENV: str = "dev"
    # Legacy fields remain accepted in .env. Neither grants access or signs sessions.
    SECRET_KEY: OptionalSecret = None
    FARO_INSTITUTIONAL_REPORT_PIN: OptionalSecret = None

    SESSION_SECRET: OptionalSecret = None
    SESSION_IDLE_MINUTES: int = Field(default=60, ge=1, le=1440)
    SESSION_MAX_HOURS: int = Field(default=12, ge=1, le=168)
    LOCAL_LOGIN_MAX_FAILURES: int = Field(default=5, ge=1, le=100)
    LOCAL_LOGIN_WINDOW_SECONDS: int = Field(default=900, ge=1, le=86400)

    # Only the explicit administrative command consumes these settings.
    PLATFORM_SETTINGS_BOOTSTRAP_EMAIL: str | None = Field(default=None, repr=False, exclude=True)
    PLATFORM_SETTINGS_BOOTSTRAP_PASSWORD: OptionalSecret = None

    GOOGLE_OAUTH_ENABLED: bool = False
    GOOGLE_CLIENT_ID: str | None = None
    GOOGLE_CLIENT_SECRET: OptionalSecret = None
    GOOGLE_ALLOWED_DOMAIN: str = "csifpr.org"
    GOOGLE_REDIRECT_URI: str = "https://servicios.csifpr.org/auth/google/callback"

    PHASE2_EXPEDIENTE_ENABLED: bool = True
    FARO_CHRISTMAS_POSTCARD_ENABLED: bool = True
    # Kept for old .env files. Faro validates the residential context unconditionally.
    RESIDENTIAL_SCOPE_ENFORCEMENT_ENABLED: bool = False
    COMMUNITY_ENABLED: bool = False

    DB_SERVER: str
    DB_NAME: str
    DB_USER: str = Field(repr=False, exclude=True)
    DB_PASSWORD: SecretStr = Field(repr=False, exclude=True)
    DB_DRIVER: str = "ODBC Driver 18 for SQL Server"
    DB_ENCRYPT: str = "yes"
    DB_TRUST_CERT: str = "no"
    REQUIRE_HTTPS: bool = False
    HSTS_MAX_AGE_SECONDS: int = Field(default=0, ge=0, le=31536000)
    LOGIN_REQUESTS_PER_MINUTE: int = Field(default=60, ge=1, le=600)
    GOOGLE_REQUESTS_PER_MINUTE: int = Field(default=120, ge=1, le=600)
    FAROGPT_REQUESTS_PER_MINUTE: int = Field(default=30, ge=1, le=600)
    INSTITUTIONAL_REQUESTS_PER_MINUTE: int = Field(default=60, ge=1, le=600)
    MONTHLY_PDF_REQUESTS_PER_MINUTE: int = Field(default=10, ge=1, le=600)

    WKHTMLTOPDF_PATH: str | None = None
    AUTOMATION_API_KEY: OptionalSecret = None

    @field_validator("DB_SERVER", "DB_NAME", "DB_USER", "DB_DRIVER", "DB_PASSWORD", mode="before")
    @classmethod
    def require_connection_value(cls, value):
        raw = value.get_secret_value() if isinstance(value, SecretStr) else value
        if isinstance(raw, str) and (not raw.strip() or "\x00" in raw):
            raise ValueError("Se requiere un valor válido para la conexión.")
        return value

    @field_validator("DB_ENCRYPT", "DB_TRUST_CERT")
    @classmethod
    def validate_odbc_option(cls, value, info):
        value = value.strip().lower()
        allowed = {"yes", "no"}
        if info.field_name == "DB_ENCRYPT":
            allowed.update(("mandatory", "optional", "strict"))
        if value not in allowed:
            raise ValueError("Opción ODBC inválida.")
        return value


def load_settings() -> Settings:
    # Windows services may start in a different directory. Never search the CWD.
    explicit = os.environ.get("FARO_ENV_FILE")
    path = PROJECT_ENV if explicit is None else Path(explicit)
    if explicit is not None and (not path.is_absolute() or not path.is_file()):
        raise RuntimeError("FARO_ENV_FILE debe indicar la ruta absoluta de un archivo existente.")
    try:
        return Settings(_env_file=path)
    except (OSError, UnicodeError):
        raise RuntimeError("No se pudo leer el archivo de configuración de Faro.") from None


settings = load_settings()


def require_session_secret() -> str:
    secret = settings.SESSION_SECRET
    value = secret.get_secret_value().strip() if secret else ""
    # Reject repeated short placeholders even when they meet the length floor.
    if len(value) < 32 or any(value == value[:n] * (len(value) // n) for n in range(1, 17)):
        raise RuntimeError(
            "SESSION_SECRET must be configured with at least 32 random characters "
            "before the application can start."
        )
    return value
