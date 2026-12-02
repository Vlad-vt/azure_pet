"""Application settings loaded from environment variables (prefix ``SKUMATCH_``)."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal, Self
from urllib.parse import quote

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="SKUMATCH_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    env: Literal["local", "test", "ci", "azure", "k8s", "aws"] = "local"
    log_level: str = "INFO"
    log_json: bool = True

    # Database
    database_url: str = "postgresql+asyncpg://skumatch:skumatch@localhost:6432/skumatch"
    database_url_direct: str | None = None
    db_pool_size: int = Field(default=5, ge=1, le=50)
    db_max_overflow: int = Field(default=5, ge=0, le=50)
    db_pool_timeout_s: float = 10.0
    db_pool_recycle_s: int = 1800
    db_statement_timeout_ms: int = 5000
    db_pgbouncer: bool = False
    # A pre-ping costs one extra round-trip per checkout (~25-30 ms cross-region on Azure); with it
    # off, the engine retries a match once on a dropped connection instead (see MatchEngine).
    db_pool_pre_ping: bool = True
    db_ssl: bool = False
    # Alternative to a full URL: discrete parts (ECS/Kubernetes secrets inject the password on
    # its own). When `db_host` is set the URL is assembled with the password URL-encoded.
    db_host: str | None = None
    db_port: int = 5432
    db_name: str = "skumatch"
    db_user: str | None = None
    db_password: str | None = Field(default=None, repr=False)

    # Embeddings
    model_dir: Path = Path("./models/multilingual-e5-small")
    embedding_dim: int = 384
    embedding_batch_size: int = 64
    embedding_threads: int = 0  # 0 -> onnxruntime default (physical cores)

    # Azure OpenAI (offline benchmark + LLM judge only; keyless Entra ID auth)
    aoai_endpoint: str | None = None
    aoai_embedding_deployment: str = "text-embedding-3-small"
    aoai_judge_deployment: str = "gpt-4.1-mini"

    # Retrieval / fusion
    rrf_k: int = Field(default=60, ge=1)
    rrf_w_dense: float = Field(default=0.5, ge=0.0)  # dev-tuned (docs/eval_report.md)
    rrf_w_fts: float = Field(default=0.25, ge=0.0)  # dev-tuned
    rrf_w_trgm: float = Field(default=1.5, ge=0.0)  # dev-tuned
    rrf_w_unit: float = Field(default=1.0, ge=0.0)  # dev-tuned
    rrf_unit_window: int = Field(default=20, ge=1, le=500)
    trgm_threshold: float = Field(default=0.15, ge=0.0, le=1.0)
    candidates_per_retriever: int = Field(default=50, ge=1, le=500)
    hnsw_ef_search: int = Field(default=80, ge=10, le=1000)
    max_batch_size: int = Field(default=100, ge=1, le=1000)

    def session_gucs(self) -> dict[str, str]:
        """Retrieval GUCs. Pinned per connection when not behind PgBouncer (see db.session)."""
        return {
            "hnsw.ef_search": str(max(self.hnsw_ef_search, self.candidates_per_retriever)),
            "pg_trgm.similarity_threshold": str(self.trgm_threshold),
        }

    @model_validator(mode="after")
    def _assemble_url(self) -> Self:
        if self.db_host:
            if not (self.db_user and self.db_password):
                raise ValueError(
                    "SKUMATCH_DB_HOST requires SKUMATCH_DB_USER and SKUMATCH_DB_PASSWORD"
                )
            self.database_url = (
                f"postgresql+asyncpg://{quote(self.db_user, safe='')}:"
                f"{quote(self.db_password, safe='')}@{self.db_host}:{self.db_port}/{self.db_name}"
            )
        return self

    @property
    def migration_url(self) -> str:
        return self.database_url_direct or self.database_url


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
