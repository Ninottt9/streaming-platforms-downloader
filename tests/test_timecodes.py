import pytest

from spd.core.timecodes import (
    TO_END,
    Segment,
    TimecodeError,
    parse_spec,
    parse_timestamp,
    resolve_segments,
    split_message,
    split_title,
)


@pytest.mark.parametrize(
    "text,expected",
    [
        ("0:00", 0),
        ("1:23", 83),
        ("01:02:03", 3723),
        ("1:02:03.5", 3723.5),
        ("90", 90),
        ("90s", 90),
        ("2m30s", 150),
        ("1h2m", 3720),
        ("1,5", 1.5),
    ],
)
def test_parse_timestamp(text, expected):
    assert parse_timestamp(text) == expected


@pytest.mark.parametrize("bad", ["", "1:75", "abc", "1:2:3:4"])
def test_parse_timestamp_rejects(bad):
    with pytest.raises(TimecodeError):
        parse_timestamp(bad)


def test_single_range():
    assert parse_spec("1:23-4:56") == [Segment(83, 296)]


@pytest.mark.parametrize(
    "text", ["1:23 - 4:56", "1:23–4:56", "1:23 to 4:56", "83-296", "1m23s-4m56s"]
)
def test_range_variants(text):
    assert parse_spec(text) == [Segment(83, 296)]


def test_range_with_title_either_side():
    assert parse_spec("1:00-2:00 Daft Punk - Veridis Quo") == [
        Segment(60, 120, "Daft Punk - Veridis Quo")
    ]
    assert parse_spec("Daft Punk - Veridis Quo 1:00-2:00") == [
        Segment(60, 120, "Daft Punk - Veridis Quo")
    ]
    assert parse_spec("Song (1:00-2:00)") == [Segment(60, 120, "Song")]


def test_open_ranges():
    assert parse_spec("1:23-") == [Segment(83, TO_END)]
    assert parse_spec("-0:30") == [Segment(0, 30)]


def test_several_ranges_on_one_line():
    assert parse_spec("0:10-0:20, 1:00-1:30; 2:00-2:05") == [
        Segment(10, 20),
        Segment(60, 90),
        Segment(120, 125),
    ]


def test_commas_inside_titles_are_kept():
    assert parse_spec("0:00 Earth, Wind & Fire - September") == [
        Segment(0, None, "Earth, Wind & Fire - September")
    ]


def test_tracklist_formats():
    text = """
    Tracklist:
    00:00 Intro
    [03:45] Artist - Song Two
    2. Third Song 7:30
    01:02:03 | Last One
    https://example.com/ignored?t=1:00
    """
    assert parse_spec(text) == [
        Segment(0, None, "Intro"),
        Segment(225, None, "Artist - Song Two"),
        Segment(450, None, "Third Song"),
        Segment(3723, None, "Last One"),
    ]


def test_tracklist_start_with_dash_title_is_not_open_range():
    assert parse_spec("0:00 - Intro") == [Segment(0, None, "Intro")]


def test_resolve_tracklist_to_next_start_and_end():
    segs = resolve_segments(parse_spec("0:00 A\n3:00 B\n5:00 C"), duration=400)
    assert [(s.start, s.end, s.title) for s in segs] == [
        (0, 180, "A"),
        (180, 300, "B"),
        (300, 400, "C"),
    ]


def test_resolve_mixed_and_clamps():
    segs = resolve_segments(parse_spec("1:00-2:00 X\n5:00 Y\n6:00-"), duration=500)
    assert [(s.start, s.end) for s in segs] == [(60, 120), (300, 360), (360, 500)]
    segs = resolve_segments([Segment(10, 9999)], duration=100)
    assert segs[0].end == 100


@pytest.mark.parametrize(
    "segs,duration",
    [
        ([], 100),
        ([Segment(200, None)], 100),
        ([Segment(50, 40)], 100),
        ([Segment(10, None)], None),
    ],
)
def test_resolve_errors(segs, duration):
    with pytest.raises(TimecodeError):
        resolve_segments(segs, duration)


def test_split_title():
    assert split_title("Artist - Song") == ("Artist", "Song")
    assert split_title("Just A Song") == (None, "Just A Song")
    assert split_title("Jay-Z") == (None, "Jay-Z")


def test_split_message():
    url, spec = split_message("https://youtu.be/abc?si=x\n0:00 A\n3:00 B")
    assert url == "https://youtu.be/abc?si=x"
    assert len(parse_spec(spec)) == 2
    url, spec = split_message("1:00-2:00 https://youtu.be/abc")
    assert url == "https://youtu.be/abc" and parse_spec(spec) == [Segment(60, 120)]
    url, spec = split_message("https://www.youtube.com/watch?v=abc&start=60&end=90")
    assert parse_spec(spec) == [Segment(60, 90)]
    url, spec = split_message("https://youtu.be/abc?t=60")
    assert spec == ""


def test_lenient_mode_skips_bad_timecodes():
    with pytest.raises(TimecodeError):
        parse_spec("0:00 A\n9:99 B")
    assert parse_spec("0:00 A\n9:99 B\n3:00 C", strict=False) == [
        Segment(0, None, "A"),
        Segment(180, None, "C"),
    ]
