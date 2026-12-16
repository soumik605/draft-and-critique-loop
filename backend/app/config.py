"""Settings, read from environment variables and backend/.env."""
from __future__ import annotations

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # --- LLM ---
    llm_provider: str = "google"              # google | openai | anthropic | fake
    llm_model: str = "gemini-3.1-flash-lite"  # writes the SQL (free tier on Google AI Studio)
    judge_model: str | None = None            # reviews the SQL (defaults to llm_model)
    google_api_key: str | None = None         # https://aistudio.google.com/apikey
    openai_api_key: str | None = None
    anthropic_api_key: str | None = None
    temperature: float | None = 0.0           # leave empty for models that reject temperature
    max_output_tokens: int = 600              # caps the cost of one call
    llm_timeout_s: float = 30.0

    # Prices per 1M tokens. PLACEHOLDERS: copy the real numbers from your provider's pricing page.
    price_input_per_mtok: float = 0.15
    price_output_per_mtok: float = 0.60

    # --- Loop limits ---
    max_rounds: int = 4
    max_rounds_ceiling: int = 6               # hard ceiling for per-request overrides
    budget_usd: float = 0.02
    budget_ceiling_usd: float = 0.05
    accept_score: float = 8.0
    run_timeout_s: float = 120.0

    # --- Public-endpoint protection ---
    daily_spend_cap_usd: float = 2.0
    rate_limit_per_min: int = 10

    # --- Data ---
    db_path: str = "data/shop.db"
    sql_timeout_s: float = 2.0
    max_fetch_rows: int = 200                 # rows fetched for checks
    preview_rows: int = 10                    # rows shown to the judge and the UI
    today: str = "2025-12-31"                 # pinned "today" so relative dates are reproducible

    version: str = "0.1.0"


@lru_cache
def get_settings() -> Settings:
    return Settings()
