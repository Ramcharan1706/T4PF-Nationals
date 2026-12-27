import pytest

from app.config import Settings


def production_settings(**overrides):
    values = {
        "environment": "production",
        "database_backend": "supabase",
        "database_url": None,
        "direct_database_url": None,
        "demo_mode": False,
        "jwt_secret": "a-strong-production-secret-value",
        "supabase_url": "https://example.supabase.co",
        "supabase_anon_key": "anon-key",
        "supabase_service_role_key": "service-role-key",
        "cors_origins": "http://localhost:5173,https://t4-pf-nationals.vercel.app",
    }
    values.update(overrides)
    return Settings(**values)


def test_production_rejects_demo_mode():
    with pytest.raises(RuntimeError, match="DEMO_MODE"):
        production_settings(demo_mode=True).validate_runtime()


def test_production_requires_all_supabase_credentials():
    with pytest.raises(RuntimeError, match="SUPABASE"):
        production_settings(supabase_service_role_key=None).validate_runtime()


def test_production_requires_https_cors_origin():
    with pytest.raises(RuntimeError, match="HTTPS"):
        production_settings(cors_origins="http://localhost:5173").validate_runtime()


def test_neon_requires_database_url():
    with pytest.raises(RuntimeError, match="DATABASE_URL"):
        production_settings(database_backend="neon", database_url=None).validate_runtime()


def test_neon_requires_tls():
    with pytest.raises(RuntimeError, match="TLS"):
        production_settings(database_backend="neon", database_url="postgresql://app:password@db.example.test/app").validate_runtime()


def test_neon_accepts_valid_database_url():
    production_settings(database_backend="neon", database_url="postgresql://app:password@pooler.example.test/app?sslmode=require").validate_runtime()


def test_optional_therapist_invite_configuration():
    assert production_settings(therapist_invite_required=False,therapist_invite_code=None).therapist_invite_required is False
    production_settings(therapist_invite_required=False,therapist_invite_code=None).validate_runtime()
    with pytest.raises(RuntimeError,match="THERAPIST_INVITE_CODE"):
        production_settings(therapist_invite_required=True,therapist_invite_code=None).validate_runtime()
    production_settings(therapist_invite_required=True,therapist_invite_code="example").validate_runtime()
