"""End-to-end: real yt-dlp + ffmpeg against a local HTTP server with byte-range
support, measuring how many bytes each strategy actually downloads."""

import json
import re
import shutil
import subprocess
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from spd.core.cutting import CutMode, cut

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg required")

LENGTH = 600  # 10 minutes


@pytest.fixture(scope="module")
def media(tmp_path_factory):
    d = tmp_path_factory.mktemp("media")
    path = d / "mix.m4a"
    # A different tone every minute, so cut positions can be checked by pitch.
    expr = "sin(2*PI*(200+100*floor(t/60))*t)"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"aevalsrc={expr}:s=44100:d={LENGTH}",
                    "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(path)], check=True)
    return path


@pytest.fixture(scope="module")
def server(media):
    data = media.read_bytes()
    served = {"bytes": 0}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_HEAD(self):
            self.send_response(200)
            self.send_header("Content-Type", "audio/mp4")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()

        def do_GET(self):
            m = re.match(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
            start, end = 0, len(data) - 1
            if m:
                start = int(m[1]) if m[1] else 0
                end = int(m[2]) if m[2] else end
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
            else:
                self.send_response(200)
            body = data[start:end + 1]
            self.send_header("Content-Type", "audio/mp4")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            # Small send buffer + light throttling so the count reflects what the
            # client actually read, not what piled up in localhost socket buffers.
            self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 32768)
            try:
                for i in range(0, len(body), 16384):
                    self.wfile.write(body[i:i + 16384])
                    served["bytes"] += len(body[i:i + 16384])
                    time.sleep(0.0005)
            except (BrokenPipeError, ConnectionResetError):
                pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_port}/mix.m4a", served, len(data)
    httpd.shutdown()


@pytest.fixture(autouse=True)
def no_proxy(monkeypatch):
    for var in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"):
        monkeypatch.delenv(var, raising=False)


def probe(path: Path) -> dict:
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration:format_tags",
                          "-show_entries", "stream=codec_name,codec_type", "-of", "json", str(path)],
                         capture_output=True, text=True, check=True).stdout
    return json.loads(out)


def pitch(path: Path) -> float:
    """Rough dominant frequency via zero crossings over the first 2 s."""
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-t", "2", "-ac", "1", "-ar", "8000",
                          "-f", "s16le", "-"], capture_output=True, check=True).stdout
    samples = [int.from_bytes(raw[i:i + 2], "little", signed=True) for i in range(0, len(raw), 2)]
    crossings = sum(1 for a, b in zip(samples, samples[1:]) if (a < 0) != (b < 0))
    return crossings / 2 / (len(samples) / 8000)


def run(url, spec, tmp_path, **kw):
    return cut(url, spec, out_dir=tmp_path, ydl_opts={"proxy": ""}, **kw)


def test_ranges_downloads_only_the_parts(server, tmp_path):
    url, served, total = server
    served["bytes"] = 0
    res = run(url, "1:00-1:30 Artist One - First\n5:00-5:20 Second", tmp_path, mode=CutMode.RANGES)
    assert res.plan.mode == CutMode.RANGES
    assert [t.path.name for t in res.tracks] == ["01. Artist One - First.m4a", "02. Second.m4a"]
    d1 = float(probe(res.tracks[0].path)["format"]["duration"])
    d2 = float(probe(res.tracks[1].path)["format"]["duration"])
    assert d1 == pytest.approx(30, abs=0.5) and d2 == pytest.approx(20, abs=0.5)
    assert pitch(res.tracks[0].path) == pytest.approx(300, rel=0.05)  # minute 1 -> 300 Hz
    assert pitch(res.tracks[1].path) == pytest.approx(700, rel=0.05)  # minute 5 -> 700 Hz
    tags = probe(res.tracks[0].path)["format"]["tags"]
    assert tags["title"] == "First" and tags["artist"] == "Artist One" and tags["track"].startswith("1")
    # 50 s of 600 s requested: far less than the whole file must be transferred.
    assert served["bytes"] < total * 0.35, (served["bytes"], total)


def test_full_mode_splits_whole_tape(server, tmp_path):
    url, served, total = server
    served["bytes"] = 0
    spec = "0:00-2:00 A\n2:00-6:00 B\n6:00-10:00 C"
    res = run(url, spec, tmp_path, mode=CutMode.FULL)
    assert len(res.tracks) == 3
    durations = [float(probe(t.path)["format"]["duration"]) for t in res.tracks]
    assert durations == pytest.approx([120, 240, 240], abs=0.5)
    assert pitch(res.tracks[2].path) == pytest.approx(800, rel=0.05)
    assert served["bytes"] == pytest.approx(total, rel=0.05)  # fetched once


def test_mp3_output(server, tmp_path):
    url, _, _ = server
    res = run(url, "0:10-0:20 X - Y", tmp_path, fmt="mp3", mode=CutMode.FULL)
    info = probe(res.tracks[0].path)
    assert res.tracks[0].path.suffix == ".mp3"
    assert info["format"]["tags"]["artist"] == "X"
    assert float(info["format"]["duration"]) == pytest.approx(10, abs=0.3)


def probed(url):
    from spd.core.cutting import probe
    m = probe(url, ydl_opts={"proxy": ""})
    m.raw["duration"] = LENGTH  # direct file links carry no duration; a real site would
    return m


def test_probe_and_whole_file(server, tmp_path):
    url, served, total = server
    m = probed(url)
    assert not m.is_playlist and m.title == "mix"
    served["bytes"] = 0
    res = run(url, "0:00-", tmp_path, info=m.raw)
    assert [t.path.name for t in res.tracks] == ["mix.m4a"]
    assert float(probe(res.tracks[0].path)["format"]["duration"]) == pytest.approx(LENGTH, abs=0.5)
    assert res.plan.mode == CutMode.FULL


def test_track_numbers_and_thumbnail_flag(server, tmp_path):
    url, _, _ = server
    from spd.core.timecodes import Segment
    res = run(url, [Segment(120, 130, "Third")], tmp_path, info=probed(url).raw,
              track_numbers=[3], track_total=12, thumbnail=True)
    assert res.tracks[0].path.name == "03. Third.m4a"
    assert probe(res.tracks[0].path)["format"]["tags"]["track"] == "3/12"
    assert res.thumbnail is None  # the test server has no thumbnail


@pytest.mark.parametrize("stage", ["download", "cut"])
def test_cancel(server, tmp_path, stage):
    from spd.core.cutting import Cancelled
    url, _, _ = server

    def progress(p):
        if p.stage == stage and (stage == "cut" or p.fraction):
            raise Cancelled()

    with pytest.raises(Cancelled):
        run(url, "0:00-5:00", tmp_path, info=probed(url).raw, mode=CutMode.FULL, progress=progress)
    assert not list(tmp_path.glob("*.m4a"))


def test_whole_file_when_length_is_unknown(server, tmp_path):
    url, _, _ = server
    res = run(url, "0:00-", tmp_path)  # direct link: yt-dlp reports no duration
    assert [t.path.name for t in res.tracks] == ["mix.m4a"]
    assert res.tracks[0].end == pytest.approx(LENGTH, abs=0.5)
