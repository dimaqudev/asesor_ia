"""Settings: secrets stay hidden, missing values fail only at the point of use, the .env location is movable."""
from __future__ import annotations

import pytest

from common import settings as settings_mod
from common.paths import ROOT
from common.settings import MissingSetting, Settings


@pytest.fixture(autouse=True)
def _isolated_env(monkeypatch):
    for var in ("OPENAI_API_KEY", "OPENAI_CHAT_MODEL", "ALPACA_API_KEY", "ALPACA_PAPER_TRADE", "ORDER_MODE",
                "ASESORIA_ENV_FILE"):
        monkeypatch.delenv(var, raising=False)
    settings_mod.get_settings.cache_clear()
    yield
    settings_mod.get_settings.cache_clear()


def test_reads_env_file_and_hides_secrets(tmp_path, monkeypatch):
    env = tmp_path / "custom.env"
    env.write_text("OPENAI_API_KEY=sk-test-123\nOPENAI_CHAT_MODEL=some-model\n", encoding="utf-8")
    monkeypatch.setenv("ASESORIA_ENV_FILE", str(env))
    s = settings_mod.get_settings()
    assert s.require("openai_api_key") == "sk-test-123"
    assert s.openai_chat_model == "some-model"
    assert "sk-test-123" not in repr(s) and "sk-test-123" not in str(s.model_dump())


def test_missing_secret_fails_only_when_required(tmp_path, monkeypatch):
    monkeypatch.setenv("ASESORIA_ENV_FILE", str(tmp_path / "does-not-exist.env"))
    s = settings_mod.get_settings()                 # building settings never fails for a missing secret
    assert s.alpaca_api_key is None
    with pytest.raises(MissingSetting, match="ALPACA_API_KEY"):
        s.require("alpaca_api_key")


def test_defaults_are_safe():
    s = Settings(_env_file=None)
    assert s.alpaca_paper_trade == "true"
    assert s.order_mode == "live_paper"
    assert s.enable_sensitive_data is False
    assert s.openai_embedding_model == "text-embedding-3-small"


def test_invalid_order_mode_rejected(monkeypatch):
    monkeypatch.setenv("ORDER_MODE", "live")
    with pytest.raises(ValueError):
        Settings(_env_file=None)


def test_env_example_loads_and_its_empty_keys_count_as_missing(monkeypatch):
    keys = ("anthropic_api_key", "alpaca_api_key", "alpaca_secret_key", "gemini_api_key", "asesoria_api_key",
            "langsmith_api_key")
    for name in (*keys, "llm_gemini_api_key"):
        monkeypatch.delenv(name.upper(), raising=False)
    s = Settings(_env_file=ROOT / ".env.example")
    for name in keys:
        with pytest.raises(MissingSetting, match=name.upper()):
            s.require(name)
