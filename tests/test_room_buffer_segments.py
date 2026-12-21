"""Tests for room buffer storage and Ogg/Opus segment writer."""

import struct
from datetime import UTC, datetime, timedelta
from pathlib import Path

import av
import numpy as np

from audiorecorder.roombuffer import storage
from audiorecorder.roombuffer.segments import SAMPLE_RATE, SegmentWriter, dbfs_byte


def _decode_samples(path: Path) -> tuple[int, int]:
    with av.open(str(path)) as container:
        stream = container.streams.audio[0]
        rate = stream.codec_context.rate
        total = sum(frame.samples for frame in container.decode(audio=0))
        return total, rate


def _sine(seconds: float, rate: int = SAMPLE_RATE, amplitude: float = 0.25) -> np.ndarray:
    count = int(round(seconds * rate))
    t = np.arange(count, dtype=np.float32) / rate
    return (amplitude * np.sin(2.0 * np.pi * 440.0 * t)).astype(np.float32)


def test_buffer_dir_uses_appauthor_false_and_env_override(monkeypatch, tmp_path):
    monkeypatch.delenv(storage.BUFFER_DIR_ENV, raising=False)
    default_dir = storage.buffer_dir()
    assert default_dir.name == "room-buffer"
    assert default_dir.parent.name == "AudioRecorder"
    # Never doubled as AudioRecorder/AudioRecorder on Windows (V1).
    assert default_dir.parent.parent.name != "AudioRecorder"

    override = tmp_path / "isolated-buffer"
    monkeypatch.setenv(storage.BUFFER_DIR_ENV, str(override))
    assert storage.buffer_dir() == override


def test_301s_sine_splits_into_two_utc_segments_with_matching_levels(tmp_path):
    start = datetime(2026, 12, 21, 13, 5, 0, tzinfo=UTC)
    now = [start]
    writer = SegmentWriter(tmp_path, bitrate=24000, max_seconds=300.0, clock=lambda: now[0])

    one_sec = _sine(1.0)
    closed_paths = []
    for _ in range(301):
        closed = writer.write(one_sec)
        if closed is not None:
            closed_paths.append(closed)
        now[0] = now[0] + timedelta(seconds=1)
    tail = writer.close()
    if tail is not None:
        closed_paths.append(tail)

    assert len(closed_paths) == 2
    assert closed_paths[0].name == "room-20261221T130500Z.ogg"
    assert closed_paths[1].name == "room-20261221T131000Z.ogg"

    samples_0, rate_0 = _decode_samples(closed_paths[0])
    samples_1, rate_1 = _decode_samples(closed_paths[1])
    assert rate_0 == SAMPLE_RATE
    assert rate_1 == SAMPLE_RATE
    assert samples_0 == 300 * SAMPLE_RATE
    assert samples_1 == 1 * SAMPLE_RATE

    levels_0 = storage.levels_path_for(closed_paths[0]).read_bytes()
    levels_1 = storage.levels_path_for(closed_paths[1]).read_bytes()
    assert len(levels_0) == 3000
    assert len(levels_1) == 10
    values_0 = struct.unpack(f"{len(levels_0)}b", levels_0)
    assert all(-25 <= val <= -10 for val in values_0)

    listed = storage.list_segments(tmp_path)
    assert [seg.path for seg in listed] == closed_paths
    assert listed[0].seconds == 300.0
    assert listed[1].seconds == 1.0


def test_same_second_roll_does_not_overwrite_existing_segment(tmp_path):
    fixed = datetime(2026, 12, 21, 14, 0, 0, tzinfo=UTC)
    writer = SegmentWriter(tmp_path, clock=lambda: fixed)
    writer.write(_sine(0.5))
    first = writer.roll()
    writer.write(_sine(0.5))
    second = writer.close()
    assert first is not None and second is not None
    assert first != second
    assert first.name == "room-20261221T140000Z.ogg"
    assert second.name == "room-20261221T140001Z.ogg"
    assert first.exists() and second.exists()


def test_truncated_ogg_without_last_page_still_decodes(tmp_path):
    start = datetime(2026, 12, 21, 15, 0, 0, tzinfo=UTC)
    writer = SegmentWriter(tmp_path, clock=lambda: start)
    writer.write(_sine(4.0))
    path = writer.close()
    assert path is not None

    raw = path.read_bytes()
    # Drop the tail so the last Ogg page is missing, simulating a sudden crash.
    truncated = tmp_path / "truncated.ogg"
    truncated.write_bytes(raw[:-250])

    samples, rate = _decode_samples(truncated)
    assert rate == SAMPLE_RATE
    assert samples > SAMPLE_RATE


def test_storage_retention_and_events(tmp_path):
    t0 = datetime(2026, 12, 20, 10, 0, 0, tzinfo=UTC)
    t1 = datetime(2026, 12, 21, 10, 0, 0, tzinfo=UTC)
    w = SegmentWriter(tmp_path, clock=lambda: t0)
    w.write(_sine(1.0))
    old_path = w.close()
    w2 = SegmentWriter(tmp_path, clock=lambda: t1)
    w2.write(_sine(1.0))
    new_path = w2.close()
    assert old_path is not None and new_path is not None

    # Pinned old segment survives retention.
    cutoff = datetime(2026, 12, 21, 0, 0, 0, tzinfo=UTC)
    assert storage.delete_older_than(tmp_path, cutoff, keep={old_path}) == 0
    assert old_path.exists()

    # Unpinned old segment is deleted along with its .levels file.
    assert storage.delete_older_than(tmp_path, cutoff) == 1
    assert not old_path.exists()
    assert not storage.levels_path_for(old_path).exists()
    assert new_path.exists()

    storage.append_event(tmp_path, "sleep", t1)
    events = storage.read_events(tmp_path)
    assert len(events) == 1
    assert events[0]["reason"] == "sleep"
    assert events[0]["at"] == t1

    assert storage.delete_all(tmp_path) == 1
    assert not (tmp_path / storage.EVENTS_FILENAME).exists()


def test_dbfs_byte_clamps_to_signed_int8():
    assert dbfs_byte(np.zeros(4800, dtype=np.float32)) == -128
    assert dbfs_byte(np.ones(4800, dtype=np.float32) * 2.0) == 0
