"""All configuration comes from the environment (or a local .env file)."""

import base64
import json
from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "sqlite:///./local.db"

    # "google" in production; "csv" lets you run the whole pipeline with no Google account.
    sheet_backend: str = "google"
    google_sheet_id: str = ""
    google_worksheet: str = ""  # empty = first tab
    google_service_account_json: str = ""  # raw JSON or base64 of it
    csv_path: str = "companies.csv"

    groq_api_key: str = ""
    gemini_api_key: str = ""
    groq_base_url: str = "https://api.groq.com/openai/v1"
    gemini_base_url: str = "https://generativelanguage.googleapis.com/v1beta/openai"
    groq_model: str = "openai/gpt-oss-120b"
    groq_fallback_model: str = "openai/gpt-oss-20b"
    gemini_model: str = "gemini-3.5-flash-lite"
    llm_max_wait_seconds: int = 65

    github_token: str = ""  # optional: raises GitHub's 60 requests/hour anonymous limit
    admin_token: str = ""  # required to force a re-check of one company

    scheduler_enabled: bool = True
    poll_minutes: int = 5
    max_companies_per_run: int = 15
    refresh_days: int = 7
    max_attempts: int = 3

    bot_name: str = "company-intel-bot/1.0"
    bot_contact: str = ""  # e.g. your repo URL. Wikidata refuses bots that give no contact.
    browser_timeout_ms: int = 45_000
    browser_deadline_seconds: int = 240  # everything on one site, on a 0.1 CPU host
    allow_private_hosts: bool = False  # tests only: lets the browser open localhost

    @property
    def user_agent(self) -> str:
        return self.bot_name + (f" (+{self.bot_contact})" if self.bot_contact else "")

    @property
    def sqlalchemy_url(self) -> str:
        url = self.database_url
        for prefix in ("postgres://", "postgresql://"):
            if url.startswith(prefix):
                return "postgresql+psycopg://" + url[len(prefix) :]
        return url

    @property
    def service_account_info(self) -> dict:
        raw = self.google_service_account_json.strip()
        if not raw.startswith("{"):
            raw = base64.b64decode(raw).decode()
        return json.loads(raw)

    @property
    def sheet_url(self) -> str:
        if self.sheet_backend != "google" or not self.google_sheet_id:
            return ""
        return f"https://docs.google.com/spreadsheets/d/{self.google_sheet_id}/edit"


@lru_cache
def get_settings() -> Settings:
    return Settings()
