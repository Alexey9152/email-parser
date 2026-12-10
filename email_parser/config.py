"""Runtime configuration: .env + CLI overrides."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")


def _env(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


def _env_float(name: str, default: float) -> float:
    try:
        return float(_env(name) or default)
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(_env(name) or default)
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = _env(name).lower()
    if not raw:
        return default
    return raw not in {"0", "false", "no", "off"}


# Effective daily cap when the user ticks "send above the daily limit" in the
# /send UI.  Large on purpose: the sent log still blocks duplicate letters.
NO_DAILY_LIMIT = 1_000_000


@dataclass(slots=True)
class Settings:
    """All knobs in one place. Values come from .env unless overridden."""

    maps_provider: str = "playwright"
    apify_token: str = ""
    apify_actor: str = "compass/crawler-google-places"
    apify_search_actor: str = "apify/google-search-scraper"
    outscraper_key: str = ""
    serpapi_key: str = ""
    search_backend: str = "auto"
    search_delay: float = 4.0
    search_cooldown: float = 120.0
    search_timeout: float = 420.0
    search_max_queries: int = 250

    http_timeout: float = 15.0
    http_workers: int = 8
    headless: bool = True
    # Optional authenticated Facebook session (created by ``facebook-login``).
    # A persistent Chromium profile also passes 18+ interstitials that hide the
    # contact block from logged-out visitors.
    facebook_profile_dir: str = ""
    facebook_storage_state: str = ""

    # --- outgoing mail (python main.py send) -----------------------------
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_ssl: bool = False
    smtp_starttls: bool = True
    mail_from: str = ""
    mail_from_name: str = "Alex Los"
    mail_reply_to: str = ""
    mail_bcc: str = ""
    mail_delay: float = 30.0
    mail_daily_limit: int = 50

    data_dir: Path = field(default_factory=lambda: PROJECT_ROOT / "data")

    @classmethod
    def from_env(cls) -> "Settings":
        settings = cls(
            maps_provider=_env("MAPS_PROVIDER", "playwright").lower(),
            apify_token=_env("APIFY_TOKEN"),
            apify_actor=_env("APIFY_ACTOR", "compass/crawler-google-places"),
            apify_search_actor=_env("APIFY_SEARCH_ACTOR", "apify/google-search-scraper"),
            outscraper_key=_env("OUTSCRAPER_API_KEY"),
            serpapi_key=_env("SERPAPI_KEY"),
            search_backend=_env("SEARCH_BACKEND", "auto").lower(),
            search_delay=_env_float("SEARCH_DELAY", 4.0),
            search_cooldown=_env_float("SEARCH_COOLDOWN", 120.0),
            search_timeout=_env_float("SEARCH_TIMEOUT", 420.0),
            search_max_queries=max(10, _env_int("SEARCH_MAX_QUERIES", 250)),
            http_timeout=_env_float("HTTP_TIMEOUT", 15.0),
            http_workers=max(1, _env_int("HTTP_WORKERS", 8)),
            headless=_env_bool("HEADLESS", True),
            facebook_profile_dir=_env("FACEBOOK_PROFILE_DIR"),
            facebook_storage_state=_env("FACEBOOK_STORAGE_STATE"),
            smtp_host=_env("SMTP_HOST"),
            smtp_port=_env_int("SMTP_PORT", 587),
            smtp_user=_env("SMTP_USER"),
            smtp_password=_env("SMTP_PASSWORD"),
            smtp_ssl=_env_bool("SMTP_SSL", False),
            smtp_starttls=_env_bool("SMTP_STARTTLS", True),
            mail_from=_env("MAIL_FROM"),
            mail_from_name=_env("MAIL_FROM_NAME", "Alex Los"),
            mail_reply_to=_env("MAIL_REPLY_TO"),
            mail_bcc=_env("MAIL_BCC"),
            mail_delay=_env_float("MAIL_DELAY", 30.0),
            mail_daily_limit=max(1, _env_int("MAIL_DAILY_LIMIT", 50)),
        )
        if not settings.facebook_profile_dir:
            default_profile = PROJECT_ROOT / "data" / "facebook-profile"
            if (default_profile / "Default").exists() or (
                default_profile / "Local State"
            ).exists():
                settings.facebook_profile_dir = str(default_profile)
        return settings

    def ensure_data_dir(self) -> Path:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        return self.data_dir
