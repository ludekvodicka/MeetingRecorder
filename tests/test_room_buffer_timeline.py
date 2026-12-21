"""Tests for room buffer timeline, speech activity detection and range resolution."""

from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pytest

from audiorecorder.roombuffer.storage import (
    LEVEL_STEP_SECONDS,
    Segment,
    append_event,
    levels_path_for,
    segment_name,
)
from audiorecorder.roombuffer.timeline import (
    JOIN_SILENCE_SECONDS,
    LinkedClip,
    NoAudioInRange,
    activity,
    resolve,
)


def _make_segment(
    folder: Path,
    start: datetime,
    seconds: float,
    level_fn=None,
    default_db: int = -65,
) -> Segment:
    """Create a synthetic segment (.ogg stub + 100 ms .levels) for pure timeline tests."""
    start_utc = start.astimezone(UTC)
    path = folder / segment_name(start_utc)
    path.write_bytes(b"OggS-stub")
    steps = int(round(seconds / LEVEL_STEP_SECONDS))
    arr = np.full(steps, default_db, dtype=np.int8)
    if level_fn is not None:
        for i in range(steps):
            val = level_fn(start_utc + timedelta(seconds=i * LEVEL_STEP_SECONDS))
            if val is not None:
                arr[i] = max(-128, min(0, int(val)))
    levels = levels_path_for(path)
    levels.write_bytes(arr.tobytes())
    return Segment(
        path=path,
        start=start_utc,
        seconds=round(steps * LEVEL_STEP_SECONDS, 3),
        levels=levels,
    )


def _write_contiguous_segments(
    folder: Path,
    start: datetime,
    total_minutes: int,
    speech_windows: list[tuple[datetime, datetime]] = (),
    *,
    noise_db: int = -65,
    speech_db: int = -22,
    seg_minutes: int = 5,
) -> None:
    def level_at(t: datetime) -> int:
        for w_start, w_end in speech_windows:
            if w_start <= t < w_end:
                return speech_db
        return noise_db

    cursor = start.astimezone(UTC)
    remaining = total_minutes
    while remaining > 0:
        chunk = min(seg_minutes, remaining)
        _make_segment(folder, cursor, chunk * 60.0, level_fn=level_at, default_db=noise_db)
        cursor += timedelta(minutes=chunk)
        remaining -= chunk


def test_last_30m_snaps_to_end_of_8m_silence(tmp_path):
    now = datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC)
    start_buf = now - timedelta(minutes=45)
    speech_start = now - timedelta(minutes=22)
    _write_contiguous_segments(tmp_path, start_buf, 45, [(speech_start, now)])

    resolved = resolve(tmp_path, now=now, silence_minutes=3, last=timedelta(minutes=30))

    assert resolved.actual_start == speech_start
    assert resolved.actual_end == now
    assert resolved.snap_reason == "silence"
    assert resolved.snap_seconds == pytest.approx(8 * 60.0)
    assert resolved.has_speech is True
    assert resolved.truncated_at_oldest is False


def test_last_30m_with_60m_continuous_speech_keeps_requested_start(tmp_path):
    now = datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC)
    start_buf = now - timedelta(minutes=60)
    _write_contiguous_segments(tmp_path, start_buf, 60, [(start_buf, now)])

    resolved = resolve(tmp_path, now=now, silence_minutes=3, last=timedelta(minutes=30))

    assert resolved.actual_start == now - timedelta(minutes=30)
    assert resolved.actual_end == now
    assert resolved.snap_reason == "none"
    assert resolved.snap_seconds == 0.0
    assert resolved.has_speech is True


def test_2m_silence_does_not_snap_when_threshold_is_3m(tmp_path):
    now = datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC)
    start_buf = now - timedelta(minutes=60)
    # Speech all the way except a 2-minute silence from -24m to -22m.
    _write_contiguous_segments(
        tmp_path,
        start_buf,
        60,
        [
            (start_buf, now - timedelta(minutes=24)),
            (now - timedelta(minutes=22), now),
        ],
    )

    resolved = resolve(tmp_path, now=now, silence_minutes=3, last=timedelta(minutes=30))

    assert resolved.actual_start == now - timedelta(minutes=30)
    assert resolved.snap_reason == "none"
    assert resolved.snap_seconds == 0.0


def test_last_snaps_earlier_within_half_window_to_catch_conversation_start(tmp_path):
    now = datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC)
    start_buf = now - timedelta(minutes=60)
    speech_start = now - timedelta(minutes=37)
    _write_contiguous_segments(tmp_path, start_buf, 60, [(speech_start, now)])

    resolved = resolve(tmp_path, now=now, silence_minutes=3, last=timedelta(minutes=30))

    assert resolved.actual_start == speech_start
    assert resolved.snap_seconds == pytest.approx(-7 * 60.0)
    assert resolved.snap_reason == "silence"


def test_range_before_oldest_segment_truncates_and_marks_flag(tmp_path):
    now = datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC)
    oldest = now - timedelta(minutes=15)
    _write_contiguous_segments(tmp_path, oldest, 15, [(oldest, now)])

    resolved = resolve(tmp_path, now=now, silence_minutes=3, last=timedelta(minutes=40))

    assert resolved.truncated_at_oldest is True
    assert resolved.actual_start == oldest
    assert resolved.actual_end == now


def test_sleep_gap_inside_explicit_from_to_reports_reason_and_clip_offset(tmp_path):
    t0 = datetime(2026, 12, 21, 10, 0, 0, tzinfo=UTC)
    # 5 min audio, 10 min sleep gap, 5 min audio.
    _write_contiguous_segments(tmp_path, t0, 5, [(t0, t0 + timedelta(minutes=5))])
    gap_start = t0 + timedelta(minutes=5)
    gap_end = t0 + timedelta(minutes=15)
    append_event(tmp_path, "sleep", gap_end)
    _write_contiguous_segments(tmp_path, gap_end, 5, [(gap_end, gap_end + timedelta(minutes=5))])

    req_start = t0 + timedelta(minutes=1)
    req_end = gap_end + timedelta(minutes=4)
    resolved = resolve(
        tmp_path,
        now=gap_end + timedelta(minutes=10),
        silence_minutes=3,
        start=req_start,
        end=req_end,
    )

    # Explicit --from/--to stays exact (V6).
    assert resolved.actual_start == req_start
    assert resolved.actual_end == req_end
    assert resolved.snap_reason == "exact"
    assert len(resolved.gaps) == 1
    gap = resolved.gaps[0]
    assert gap.start == gap_start
    assert gap.end == gap_end
    assert gap.reason == "sleep"
    assert gap.clip_offset == pytest.approx(240.0)
    assert resolved.seconds == pytest.approx(240.0 + JOIN_SILENCE_SECONDS + 240.0)
    assert [(pt.clip, pt.utc) for pt in resolved.offsets] == [
        (0.0, req_start),
        (240.0 + JOIN_SILENCE_SECONDS, gap_end),
    ]


def test_gap_without_event_defaults_to_not_running(tmp_path):
    t0 = datetime(2026, 12, 21, 10, 0, 0, tzinfo=UTC)
    _write_contiguous_segments(tmp_path, t0, 5, [(t0, t0 + timedelta(minutes=5))])
    t1 = t0 + timedelta(minutes=12)
    _write_contiguous_segments(tmp_path, t1, 5, [(t1, t1 + timedelta(minutes=5))])

    report = activity(tmp_path, t0, t1 + timedelta(minutes=5))
    assert len(report.covered) == 2
    assert len(report.gaps) == 1
    assert report.gaps[0].reason == "not_running"
    assert report.gaps[0].start == t0 + timedelta(minutes=5)
    assert report.gaps[0].end == t1


def test_trailing_5m_silence_is_trimmed_on_last(tmp_path):
    now = datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC)
    start_buf = now - timedelta(minutes=30)
    speech_end = now - timedelta(minutes=5)
    _write_contiguous_segments(tmp_path, start_buf, 30, [(start_buf, speech_end)])

    resolved = resolve(tmp_path, now=now, silence_minutes=3, last=timedelta(minutes=30))

    assert resolved.actual_start == start_buf
    assert resolved.actual_end == speech_end
    assert resolved.has_speech is True


def test_extend_and_after_resolve_against_linked_clip(tmp_path):
    now = datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC)
    start_buf = now - timedelta(minutes=60)
    # Silence until -42m, speech -42m..-25m, silence -25m..-20m, speech -20m..now.
    _write_contiguous_segments(
        tmp_path,
        start_buf,
        60,
        [
            (now - timedelta(minutes=42), now - timedelta(minutes=25)),
            (now - timedelta(minutes=20), now),
        ],
    )
    ref = LinkedClip(
        recording_id="2026-12-21 11-40-00 - Room/2026-12-21 11-40-00 - Room.m4a",
        actual_start=now - timedelta(minutes=20),
        actual_end=now - timedelta(minutes=10),
    )

    # Extend by 15m snaps start to -42m and keeps actual_end == ref.actual_start (V6).
    extended = resolve(
        tmp_path,
        now=now,
        silence_minutes=3,
        extend=(ref, timedelta(minutes=15)),
    )
    assert extended.actual_start == now - timedelta(minutes=42)
    assert extended.actual_end == ref.actual_start
    assert extended.linked_to == ref.recording_id
    assert extended.relation == "earlier"

    # After stays anchored at ref.actual_end even if silence follows (V6).
    after_clip = resolve(tmp_path, now=now, silence_minutes=3, after=ref)
    assert after_clip.actual_start == ref.actual_end
    assert after_clip.actual_end == now
    assert after_clip.snap_reason == "anchored"
    assert after_clip.linked_to == ref.recording_id
    assert after_clip.relation == "later"


def test_october_dst_transition_resolves_by_utc_without_collision(tmp_path):
    # 2026-10-25 in Europe/Prague: 02:30+02:00 (00:30Z) and 02:30+01:00 (01:30Z) are 1 hour apart.
    cest = timezone(timedelta(hours=2))
    cet = timezone(timedelta(hours=1))
    before_fall_back = datetime(2026, 10, 25, 2, 30, 0, tzinfo=cest)
    after_fall_back = datetime(2026, 10, 25, 2, 30, 0, tzinfo=cet)

    end_window = after_fall_back.astimezone(UTC) + timedelta(minutes=30)
    _write_contiguous_segments(
        tmp_path,
        before_fall_back.astimezone(UTC),
        90,
        [(before_fall_back.astimezone(UTC), end_window)],
    )

    resolved = resolve(
        tmp_path,
        now=after_fall_back.astimezone(UTC) + timedelta(minutes=30),
        start=before_fall_back,
        end=after_fall_back,
    )
    assert resolved.seconds == pytest.approx(3600.0)
    assert resolved.actual_start == datetime(2026, 10, 25, 0, 30, 0, tzinfo=UTC)
    assert resolved.actual_end == datetime(2026, 10, 25, 1, 30, 0, tzinfo=UTC)


def test_empty_buffer_or_uncovered_range_raises_no_audio_in_range(tmp_path):
    now = datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC)
    with pytest.raises(NoAudioInRange):
        resolve(tmp_path, now=now, last=timedelta(minutes=10))

    _write_contiguous_segments(tmp_path, now - timedelta(minutes=10), 10)
    with pytest.raises(NoAudioInRange):
        resolve(
            tmp_path,
            now=now,
            start=now - timedelta(hours=2),
            end=now - timedelta(hours=1),
        )


def test_muted_mic_and_speech_merging_2s_window(tmp_path):
    now = datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC)
    t0 = now - timedelta(minutes=5)
    # Muted mic (-128 dBFS) produces zero speech blocks (V8 floor clamped at -55 dBFS).
    _make_segment(tmp_path, t0, 300.0, default_db=-128)
    report_muted = activity(tmp_path, t0, now)
    assert report_muted.threshold_dbfs == -55.0
    assert report_muted.speech == ()

    # Speech separated by 1.5s merges into one block; separated by 3.0s stays two blocks (V8).
    sub = tmp_path / "merge"
    sub.mkdir()
    _write_contiguous_segments(
        sub,
        t0,
        5,
        [
            (t0 + timedelta(seconds=10), t0 + timedelta(seconds=20)),
            (t0 + timedelta(seconds=21.5), t0 + timedelta(seconds=30)),
            (t0 + timedelta(seconds=33.0), t0 + timedelta(seconds=40)),
        ],
    )
    report = activity(sub, t0, now)
    assert len(report.speech) == 2
    assert report.speech[0].start == t0 + timedelta(seconds=10)
    assert report.speech[0].end == t0 + timedelta(seconds=30)
    assert report.speech[1].start == t0 + timedelta(seconds=33)
    assert report.speech[1].end == t0 + timedelta(seconds=40)


def test_gap_ge_silence_counts_as_snap_boundary(tmp_path):
    now = datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC)
    t0 = now - timedelta(minutes=45)
    # 15m continuous speech, 5m sleep gap (-30m..-25m), 25m continuous speech (-25m..now).
    _write_contiguous_segments(tmp_path, t0, 15, [(t0, t0 + timedelta(minutes=15))])
    gap_end = now - timedelta(minutes=25)
    append_event(tmp_path, "sleep", gap_end)
    _write_contiguous_segments(tmp_path, gap_end, 25, [(gap_end, now)])

    resolved = resolve(tmp_path, now=now, silence_minutes=3, last=timedelta(minutes=30))
    assert resolved.actual_start == gap_end
    assert resolved.snap_reason == "gap"
    assert resolved.gaps == ()
