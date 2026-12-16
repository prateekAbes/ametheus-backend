import os
from typing import List, Union, Optional
from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
    )

    PROJECT_NAME: str = "AMETHEUS Esports Engine"
    FRONTEND_URL: str = "https://www.ametheus.games"
    API_V1_STR: str = "/api/v1"
    MONGODB_URI: str = "mongodb://localhost:27017"
    MONGODB_DB_NAME: str = "ametheus"
    DATABASE_URL: str = "sqlite+aiosqlite:///./ametheus.db"
    SECRET_KEY: str = "ametheus_solar_vanguard_secure_key_2026"
    CORS_ORIGINS: Union[List[str], str] = [
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://localhost:8000",
        "https://ametheus.games",
        "https://www.ametheus.games",
        "https://ametheus-frontend.vercel.app",
    ]
    CLERK_ISSUER: str = "https://clerk.ametheus.gg"
    CLERK_PUBLISHABLE_KEY: Optional[str] = None
    CLERK_SECRET_KEY: Optional[str] = None
    CLERK_JWT_KEY: Optional[str] = None
    SUPER_ADMIN_EMAIL: str = "admin@ametheus.gg"
    SUPPORT_PHONE: str = "+91 98765 43210"
    SUPPORT_ADMIN_EMAIL: str = "support@tenetadmissions.com"
    ESCROW_SECRET_KEY: str = "ametheus_escrow_vault_secret_2026"

    # =========================================================
    # EMAIL CONFIGURATION (BREVO SMTP & SENDER IDENTITIES)
    # =========================================================
    EMAIL_ENABLED: bool = True

    # Brevo Shared Outgoing SMTP
    SMTP_HOST: str = "smtp-relay.brevo.com"
    SMTP_PORT: int = 587
    SMTP_USERNAME: Optional[str] = None
    SMTP_PASSWORD: Optional[str] = None
    SMTP_USE_TLS: bool = True

    # Sender Identities & Centralized Reply-To Routing
    SUPPORT_EMAIL: str = "support@ametheus.games"
    SUPPORT_EMAIL_NAME: str = "Ametheus Support"

    NOREPLY_EMAIL: str = "noreply@ametheus.games"
    NOREPLY_EMAIL_NAME: str = "Ametheus"

    OFFICIAL_EMAIL: str = "official@ametheus.games"
    OFFICIAL_EMAIL_NAME: str = "Ametheus"

    AUTOMATED_EMAIL: str = "noreply@ametheus.games"

    # Centralized Reply-To Routing (loaded from environment; no hardcoded fallback)
    INBOUND_REPLY_TO_EMAIL: Optional[str] = None
    OFFICIAL_REPLY_TO_EMAIL: Optional[str] = None

    # =========================================================
    # RESEND INBOUND EMAIL CONFIGURATION
    # =========================================================
    RESEND_API_KEY: Optional[str] = None
    RESEND_WEBHOOK_SECRET: Optional[str] = None

    # =========================================================
    # SECURE ATTACHMENT QUARANTINE & CLAMAV SCANNER CONFIG
    # =========================================================
    ATTACHMENT_STORAGE_ROOT: str = "/var/lib/ametheus-attachments"
    ATTACHMENT_TMP_DIR: Optional[str] = None
    ATTACHMENT_QUARANTINE_DIR: Optional[str] = None
    ATTACHMENT_CLEAN_DIR: Optional[str] = None
    ATTACHMENT_BLOCKED_DIR: Optional[str] = None
    ATTACHMENT_MAX_SIZE_BYTES: int = 10 * 1024 * 1024  # 10 MiB
    ATTACHMENT_MAX_ARCHIVE_ENTRIES: int = 100
    ATTACHMENT_MAX_ARCHIVE_DEPTH: int = 2
    ATTACHMENT_MAX_ARCHIVE_UNCOMPRESSED_BYTES: int = 25 * 1024 * 1024  # 25 MiB
    ATTACHMENT_MAX_ARCHIVE_RATIO: float = 50.0
    ATTACHMENT_SCANNER_ENABLED: bool = True
    ATTACHMENT_SCANNER_SOCKET_PATH: str = "/run/ametheus-scanner/scanner.sock"
    ATTACHMENT_SCANNER_CONNECT_TIMEOUT_SECONDS: float = 2.0
    ATTACHMENT_SCANNER_TIMEOUT_SECONDS: float = 45.0
    ATTACHMENT_CONTAINER_TIMEOUT_SECONDS: float = 30.0
    ATTACHMENT_SCAN_LEASE_SECONDS: int = 240
    ATTACHMENT_SCAN_MAX_RETRIES: int = 5
    ATTACHMENT_SCAN_RETRY_BASE_SECONDS: int = 15
    ATTACHMENT_SCAN_POLL_INTERVAL_SECONDS: float = 2.0
    ATTACHMENT_CLAMAV_IMAGE: Optional[str] = None
    ATTACHMENT_CLAMAV_DB_DIR: Optional[str] = None
    ATTACHMENT_CLAMAV_UID: int = 1002
    ATTACHMENT_CLAMAV_GID: int = 1002
    ATTACHMENT_UBUNTU_GID: Optional[int] = None
    CLAMAV_MAX_SCANTIME_MS: int = 25000
    ATTACHMENT_SCANNER_CPUS: str = "1.0"
    ATTACHMENT_SCANNER_MEMORY: str = "1536m"
    ATTACHMENT_SCANNER_PIDS_LIMIT: int = 64
    ATTACHMENT_SCANNER_TMPFS_SIZE: str = "64m"
    ATTACHMENT_CLEANUP_USE_SUDO: bool = False
    ATTACHMENT_CLEANUP_HELPER_PATH: str = "/usr/local/sbin/ametheus-cleanup-test-attachment"

    @model_validator(mode="before")
    @classmethod
    def resolve_v2_attachment_env_aliases(cls, data: object) -> object:
        if not isinstance(data, dict):
            return data
        updated = dict(data)
        alias_map = {
            "ATTACHMENT_STORAGE_ROOT": "ATTACHMENTS_ROOT_DIR",
            "ATTACHMENT_SCANNER_SOCKET_PATH": "SCANNER_SOCKET_PATH",
            "ATTACHMENT_CLAMAV_IMAGE": "CLAMAV_IMAGE_DIGEST",
            "ATTACHMENT_CLAMAV_DB_DIR": "CLAMAV_DB_DIR",
            "ATTACHMENT_MAX_SIZE_BYTES": "MAX_ATTACHMENT_BYTES",
            "ATTACHMENT_SCAN_MAX_RETRIES": "MAX_SCAN_ATTEMPTS",
            "ATTACHMENT_CONTAINER_TIMEOUT_SECONDS": "CONTAINER_TIMEOUT_SECONDS",
            "ATTACHMENT_CLAMAV_GID": "CLAMAV_GID",
            "ATTACHMENT_CLAMAV_UID": "CLAMAV_UID",
            "ATTACHMENT_UBUNTU_GID": "UBUNTU_GID",
        }
        for canonical_field, v2_env in alias_map.items():
            if canonical_field not in updated or updated[canonical_field] is None:
                v2_val = os.getenv(v2_env)
                if v2_val is not None and v2_val.strip() != "":
                    updated[canonical_field] = v2_val.strip()
        return updated

    @field_validator(
        "EMAIL_ENABLED",
        "SMTP_USE_TLS",
        mode="before"
    )
    @classmethod
    def resolve_bool_flags(cls, v: Union[bool, str, None]) -> bool:
        if v is None:
            return True
        if isinstance(v, bool):
            return v
        if isinstance(v, str):
            return v.strip().lower() in ("true", "1", "yes", "on", "t")
        return bool(v)

    @field_validator("SMTP_PORT", mode="before")
    @classmethod
    def resolve_smtp_port(cls, v: Union[int, str, None]) -> int:
        if v is None or v == "":
            return 587
        try:
            return int(v)
        except (ValueError, TypeError):
            return 587

    @field_validator("SMTP_HOST", mode="before")
    @classmethod
    def resolve_smtp_host(cls, v: Optional[str]) -> str:
        if v and v.strip():
            return v.strip().strip("'\"")
        for key in ["EMAIL_HOST", "MAIL_SERVER", "SMTP_SERVER"]:
            val = os.getenv(key)
            if val and val.strip():
                return val.strip().strip("'\"")
        return "smtp-relay.brevo.com"

    @field_validator("SMTP_USERNAME", mode="before")
    @classmethod
    def resolve_smtp_username(cls, v: Optional[str]) -> Optional[str]:
        if v and v.strip():
            return v.strip().strip("'\"")
        for key in ["SMTP_USER", "EMAIL_HOST_USER", "MAIL_USERNAME"]:
            val = os.getenv(key)
            if val and val.strip():
                return val.strip().strip("'\"")
        return None

    @field_validator("SMTP_PASSWORD", mode="before")
    @classmethod
    def resolve_smtp_password(cls, v: Optional[str]) -> Optional[str]:
        if v and v.strip():
            return v.strip().strip("'\"")
        for key in ["EMAIL_HOST_PASSWORD", "MAIL_PASSWORD", "SMTP_PASS"]:
            val = os.getenv(key)
            if val and val.strip():
                return val.strip().strip("'\"")
        return None

    @field_validator("INBOUND_REPLY_TO_EMAIL", "OFFICIAL_REPLY_TO_EMAIL", mode="before")
    @classmethod
    def resolve_optional_reply_to(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        cleaned = str(v).strip().strip("'\"")
        return cleaned if cleaned else None

    @field_validator("DATABASE_URL", mode="before")
    @classmethod
    def assemble_db_url(cls, v: str) -> str:
        if not v:
            return "sqlite+aiosqlite:///./ametheus.db"
        # Render PostgreSQL URL compatibility
        if v.startswith("postgres://"):
            v = v.replace("postgres://", "postgresql+asyncpg://", 1)
        elif v.startswith("postgresql://") and not v.startswith("postgresql+asyncpg://"):
            v = v.replace("postgresql://", "postgresql+asyncpg://", 1)

        # Strip sslmode=require from query params as asyncpg handles SSL via connect_args or ssl context
        if "sslmode=" in v:
            v = v.replace("?sslmode=require", "").replace("&sslmode=require", "")
        return v

    @field_validator("CORS_ORIGINS", mode="before")
    @classmethod
    def assemble_cors_origins(cls, v: Union[str, List[str]]) -> List[str]:
        if isinstance(v, str):
            raw = v.strip()
            if raw.startswith("["):
                try:
                    import json
                    parsed = json.loads(raw)
                    if isinstance(parsed, list):
                        return [str(i).strip().rstrip("/") for i in parsed if str(i).strip()]
                except Exception:
                    pass
            return [i.strip().strip("'\"").rstrip("/") for i in raw.split(",") if i.strip()]
        return [str(i).strip().rstrip("/") for i in v if str(i).strip()]


settings = Settings()
