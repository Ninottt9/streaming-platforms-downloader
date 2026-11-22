from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from yt_dlp.utils import DownloadError

from spd.core.downloader import YtDlpDownloader, clean_error, plan_format
from spd.core.models import AudioFormat, SpdError

# --- format selection -------------------------------------------------------


def test_m4a_prefers_native_aac_then_mp3_then_anything():
    selector = plan_format(AudioFormat.M4A).selector.split("/")
    assert selector[0] == "bestaudio[ext=m4a]"
    assert selector.index("bestaudio[ext=mp3]") > selector.index("bestaudio[acodec=aac]")
    assert selector[-2:] == ["bestaudio", "best"]


def test_m4a_never_reencodes_on_cli_but_does_for_bot():
    assert plan_format(AudioFormat.M4A, transcode=False).codec == "best"
    assert plan_format(AudioFormat.M4A, transcode=True).codec == "m4a"


@pytest.mark.parametrize(
    ("fmt", "codec", "first"),
    [
        (AudioFormat.MP3, "mp3", "bestaudio[ext=mp3]"),
        (AudioFormat.OPUS, "opus", "bestaudio[acodec=opus]"),
        (AudioFormat.BEST, "best", "bestaudio"),
    ],
)
def test_other_formats(fmt, codec, first):
    plan = plan_format(fmt)
    assert plan.codec == codec
    assert plan.selector.split("/")[0] == first
    assert plan.selector.endswith("/best")


def test_real_ytdlp_accepts_every_selector():
    import yt_dlp

    with yt_dlp.YoutubeDL({"quiet": True}) as ydl:
        for fmt in AudioFormat:
            ydl.build_format_selector(plan_format(fmt).selector)


def test_selector_picks_native_m4a_over_higher_bitrate_opus():
    import yt_dlp

    formats = [
        {
            "format_id": "251",
            "ext": "webm",
            "acodec": "opus",
            "vcodec": "none",
            "abr": 160,
            "url": "https://example.com/f",
            "protocol": "https",
        },
        {
            "format_id": "140",
            "ext": "m4a",
            "acodec": "mp4a.40.2",
            "vcodec": "none",
            "abr": 129,
            "url": "https://example.com/f",
            "protocol": "https",
        },
        {
            "format_id": "18",
            "ext": "mp4",
            "acodec": "mp4a.40.2",
            "vcodec": "avc1",
            "abr": 96,
            "height": 360,
            "url": "https://example.com/f",
            "protocol": "https",
        },
    ]

    def pick(fmt: AudioFormat) -> str:
        with yt_dlp.YoutubeDL({"quiet": True, "format": plan_format(fmt).selector}) as ydl:
            info = ydl.process_ie_result(
                {"id": "a", "title": "t", "formats": [dict(f) for f in formats]}, download=False
            )
            return info["format_id"]

    assert pick(AudioFormat.M4A) == "140"
    assert pick(AudioFormat.OPUS) == "251"
    assert pick(AudioFormat.BEST) == "251"


# --- options ----------------------------------------------------------------


def test_download_options_carry_cookies_proxy_and_postprocessor(tmp_path):
    dl = YtDlpDownloader(cookies_file=Path("cookies.txt"), proxy="socks5://localhost:1080")
    opts = dl.download_options(plan_format(AudioFormat.MP3), tmp_path, noplaylist=True)
    assert opts["cookiefile"] == "cookies.txt"
    assert opts["proxy"] == "socks5://localhost:1080"
    assert opts["noplaylist"] is True
    assert opts["paths"] == {"home": str(tmp_path)}
    assert opts["postprocessors"] == [
        {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"}
    ]


def test_options_omit_cookies_and_proxy_when_unset(tmp_path):
    opts = YtDlpDownloader().download_options(
        plan_format(AudioFormat.M4A), tmp_path, noplaylist=False
    )
    assert "cookiefile" not in opts and "proxy" not in opts
    assert opts["postprocessors"] == [{"key": "FFmpegExtractAudio", "preferredcodec": "best"}]


def test_hooks_forward_progress(tmp_path):
    seen, post = [], []
    opts = YtDlpDownloader().download_options(
        plan_format(AudioFormat.M4A),
        tmp_path,
        noplaylist=True,
        on_bytes=lambda done, total: seen.append((done, total)),
        on_postprocess=lambda: post.append(1),
    )
    hook = opts["progress_hooks"][0]
    hook({"status": "downloading", "downloaded_bytes": 10, "total_bytes": 100})
    hook({"status": "downloading", "downloaded_bytes": 20, "total_bytes_estimate": 90.5})
    hook({"status": "finished"})
    assert seen == [(10, 100), (20, 90)]
    opts["postprocessor_hooks"][0]({"status": "started"})
    opts["postprocessor_hooks"][0]({"status": "finished"})
    assert post == [1]


# --- yt-dlp calls (mocked) --------------------------------------------------


def _mock_ydl(**methods):
    ydl = MagicMock()
    ydl.__enter__.return_value = ydl
    for name, value in methods.items():
        setattr(ydl, name, value)
    return ydl


def test_probe_single_item():
    ydl = _mock_ydl(extract_info=MagicMock(return_value={"id": "a", "title": "A"}))
    with patch("spd.core.downloader.yt_dlp.YoutubeDL", return_value=ydl) as cls:
        probe = YtDlpDownloader().probe("https://x/a", noplaylist=True)
    assert probe.entries is None and probe.info["id"] == "a"
    assert cls.call_args.args[0]["noplaylist"] is True
    ydl.extract_info.assert_called_once_with("https://x/a", download=False, process=False)


def test_probe_follows_short_links():
    ydl = _mock_ydl(
        extract_info=MagicMock(
            side_effect=[
                {"_type": "url", "url": "https://x/full", "ie_key": "TikTok"},
                {"id": "v", "title": "V"},
            ]
        )
    )
    with patch("spd.core.downloader.yt_dlp.YoutubeDL", return_value=ydl):
        probe = YtDlpDownloader().probe("https://vm.x/s", noplaylist=True)
    assert probe.info["id"] == "v"
    assert ydl.extract_info.call_args_list[1].kwargs["ie_key"] == "TikTok"


def test_probe_playlist_is_capped_and_skips_empty_entries():
    entries = (e for e in [{"id": "1"}, None, {"id": "2"}, {"id": "3"}])
    info = {"_type": "playlist", "title": "P", "entries": entries, "playlist_count": 3}
    ydl = _mock_ydl(extract_info=MagicMock(return_value=info))
    with patch("spd.core.downloader.yt_dlp.YoutubeDL", return_value=ydl):
        probe = YtDlpDownloader().probe("https://x/p", noplaylist=False, max_items=2)
    assert [e["id"] for e in probe.entries] == ["1", "2"]
    assert probe.reported_count == 3


def test_probe_wraps_ytdlp_errors():
    ydl = _mock_ydl(
        extract_info=MagicMock(side_effect=DownloadError("ERROR: [youtube] a: Video unavailable"))
    )
    with patch("spd.core.downloader.yt_dlp.YoutubeDL", return_value=ydl):
        with pytest.raises(SpdError, match=r"^\[youtube\] a: Video unavailable$"):
            YtDlpDownloader().probe("https://x/a", noplaylist=True)


def test_fetch_returns_final_file(tmp_path):
    final = tmp_path / "a.m4a"
    final.write_bytes(b"x")
    info = {"id": "a", "requested_downloads": [{"filepath": str(final)}]}
    ydl = _mock_ydl(process_ie_result=MagicMock(return_value=info))
    with patch("spd.core.downloader.yt_dlp.YoutubeDL", return_value=ydl):
        out = YtDlpDownloader().fetch({"id": "a"}, plan_format(AudioFormat.M4A), tmp_path)
    assert out == [(info, final)]
    assert ydl.process_ie_result.call_args.kwargs == {"download": True}


def test_fetch_fails_when_file_missing(tmp_path):
    info = {"id": "a", "requested_downloads": [{"filepath": str(tmp_path / "gone.m4a")}]}
    ydl = _mock_ydl(process_ie_result=MagicMock(return_value=info))
    with patch("spd.core.downloader.yt_dlp.YoutubeDL", return_value=ydl):
        with pytest.raises(SpdError):
            YtDlpDownloader().fetch({"id": "a"}, plan_format(AudioFormat.M4A), tmp_path)


def test_clean_error_strips_colors_and_prefix():
    assert clean_error(Exception("\x1b[0;31mERROR:\x1b[0m boom")) == "boom"


def test_fetch_retries_a_403_with_a_fresh_extraction(tmp_path, monkeypatch):
    monkeypatch.setattr("spd.core.downloader.RETRY_DELAY", 0)
    final = tmp_path / "a.m4a"
    final.write_bytes(b"x")
    info = {"id": "a", "requested_downloads": [{"filepath": str(final)}]}
    process = MagicMock(side_effect=[DownloadError("ERROR: HTTP Error 403: Forbidden"), info])
    ydl = _mock_ydl(process_ie_result=process)
    with patch("spd.core.downloader.yt_dlp.YoutubeDL", return_value=ydl):
        out = YtDlpDownloader().fetch({"id": "a"}, plan_format(AudioFormat.M4A), tmp_path)
    assert out == [(info, final)] and process.call_count == 2


def test_fetch_gives_up_on_a_persistent_403_with_a_hint(tmp_path, monkeypatch):
    monkeypatch.setattr("spd.core.downloader.RETRY_DELAY", 0)
    process = MagicMock(side_effect=DownloadError("ERROR: HTTP Error 403: Forbidden"))
    ydl = _mock_ydl(process_ie_result=process)
    with patch("spd.core.downloader.yt_dlp.YoutubeDL", return_value=ydl):
        with pytest.raises(SpdError, match="YTDLP_COOKIES_FILE"):
            YtDlpDownloader().fetch({"id": "a"}, plan_format(AudioFormat.M4A), tmp_path)
    assert process.call_count == 3


def test_bot_check_error_is_explained():
    raw = "ERROR: [youtube] abc: Sign in to confirm you’re not a bot. Use --cookies-from-browser"
    message = clean_error(Exception(raw))
    assert "refusing downloads from this server" in message and "cookies" in message
    assert "--cookies-from-browser" not in message


def test_pot_provider_is_passed_to_the_plugin(tmp_path):
    plain = YtDlpDownloader().base_options()
    assert "extractor_args" not in plain
    opts = YtDlpDownloader(pot_provider_url="http://pot:4416/").base_options()
    assert opts["extractor_args"] == {"youtubepot-bgutilhttp": {"base_url": ["http://pot:4416"]}}
