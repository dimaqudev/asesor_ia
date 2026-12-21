"""Typed settings read from the environment and an optional .env file. The only place that reads secrets.

The .env file is <repo>/.env unless ASESORIA_ENV_FILE points elsewhere (a git worktree points it at the main
checkout's .env, which is never versioned). Secrets are SecretStr, so they never show up in reprs or logs.
A missing secret is not an error until a feature needs it: call `require()` at the point of use.
"""
from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import AliasChoices, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from common.paths import ROOT


class MissingSetting(RuntimeError):
    """A feature needs a setting that is not configured."""


class Settings(BaseSettings):
    model_config = SettingsConfigDict(extra="ignore", env_file_encoding="utf-8")

    # LLM and embeddings: model providers called directly
    openai_api_key: SecretStr | None = None
    openai_chat_model: str | None = None
    openai_embedding_model: str = "text-embedding-3-small"
    gemini_api_key: SecretStr | None = Field(
        default=None, validation_alias=AliasChoices("gemini_api_key", "llm_gemini_api_key"))
    anthropic_api_key: SecretStr | None = None
    anthropic_chat_model: str = "claude-sonnet-5-5"

    # Market data and paper trading (Alpaca MCP)
    alpaca_api_key: SecretStr | None = None
    alpaca_secret_key: SecretStr | None = None
    alpaca_paper_trade: str = "true"
    alpaca_toolsets: str = "account,trading,stock-data,news,assets"

    # Ingestion
    sec_user_agent: str | None = None
    embed_threads: int | None = None

    # API and runtime
    asesoria_api_key: SecretStr | None = None
    order_mode: Literal["live_paper", "dry_run"] = "live_paper"
    enable_sensitive_data: bool = False   # traces carry prompts, tool arguments and outputs (secrets still redacted)

    # Evaluator: the judge runs on Gemini (another model family than the advisor), see SPEC-evaluator
    evaluator_judge_model: str = "gemini-flash-lite-latest"

    # Tracing to LangSmith (OpenTelemetry). On when LANGSMITH_API_KEY is set, unless LANGSMITH_TRACING=false.
    langsmith_api_key: SecretStr | None = None
    langsmith_project: str = "asesoria"
    langsmith_endpoint: str = "https://api.smith.langchain.com"   # EU: https://eu.api.smith.langchain.com
    langsmith_tracing: bool = True

    def require(self, field: str) -> str:
        """Return a configured value (secrets unwrapped) or raise a message that names the variable."""
        value = getattr(self, field)
        if isinstance(value, SecretStr):
            value = value.get_secret_value()      # unwrap first: SecretStr("") is not equal to ""
        if value is None or value == "":
            raise MissingSetting(f"{field.upper()} is not set; add it to .env (see README.md)")
        return value


def env_file() -> Path:
    return Path(os.environ.get("ASESORIA_ENV_FILE") or ROOT / ".env")


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    path = env_file()
    return Settings(_env_file=path if path.exists() else None)
