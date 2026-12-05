import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Settings:
    database_path: str = field(default_factory=lambda: os.environ.get("DATABASE_PATH", "ticketdesk.db"))
    secret_key: str = field(default_factory=lambda: os.environ.get("SECRET_KEY", ""))
    discord_token: str = field(default_factory=lambda: os.environ.get("DISCORD_TOKEN", ""))
    telegram_token: str = field(default_factory=lambda: os.environ.get("TELEGRAM_BOT_TOKEN", ""))
    telegram_api: str = field(default_factory=lambda: os.environ.get("TELEGRAM_API_URL", "https://api.telegram.org"))
    discord_guild_ids: str = field(default_factory=lambda: os.environ.get("DISCORD_GUILD_IDS", ""))
    secure_cookies: bool = field(default_factory=lambda: os.environ.get("SECURE_COOKIES", "0") == "1")
    host: str = field(default_factory=lambda: os.environ.get("HOST", "0.0.0.0"))
    port: int = field(default_factory=lambda: int(os.environ.get("PORT", "8080")))

    @property
    def allowed_guilds(self) -> set[int]:
        return {int(x) for x in self.discord_guild_ids.replace(",", " ").split() if x.isdigit()}


def ensure_secret(settings: Settings) -> str:
    """SECRET_KEY if given, else one generated next to the database so sessions survive restarts."""
    if settings.secret_key:
        return settings.secret_key
    path = Path(settings.database_path + ".secret")
    if not path.exists():
        path.write_text(secrets.token_urlsafe(48))
        path.chmod(0o600)
    return path.read_text().strip()
