from uuid import UUID
from urllib.parse import urlsplit, parse_qs

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_name: str = "Speech Therapy API"
    environment: str = "development"
    demo_mode: bool = False  # test-only in this build; runtime uses SQLite by default
    database_backend: str = "sqlite"
    database_url: str | None = None
    direct_database_url: str | None = None
    database_pool_size: int = 5
    # Open registration is intended for synthetic/demo accounts. Clinics can opt into an invitation gate.
    therapist_invite_required: bool = False
    therapist_invite_code: str | None = None
    local_db_path: str | None = None
    audio_storage_path: str | None = None
    jwt_secret: str = "sound-buddy-dev-secret-change-me"
    access_token_minutes: int = 720
    seed_password: str = "SoundBuddy@2026!"
    supabase_url: str | None = None
    supabase_anon_key: str | None = None
    supabase_service_role_key: str | None = None
    registration_organization_id: UUID = UUID("11111111-1111-1111-1111-111111111111")
    gemini_api_key: str | None = None
    openai_api_key: str | None = None
    azure_speech_key: str | None = None
    azure_speech_region: str | None = None
    azure_speech_language: str = "en-US"
    # tiny keeps CPU/RAM usage practical on the Render free instance. Larger
    # models can be selected explicitly with WHISPER_MODEL when resources allow.
    whisper_model: str = "tiny"
    cors_origins: str = "http://localhost:5173"
    cors_origin_regex: str | None = r"^https://([a-z0-9-]+\.)?ngrok(-free)?\.(dev|app)$"

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    @field_validator("supabase_url", "supabase_anon_key", "supabase_service_role_key", mode="before")
    @classmethod
    def strip_supabase_values(cls, value: str | None) -> str | None:
        return value.strip() if isinstance(value, str) else value

    @field_validator("jwt_secret", "cors_origins", mode="before")
    @classmethod
    def strip_config_values(cls, value: str) -> str:
        return value.strip() if isinstance(value, str) else value

    @field_validator("database_url", "direct_database_url", "therapist_invite_code", mode="before")
    @classmethod
    def strip_database_values(cls, value: str | None) -> str | None:
        return value.strip() if isinstance(value, str) else value

    @field_validator("database_pool_size")
    @classmethod
    def validate_pool_size(cls, value: int) -> int:
        if not 1 <= value <= 20:
            raise ValueError("DATABASE_POOL_SIZE must be between 1 and 20")
        return value

    @property
    def cors_origin_list(self) -> list[str]:
        return [item.strip() for item in self.cors_origins.split(",") if item.strip()]

    @property
    def is_production(self) -> bool:
        return self.environment.casefold() in {"production", "prod"}

    def validate_runtime(self) -> None:
        backend = self.database_backend.casefold()
        if backend not in {"sqlite", "supabase", "neon", "memory"}:
            raise RuntimeError("DATABASE_BACKEND must be sqlite, supabase, neon, or memory")
        if self.therapist_invite_required and not self.therapist_invite_code:
            raise RuntimeError("THERAPIST_INVITE_CODE must be configured when THERAPIST_INVITE_REQUIRED is true")
        if self.is_production and self.demo_mode:
            raise RuntimeError("DEMO_MODE must be false in production")
        if self.is_production and (len(self.jwt_secret) < 32 or self.jwt_secret.startswith("sound-buddy-")):
            raise RuntimeError("JWT_SECRET must be explicitly configured in production")
        if self.is_production and backend not in {"neon", "supabase"}:
            raise RuntimeError("Production deployments must use DATABASE_BACKEND=neon or supabase")
        if backend == "neon" and not self.demo_mode:
            if not self.database_url:
                raise RuntimeError("DATABASE_URL must be configured for Neon")
            for url in (self.database_url, self.direct_database_url):
                if not url:
                    continue
                parsed = urlsplit(url)
                if parsed.scheme not in {"postgresql", "postgres"} or not parsed.hostname:
                    raise RuntimeError("Neon database URLs must be PostgreSQL connection strings")
                if self.is_production and parse_qs(parsed.query).get("sslmode", [""])[0] not in {"require", "verify-ca", "verify-full"}:
                    raise RuntimeError("Neon database URLs must require TLS in production")
            if not all((self.supabase_url, self.supabase_service_role_key)):
                raise RuntimeError("Neon mode requires Supabase Auth and private Storage credentials")
        if self.is_production and not all((self.supabase_url, self.supabase_anon_key, self.supabase_service_role_key)):
            raise RuntimeError("Production deployments require SUPABASE_URL, SUPABASE_ANON_KEY, and SUPABASE_SERVICE_ROLE_KEY")
        if self.is_production and (
            not any(origin.startswith("https://") for origin in self.cors_origin_list)
            or "*" in self.cors_origin_list
        ):
            raise RuntimeError("Production CORS_ORIGINS must include an HTTPS origin")
        if self.is_production and self.registration_organization_id.int == 0:
            raise RuntimeError("REGISTRATION_ORGANIZATION_ID must be configured in production")


settings = Settings()
