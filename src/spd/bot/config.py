"""Bot settings, read from the environment (and a .env file if present)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


def _ids(value: str | None) -> frozenset[int]:
    return frozenset(int(x) for x in (value or "").replace(";", ",").split(",") if x.strip())


@dataclass(frozen=True)
class Config:
    token: str
    admin_ids: frozenset[int]
    allowed_ids: frozenset[int] = field(default_factory=frozenset)
    data_dir: Path = Path("data")
    work_dir: Path = Path("data/work")
    # A self-hosted Bot API server lifts the upload limit from 50 MB to 2000 MB.
    api_url: str | None = None
    max_upload_mb: int = 50
    max_concurrent_jobs: int = 2
    # Links up to this length with no tracklist are downloaded without asking.
    auto_download_minutes: int = 15
    max_parts: int = 60
    cookies_file: str | None = None
    proxy: str | None = None

    @property
    def max_upload_bytes(self) -> int:
        # Leave headroom for multipart overhead and estimation error.
        return int(self.max_upload_mb * 1024 * 1024 * 0.96)

    @property
    def ydl_opts(self) -> dict[str, Any]:
        opts: dict[str, Any] = {}
        if self.cookies_file:
            opts["cookiefile"] = self.cookies_file
        if self.proxy:
            opts["proxy"] = self.proxy
        return opts

    @classmethod
    def from_env(cls) -> Config:
        try:
            from dotenv import load_dotenv
            load_dotenv()
        except ImportError:
            pass
        token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        if not token:
            raise SystemExit("TELEGRAM_BOT_TOKEN is not set (see .env.example)")
        admins = _ids(os.environ.get("ADMIN_USER_IDS"))
        if not admins:
            raise SystemExit("ADMIN_USER_IDS is not set: put your own Telegram user ID there "
                             "(message @userinfobot to get it)")
        data_dir = Path(os.environ.get("DATA_DIR", "data"))
        api_url = os.environ.get("TELEGRAM_API_URL") or None
        return cls(
            token=token,
            admin_ids=admins,
            allowed_ids=_ids(os.environ.get("ALLOWED_USER_IDS")),
            data_dir=data_dir,
            work_dir=Path(os.environ.get("WORK_DIR", data_dir / "work")),
            api_url=api_url,
            max_upload_mb=int(os.environ.get("MAX_UPLOAD_MB") or (2000 if api_url else 50)),
            max_concurrent_jobs=int(os.environ.get("MAX_CONCURRENT_JOBS", 2)),
            auto_download_minutes=int(os.environ.get("AUTO_DOWNLOAD_MINUTES", 15)),
            max_parts=int(os.environ.get("MAX_PARTS", 60)),
            cookies_file=os.environ.get("YTDLP_COOKIES_FILE") or None,
            proxy=os.environ.get("YTDLP_PROXY") or None,
        )
