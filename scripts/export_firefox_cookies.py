"""Write the YouTube cookies of one Firefox profile to a Netscape cookies.txt.

For the server's YTDLP_COOKIES_FILE. Use a Firefox profile that exists only for
this (signed in to a throwaway Google account, then closed and never browsed
with again): YouTube replaces the cookies of a session that stays in use, which
cancels the exported copy.

    uv run python scripts/export_firefox_cookies.py "<profile folder>" cookies.txt

<profile folder> is a folder name under %APPDATA%\\Mozilla\\Firefox\\Profiles
(Linux: ~/.mozilla/firefox), or a full path. Firefox must be closed. No cookie
values are printed. The output file is a login: do not commit or share it.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from yt_dlp.cookies import YoutubeDLCookieJar, extract_cookies_from_browser


def profiles_dir() -> Path:
    if os.name == "nt":
        return Path(os.environ["APPDATA"]) / "Mozilla" / "Firefox" / "Profiles"
    return Path.home() / ".mozilla" / "firefox"


def main() -> int:
    if len(sys.argv) != 3:
        print(__doc__)
        return 2
    profile = Path(sys.argv[1])
    if not profile.is_absolute():
        profile = profiles_dir() / sys.argv[1]
    if not profile.is_dir():
        print(f"No such Firefox profile folder: {profile}")
        return 1

    source = extract_cookies_from_browser("firefox", profile=str(profile))
    jar = YoutubeDLCookieJar(sys.argv[2])
    for cookie in source:
        if cookie.domain.endswith("youtube.com"):
            jar.set_cookie(cookie)
    jar.save(ignore_discard=True, ignore_expires=True)

    names = {cookie.name for cookie in jar}
    signed_in = "LOGIN_INFO" in names and bool(names & {"__Secure-1PSID", "__Secure-3PSID", "SID"})
    print(f"Wrote {len(names)} YouTube cookies to {sys.argv[2]}.")
    if not signed_in:
        print("Warning: no signed-in YouTube session in this profile; the file will not help.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
