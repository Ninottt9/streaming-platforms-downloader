import pytest

from spd.core.cutting import CutError, CutMode, plan_download, segments_from_info
from spd.core.timecodes import Segment, resolve_segments

MB = 1024 * 1024
HOUR = 3600


def plan(spec_segments, duration=HOUR, size=60 * MB, mode=CutMode.AUTO):
    return plan_download(resolve_segments(spec_segments, duration), duration, size, mode)


def test_small_part_of_long_mix_uses_ranges():
    p = plan([Segment(600, 840)])
    assert p.mode == CutMode.RANGES
    assert p.coverage == pytest.approx(240 / HOUR)


def test_whole_tape_split_downloads_once():
    p = plan([Segment(i * 300, None) for i in range(12)])
    assert p.mode == CutMode.FULL


def test_small_file_downloads_once():
    p = plan([Segment(10, 20)], duration=240, size=4 * MB)
    assert p.mode == CutMode.FULL


def test_many_parts_with_noticeable_coverage_download_once():
    segs = [Segment(i * 240, i * 240 + 60) for i in range(15)]  # 15 min of 60
    assert plan(segs).mode == CutMode.FULL


def test_few_short_parts_use_ranges():
    segs = [Segment(i * 600, i * 600 + 60) for i in range(3)]
    assert plan(segs).mode == CutMode.RANGES


def test_overlaps_are_not_double_counted():
    p = plan([Segment(0, 1000), Segment(500, 1200)])
    assert p.coverage == pytest.approx(1200 / HOUR)


def test_unknown_duration_uses_ranges():
    p = plan_download([Segment(10, 20)], None, None)
    assert p.mode == CutMode.RANGES


def test_forced_mode():
    assert plan([Segment(0, None)], mode=CutMode.RANGES).mode == CutMode.RANGES


def test_segments_from_chapters():
    info = {"chapters": [{"start_time": 0, "end_time": 100, "title": "A"},
                         {"start_time": 100, "end_time": 200, "title": "B"}]}
    assert segments_from_info(info) == [Segment(0, 100, "A"), Segment(100, 200, "B")]


def test_segments_from_description_tracklist():
    info = {"description": "Great mix!\nTracklist\n0:00 A - One\n4:10 B - Two\nFollow me"}
    assert [s.title for s in segments_from_info(info)] == ["A - One", "B - Two"]


def test_no_chapters_no_tracklist():
    with pytest.raises(CutError):
        segments_from_info({"description": "nothing here at 1:00"})
