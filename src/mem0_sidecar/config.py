from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class SidecarSettings(BaseSettings):
    reviewed_fixture_enabled: bool = False
    reviewed_dedicated_ingress: bool = False
    database_url: str = Field(default="sqlite:///./mem0_sidecar.sqlite3")
    mem0_base_url: str = Field(default="http://127.0.0.1:8000")
    mem0_api_key: str | None = Field(default=None)
    mem0_api_key_header_name: str = Field(default="X-API-Key")
    mem0_api_key_prefix: str = Field(default="")
    mem0_extra_headers: dict[str, str] = Field(default_factory=dict)
    mem0_request_timeout_seconds: float = Field(default=30.0, gt=0)
    mem0_connect_timeout_seconds: float | None = Field(default=None, gt=0)
    mem0_verify_tls: bool = Field(default=True)
    mem0_ca_bundle: str | None = Field(default=None)
    mem0_memories_path: str = Field(default="/memories")
    mem0_search_path: str = Field(default="/search")
    default_project_id: str = Field(default="default")
    allow_adopt_unscoped_memories: bool = Field(
        default=False,
        validation_alias="MEM0_SIDECAR_ALLOW_ADOPT_UNSCOPED",
    )
    direct_write_sync_enabled: bool = Field(default=False)
    direct_write_sync_interval_seconds: float = Field(default=60.0, ge=1.0)
    direct_write_sync_scan_limit: int = Field(default=5000, ge=1, le=5000)
    direct_write_sync_legacy_cap: int = Field(default=1000, ge=0, le=5000)
    direct_write_sync_default_app_id: str = Field(default="default")
    worker_poll_interval_seconds: float = Field(default=1.0, ge=0.1)
    consolidation_enabled: bool = Field(default=False)
    consolidation_scheduler_interval_seconds: float = Field(default=300.0, ge=1.0)
    consolidation_job_lease_seconds: int = Field(default=300, ge=30, le=3600)
    consolidation_hard_delete_enabled: bool = Field(default=False)
    consolidation_bridge_routing_required: bool = Field(default=True)
    client_auth_enabled: bool = Field(default=True)
    client_auth_path: str = Field(default="/auth/me")
    client_auth_timeout_seconds: float = Field(default=5.0, gt=0, le=30)
    client_auth_allow_bootstrap_admin: bool = Field(default=True)
    memory_cursor_secret: SecretStr | None = Field(default=None, min_length=32)
    log_level: str = Field(default="INFO")
    log_format: Literal["text", "json"] = Field(default="text")
    request_id_header: str = Field(default="X-Request-ID")

    model_config = SettingsConfigDict(
        env_prefix="MEM0_SIDECAR_",
        env_file=".env",
        extra="ignore",
    )


@lru_cache(maxsize=1)
def load_settings() -> SidecarSettings:
    return SidecarSettings()
