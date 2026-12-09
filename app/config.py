import os
import secrets
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

load_dotenv()

KST = ZoneInfo("Asia/Seoul")


def normalize_db_url(url: str) -> str:
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://") :]
    if url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[len("postgresql://") :]
    return url


def _env(key: str, default: str = "") -> str:
    return os.getenv(key, default).strip()


@dataclass(frozen=True)
class Settings:
    brand: str = field(default_factory=lambda: _env("BRAND", "DREAM PLUS"))
    group_name: str = field(default_factory=lambda: _env("GROUP_NAME", "은혜다락방"))
    database_url: str = field(
        default_factory=lambda: normalize_db_url(_env("DATABASE_URL") or "sqlite:///./local.db")
    )
    leader_code: str = field(default_factory=lambda: _env("LEADER_CODE"))
    admin_code: str = field(default_factory=lambda: _env("ADMIN_CODE"))
    # Without SECRET_KEY, sessions survive only until the next restart.
    secret_key: str = field(default_factory=lambda: _env("SECRET_KEY") or secrets.token_urlsafe(32))
    anthropic_api_key: str = field(default_factory=lambda: _env("ANTHROPIC_API_KEY").strip("\"'"))
    auth_grace_minutes: int = field(default_factory=lambda: int(_env("AUTH_GRACE_MINUTES") or 30))
    # Sorting prayer notes by member is simple extraction, so the cheaper Haiku is enough.
    claude_model: str = field(default_factory=lambda: _env("CLAUDE_MODEL") or "claude-haiku-4-5")
    claude_fallback_model: str = field(
        default_factory=lambda: _env("CLAUDE_FALLBACK_MODEL") or "claude-sonnet-5-5"
    )
    # Monthly per-member reports weigh several months of notes, so they get the stronger model.
    # Names are swapped for [P1]-style tokens before anything goes to the AI provider.
    ai_mask_names: bool = field(default_factory=lambda: _env("AI_MASK_NAMES", "1").lower() not in ("0", "false", "no"))
    claude_report_model: str = field(default_factory=lambda: _env("CLAUDE_REPORT_MODEL") or "claude-sonnet-5-5")

    @property
    def codes_configured(self) -> bool:
        return bool(self.leader_code and self.admin_code)

    @property
    def effective_leader_code(self) -> str:
        return self.leader_code or "1111"

    @property
    def effective_admin_code(self) -> str:
        return self.admin_code or "0000"

    @property
    def ai_enabled(self) -> bool:
        return bool(self.anthropic_api_key)


settings = Settings()
