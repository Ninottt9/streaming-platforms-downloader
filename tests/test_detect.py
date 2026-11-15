import pytest

from spd.core.detect import detect, normalize_url
from spd.core.models import Kind, Platform, SpdError

YT, YTM, SP, TT, SC = (
    Platform.YOUTUBE,
    Platform.YOUTUBE_MUSIC,
    Platform.SPOTIFY,
    Platform.TIKTOK,
    Platform.SOUNDCLOUD,
)

CASES = [
    # YouTube
    ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", YT, Kind.TRACK),
    ("https://youtube.com/watch?v=dQw4w9WgXcQ&list=PL123&index=2", YT, Kind.TRACK),
    ("https://m.youtube.com/watch?v=dQw4w9WgXcQ", YT, Kind.TRACK),
    ("https://youtu.be/dQw4w9WgXcQ?si=abc", YT, Kind.TRACK),
    ("youtu.be/dQw4w9WgXcQ", YT, Kind.TRACK),
    ("https://www.youtube.com/shorts/abcdefghijk", YT, Kind.TRACK),
    ("https://www.youtube.com/live/abcdefghijk", YT, Kind.TRACK),
    ("https://www.youtube.com/playlist?list=PL1234567890", YT, Kind.PLAYLIST),
    ("https://www.youtube.com/playlist?list=OLAK5uy_abc", YT, Kind.ALBUM),
    ("https://www.youtube.com/@SomeChannel", YT, Kind.PLAYLIST),
    ("https://www.youtube.com/channel/UC123/videos", YT, Kind.PLAYLIST),
    ("https://www.youtube.com/", YT, Kind.UNKNOWN),
    # YouTube Music
    ("https://music.youtube.com/watch?v=dQw4w9WgXcQ&si=x", YTM, Kind.TRACK),
    ("https://music.youtube.com/watch?v=dQw4w9WgXcQ&list=RDAMVM1", YTM, Kind.TRACK),
    ("https://music.youtube.com/playlist?list=PL1234567890", YTM, Kind.PLAYLIST),
    ("https://music.youtube.com/playlist?list=OLAK5uy_abcdef", YTM, Kind.ALBUM),
    ("https://music.youtube.com/browse/MPREb_abcdef", YTM, Kind.ALBUM),
    # Spotify
    ("https://open.spotify.com/track/4cOdK2wGLETKBW3PvgPWqT?si=1", SP, Kind.TRACK),
    ("https://open.spotify.com/intl-de/album/1DFixLWuPkv3KT3TnV35m3", SP, Kind.ALBUM),
    ("https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M", SP, Kind.PLAYLIST),
    ("spotify:track:4cOdK2wGLETKBW3PvgPWqT", SP, Kind.TRACK),
    ("https://open.spotify.com/artist/0OdUWJ0sBjDrqHygGUXeCF", SP, Kind.UNKNOWN),
    ("https://spotify.link/AbCdEf", SP, Kind.UNKNOWN),
    # TikTok
    ("https://www.tiktok.com/@user/video/7234567890123456789", TT, Kind.TRACK),
    ("https://vm.tiktok.com/ZMabcdef/", TT, Kind.TRACK),
    ("https://vt.tiktok.com/ZSabcdef/", TT, Kind.TRACK),
    ("https://www.tiktok.com/t/ZTabcdef/", TT, Kind.TRACK),
    ("https://www.tiktok.com/@user", TT, Kind.PLAYLIST),
    # SoundCloud
    ("https://soundcloud.com/artist/some-track", SC, Kind.TRACK),
    ("https://soundcloud.com/artist/some-track?in=artist/sets/x", SC, Kind.TRACK),
    ("https://m.soundcloud.com/artist/some-track", SC, Kind.TRACK),
    ("https://soundcloud.com/artist/sets/some-set", SC, Kind.PLAYLIST),
    ("https://soundcloud.com/artist", SC, Kind.PLAYLIST),
    ("https://soundcloud.com/artist/tracks", SC, Kind.PLAYLIST),
    ("https://on.soundcloud.com/AbCdE", SC, Kind.UNKNOWN),
    # Anything else goes to yt-dlp's generic handling
    ("https://vimeo.com/123456", Platform.GENERIC, Kind.UNKNOWN),
    ("https://notyoutube.com/watch?v=abc", Platform.GENERIC, Kind.UNKNOWN),
]


@pytest.mark.parametrize(("url", "platform", "kind"), CASES)
def test_detect(url, platform, kind):
    detected = detect(url)
    assert (detected.platform, detected.kind) == (platform, kind)


def test_normalize_adds_scheme_and_strips():
    assert normalize_url("  youtu.be/abc ") == "https://youtu.be/abc"


@pytest.mark.parametrize("bad", ["", "   ", "ftp://example.com/a.mp3", "https://"])
def test_normalize_rejects_garbage(bad):
    with pytest.raises(SpdError):
        normalize_url(bad)
