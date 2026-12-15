"""Gateway configuration, read from the environment (see docs/design.md)."""

from enum import StrEnum

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class BudgetMode(StrEnum):
    RESERVATION = "reservation"
    POST_CALL = "post-call"
    SELF_REPORT = "self-report"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="", case_sensitive=False)

    redis_url: str = "redis://localhost:6379/0"
    budget_mode: BudgetMode = BudgetMode.RESERVATION

    # Mock LLM profile (Experiment protocol, docs/design.md).
    mock_seed: int = 0
    mock_latency_median_s: float = 2.0
    mock_latency_sigma: float = 0.5
    mock_prompt_tokens: int = 200
    mock_completion_median: float = 150.0
    mock_completion_sigma: float = 0.5
    mock_error_rate: float = 0.0
    mock_rate_limit_rps: float = 0.0  # 0 = provider rate limit off

    # Per-team gateway rate limit (Experiment 2 mitigation), checked before budget admission.
    team_rate_limit_rps: float = 0.0  # 0 = off

    # Live provider (one OpenAI-compatible adapter, profiles in providers.py).
    live_provider: str = "openai"  # openai | xai | anthropic
    # Falls back to OPENAI_API_KEY / XAI_API_KEY / ANTHROPIC_API_KEY.
    live_api_key: SecretStr = SecretStr("")
    live_model: str = ""  # overrides the profile default
    live_price_in: float | None = None  # USD per 1M tokens, overrides the profile
    live_price_out: float | None = None
    live_timeout_s: float = 60.0

    # Platform-wide spend cap for live providers, in USD.
    spend_cap_usd: float = 5.0


def get_settings() -> Settings:
    return Settings()
