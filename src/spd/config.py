"""All configuration comes from environment variables or a `.env` file."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from spd.core.models import AudioFormat, CoreConfig


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    download_dir: Path = Path("downloads")
    # Bot state: SQLite cache and temporary files.
    data_dir: Path = Path("data")
    default_format: AudioFormat = AudioFormat.M4A
    max_playlist_items: int = 100
    max_concurrent_jobs: int = 2
    # Bot: test YouTube this often and message the admins when it starts refusing.
    # 0 turns the hourly test off (real download errors still trigger the alert).
    youtube_check_minutes: int = 60
    enrich_metadata: bool = True
    fetch_lyrics: bool = True

    ytdlp_cookies_file: Path | None = None
    ytdlp_cookies_from_browser: str | None = None
    ytdlp_proxy: str | None = None
    ytdlp_pot_provider_url: str | None = None

    spotify_client_id: str | None = None
    spotify_client_secret: str | None = None

    telegram_bot_token: str | None = None
    allowed_user_ids: str = ""
    # Who gets access requests and may use /users. Empty = the first allowed ID.
    admin_user_ids: str = ""

    @field_validator(
        "ytdlp_cookies_file",
        "ytdlp_cookies_from_browser",
        "ytdlp_proxy",
        "ytdlp_pot_provider_url",
        "spotify_client_id",
        "spotify_client_secret",
        "telegram_bot_token",
        mode="before",
    )
    @classmethod
    def _blank_is_none(cls, value: object) -> object:
        """`KEY=` in .env means "not set", not an empty string."""
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @property
    def core(self) -> CoreConfig:
        return CoreConfig(
            cookies_file=self.ytdlp_cookies_file,
            cookies_from_browser=self.ytdlp_cookies_from_browser,
            proxy=self.ytdlp_proxy,
            pot_provider_url=self.ytdlp_pot_provider_url,
            spotify_client_id=self.spotify_client_id,
            spotify_client_secret=self.spotify_client_secret,
            enrich=self.enrich_metadata,
            lyrics=self.fetch_lyrics,
        )

    @staticmethod
    def _ids(text: str) -> list[int]:
        parts = text.replace(";", ",").split(",")
        return list(dict.fromkeys(int(p) for p in parts if p.strip()))

    @property
    def allowed_user_id_list(self) -> list[int]:
        return self._ids(self.allowed_user_ids)

    @property
    def allowed_user_id_set(self) -> frozenset[int]:
        return frozenset(self.allowed_user_id_list)

    @property
    def admin_user_id_list(self) -> list[int]:
        """Explicit admins, else the first allowed ID (the owner)."""
        return self._ids(self.admin_user_ids) or self.allowed_user_id_list[:1]


@lru_cache
def get_settings() -> Settings:
    return Settings()
