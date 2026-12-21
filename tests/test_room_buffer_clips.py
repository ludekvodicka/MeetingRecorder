"""Tests for room buffer clip jobs, M4A cutting, sidecar creation, retention hold and UI chip."""

from __future__ import annotations

import json
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import av
import numpy as np
import pytest
from PyQt6.QtWidgets import QApplication

from audiorecorder.recordings.manager import Recording, RecordingManager, room_sidecar_path
from audiorecorder.roombuffer.clips import ClipQueue, ClipRequest, read_sidecar
from audiorecorder.roombuffer.protocol import SAMPLE_RATE
from audiorecorder.roombuffer.segments import SegmentWriter
from audiorecorder.roombuffer.service import RoomBufferService
from audiorecorder.roombuffer.storage import append_event, list_segments
from audiorecorder.ui.recording_list import RecordingItemWidget


def _sine(seconds: float, amplitude: float = 0.2) -> np.ndarray:
    count = int(round(seconds * SAMPLE_RATE))
    t = np.arange(count, dtype=np.float32) / SAMPLE_RATE
    return (amplitude * np.sin(2.0 * np.pi * 440.0 * t)).astype(np.float32)


def _silence(seconds: float) -> np.ndarray:
    return np.zeros(int(round(seconds * SAMPLE_RATE)), dtype=np.float32)


def _write_real_segment(
    folder: Path,
    start: datetime,
    samples: np.ndarray,
    *,
    max_seconds: float = 300.0,
) -> Path:
    writer = SegmentWriter(folder, bitrate=24000, max_seconds=max_seconds, clock=lambda: start)
    writer.write(samples)
    path = writer.close()
    assert path is not None
    return path


def _m4a_duration(path: Path) -> float:
    with av.open(str(path)) as container:
        if container.duration is not None and container.duration > 0:
            return float(container.duration) / 1_000_000.0
        stream = container.streams.audio[0]
        return float(stream.duration * stream.time_base)


def _wait_job(queue: ClipQueue, job_id: str, states: set[str], timeout: float = 10.0):
    app = QApplication.instance()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        job = queue.get(job_id)
        if job is not None and job.state in states and not queue.is_running():
            return job
        time.sleep(0.01)
    job = queue.get(job_id)
    raise AssertionError(f"Job {job_id} stayed in {job.state if job else None}")


def _make_service(buffer_folder: Path, now: datetime) -> RoomBufferService:
    return RoomBufferService(
        {"room_buffer_enabled": False, "room_buffer_hours": 72},
        buffer_folder,
        launcher=lambda argv: None,
        clock=lambda: now,
        save_config_cb=lambda _c: None,
        platform_name="win32",
    )


def test_clip_over_two_segments_creates_m4a_with_matching_duration_and_sidecar(tmp_path):
    buf = tmp_path / "buf"
    out = tmp_path / "out"
    t0 = datetime(2026, 12, 21, 10, 0, 0, tzinfo=UTC)
    t1 = t0 + timedelta(seconds=3)
    now = t0 + timedelta(seconds=6)
    _write_real_segment(buf, t0, _sine(3.0))
    _write_real_segment(buf, t1, _sine(3.0))

    svc = _make_service(buf, now)
    transcribed: list[str] = []
    saved: list[str] = []
    cfg = {"output_dir": str(out), "auto_transcribe": False}
    queue = ClipQueue(
        svc,
        cfg,
        queue_transcription=lambda p: (transcribed.append(p), None)[1],
        on_saved=saved.append,
        clock=lambda: now,
    )
    try:
        req = ClipRequest(start=t0 + timedelta(seconds=1), end=t0 + timedelta(seconds=5))
        job = queue.submit(req)
        done = _wait_job(queue, job.id, {"done"})

        assert done.recording is not None and done.recording.is_file()
        assert done.recording.parent.name.endswith("-Room")
        assert done.recording.name == f"{done.recording.parent.name}.m4a"
        assert _m4a_duration(done.recording) == pytest.approx(4.0, abs=0.25)
        assert transcribed == []
        assert saved == [str(done.recording)]

        sidecar = read_sidecar(done.recording)
        assert sidecar is not None
        assert sidecar["version"] == 1
        assert sidecar["requested"]["start"] == "2026-12-21T10:00:01Z"
        assert sidecar["requested"]["end"] == "2026-12-21T10:00:05Z"
        assert sidecar["actual"]["start"] == "2026-12-21T10:00:01Z"
        assert sidecar["actual"]["end"] == "2026-12-21T10:00:05Z"
        assert sidecar["snap"] == {"seconds": 0.0, "reason": "exact"}
        assert sidecar["gaps"] == []
        assert sidecar["offsets"] == [{"clip": 0.0, "utc": "2026-12-21T10:00:01Z"}]
        assert sidecar["linked_to"] is None
        assert sidecar["relation"] is None
    finally:
        queue.shutdown()
        svc.shutdown()


def test_clip_over_sleep_gap_inserts_1s_silence_and_records_gap_offset(tmp_path):
    buf = tmp_path / "buf"
    out = tmp_path / "out"
    t0 = datetime(2026, 12, 21, 10, 0, 0, tzinfo=UTC)
    t1 = t0 + timedelta(seconds=12)  # 10 s gap after 2 s segment
    now = t1 + timedelta(seconds=2)
    _write_real_segment(buf, t0, _sine(2.0))
    append_event(buf, "sleep", t1)
    _write_real_segment(buf, t1, _sine(2.0))

    svc = _make_service(buf, now)
    queue = ClipQueue(
        svc,
        {"output_dir": str(out), "auto_transcribe": False},
        queue_transcription=lambda _p: None,
        clock=lambda: now,
    )
    try:
        job = queue.submit(ClipRequest(start=t0, end=now))
        done = _wait_job(queue, job.id, {"done"})
        assert done.recording is not None
        # 2 s + 1 s join silence + 2 s = 5 s
        assert _m4a_duration(done.recording) == pytest.approx(5.0, abs=0.25)

        sidecar = read_sidecar(done.recording)
        assert sidecar is not None
        assert len(sidecar["gaps"]) == 1
        gap = sidecar["gaps"][0]
        assert gap["reason"] == "sleep"
        assert gap["clip_offset"] == pytest.approx(2.0, abs=0.05)
        assert len(sidecar["offsets"]) == 2
        assert sidecar["offsets"][0] == {"clip": 0.0, "utc": "2026-12-21T10:00:00Z"}
        assert sidecar["offsets"][1]["clip"] == pytest.approx(3.0, abs=0.05)
        assert sidecar["offsets"][1]["utc"] == "2026-12-21T10:00:12Z"
    finally:
        queue.shutdown()
        svc.shutdown()


def test_too_long_cap_refuses_before_writing_and_allow_long_proceeds(tmp_path):
    buf = tmp_path / "buf"
    out = tmp_path / "out"
    t0 = datetime(2026, 12, 21, 8, 0, 0, tzinfo=UTC)
    # Create a 200-minute range using a 1-minute cap? Even better: test cap=180m with 200m
    # using synthetic .levels for 200m and a real 2s ogg? No: use a 3-second real segment with
    # cap checked at 200m vs 180m by writing fast synthetic segments OR testing 180m cap directly.
    # Let's test exact 200m > 180m cap: for refusal, nothing is decoded or written!
    now = t0 + timedelta(minutes=200)
    # Two real 2s segments at start and end with 200m levels on a stub won't work for allow_long,
    # so for the refusal check we use a 200m stub with real .levels (200m = 120,000 bytes, ~1 ms),
    # and verify allow_long with a smaller cap (1 min) over a 2-minute real segment?
    # Actually: let's test BOTH 200m > 180m default cap refusal AND allow_long=True proceeding!
    from audiorecorder.roombuffer.storage import levels_path_for, segment_name

    buf.mkdir(parents=True)
    seg_path = buf / segment_name(t0)
    seg_path.write_bytes(b"OggS-not-decoded-when-refused")
    levels_path_for(seg_path).write_bytes(np.full(200 * 600, -20, dtype=np.int8).tobytes())

    svc = _make_service(buf, now)
    transcribed: list[str] = []
    cfg = {
        "output_dir": str(out),
        "room_buffer_max_transcribe_minutes": 180,
        "auto_transcribe": False,
    }
    queue = ClipQueue(
        svc,
        cfg,
        queue_transcription=lambda p: (transcribed.append(p), None)[1],
        clock=lambda: now,
    )
    try:
        refused = queue.submit(ClipRequest(start=t0, end=now, transcribe=True, allow_long=False))
        done = _wait_job(queue, refused.id, {"failed"})
        assert done.error_code == "too_long"
        assert not out.exists() or list(out.iterdir()) == []
        assert transcribed == []
    finally:
        queue.shutdown()
        svc.shutdown()

    # Now verify allow_long=True proceeds past the cap and writes + transcribes the clip.
    buf2 = tmp_path / "buf2"
    out2 = tmp_path / "out2"
    t_real = datetime(2026, 12, 21, 9, 0, 0, tzinfo=UTC)
    now2 = t_real + timedelta(seconds=70)
    _write_real_segment(buf2, t_real, _sine(70.0))
    svc2 = _make_service(buf2, now2)
    transcribed2: list[str] = []
    queue2 = ClipQueue(
        svc2,
        {
            "output_dir": str(out2),
            "room_buffer_max_transcribe_minutes": 1,
            "auto_transcribe": False,
        },
        queue_transcription=lambda p: (transcribed2.append(p), None)[1],
        clock=lambda: now2,
    )
    try:
        req_ok = ClipRequest(start=t_real, end=now2, transcribe=True, allow_long=True)
        job_ok = queue2.submit(req_ok)
        state = _wait_job(queue2, job_ok.id, {"transcribing"})
        assert state.recording is not None and state.recording.is_file()
        assert transcribed2 == [str(state.recording)]
        # Simulate ProcessingQueue completion forwarding back to ClipQueue (V5).
        md_path = str(state.recording.with_suffix(".md"))
        queue2.on_transcription_completed(str(state.recording), md_path)
        assert queue2.get(job_ok.id).state == "done"
    finally:
        queue2.shutdown()
        svc2.shutdown()


def test_silent_range_ends_no_speech_and_never_calls_transcription(tmp_path):
    buf = tmp_path / "buf"
    out = tmp_path / "out"
    t0 = datetime(2026, 12, 21, 10, 0, 0, tzinfo=UTC)
    now = t0 + timedelta(seconds=4)
    _write_real_segment(buf, t0, _silence(4.0))

    svc = _make_service(buf, now)
    transcribed: list[str] = []
    queue = ClipQueue(
        svc,
        {"output_dir": str(out), "auto_transcribe": True},
        queue_transcription=lambda p: (transcribed.append(p), None)[1],
        clock=lambda: now,
    )
    try:
        job = queue.submit(ClipRequest(start=t0, end=now, transcribe=True, origin="api"))
        done = _wait_job(queue, job.id, {"no_speech"})
        assert done.recording is not None and done.recording.is_file()
        assert transcribed == []
    finally:
        queue.shutdown()
        svc.shutdown()


def test_single_transcription_trigger_api_vs_menu(tmp_path):
    buf = tmp_path / "buf"
    out = tmp_path / "out"
    t0 = datetime(2026, 12, 21, 10, 0, 0, tzinfo=UTC)
    now = t0 + timedelta(seconds=3)
    _write_real_segment(buf, t0, _sine(3.0))

    svc = _make_service(buf, now)
    transcribed: list[str] = []
    queue = ClipQueue(
        svc,
        {"output_dir": str(out), "auto_transcribe": True},
        queue_transcription=lambda p: (transcribed.append(p), None)[1],
        clock=lambda: now,
    )
    try:
        # API clip with auto_transcribe=True and transcribe=False MUST NOT transcribe (D10).
        api_job = queue.submit(ClipRequest(start=t0, end=now, transcribe=False, origin="api"))
        done_api = _wait_job(queue, api_job.id, {"done"})
        assert done_api.recording is not None
        assert transcribed == []

        # Menu clip with auto_transcribe=True transcribes exactly once (D10).
        menu_job = queue.submit(ClipRequest(start=t0, end=now, transcribe=False, origin="menu"))
        done_menu = _wait_job(queue, menu_job.id, {"transcribing"})
        assert done_menu.recording is not None
        assert transcribed == [str(done_menu.recording)]

        # Processing failure transitions job to failed (V5).
        queue.on_transcription_failed(str(done_menu.recording), "API timeout")
        assert queue.get(menu_job.id).state == "failed"
        assert queue.get(menu_job.id).error_code == "transcribe_failed"
    finally:
        queue.shutdown()
        svc.shutdown()


def test_two_jobs_submitted_together_run_serially_with_distinct_folders(tmp_path):
    buf = tmp_path / "buf"
    out = tmp_path / "out"
    t0 = datetime(2026, 12, 21, 10, 0, 0, tzinfo=UTC)
    now = t0 + timedelta(seconds=3)
    _write_real_segment(buf, t0, _sine(3.0))

    svc = _make_service(buf, now)
    queue = ClipQueue(
        svc,
        {"output_dir": str(out), "auto_transcribe": False},
        queue_transcription=lambda _p: None,
        clock=lambda: now,
    )
    try:
        j1 = queue.submit(ClipRequest(start=t0, end=now))
        j2 = queue.submit(ClipRequest(start=t0, end=now))
        r1 = _wait_job(queue, j1.id, {"done"})
        r2 = _wait_job(queue, j2.id, {"done"})
        assert r1.recording is not None and r2.recording is not None
        assert r1.recording.parent != r2.recording.parent
        assert r1.recording.is_file() and r2.recording.is_file()
    finally:
        queue.shutdown()
        svc.shutdown()


def test_retention_during_running_clip_job_keeps_held_segments(tmp_path, monkeypatch):
    buf = tmp_path / "buf"
    out = tmp_path / "out"
    now = datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC)
    old_start = now - timedelta(hours=80)
    # Build service first so initial retention doesn't delete before we write the segment.
    svc = _make_service(buf, now)
    seg = _write_real_segment(buf, old_start, _sine(2.0))

    entered = threading.Event()
    release = threading.Event()
    from audiorecorder.roombuffer import clips as clips_mod

    real_encode = clips_mod.encode_blocks_to_m4a

    def slow_encode(blocks, rate, path, bitrate=64000):
        entered.set()
        release.wait(timeout=5.0)
        return real_encode(blocks, rate, path, bitrate=bitrate)

    monkeypatch.setattr(clips_mod, "encode_blocks_to_m4a", slow_encode)
    queue = ClipQueue(
        svc,
        {"output_dir": str(out), "auto_transcribe": False},
        queue_transcription=lambda _p: None,
        clock=lambda: now,
    )
    try:
        job = queue.submit(ClipRequest(start=old_start, end=old_start + timedelta(seconds=2)))
        assert entered.wait(timeout=5.0)
        # Retention tick runs while the clip job holds `seg`: must keep it!
        assert svc._retention_tick() == 0
        assert seg.exists()
        assert len(list_segments(buf)) == 1
        release.set()
        done = _wait_job(queue, job.id, {"done"})
        assert done.recording is not None and done.recording.is_file()
        # Once the job finishes and releases hold, retention deletes the expired segment.
        assert svc._retention_tick() == 1
        assert not seg.exists()
    finally:
        release.set()
        queue.shutdown()
        svc.shutdown()


def test_cut_failure_removes_empty_folder(tmp_path, monkeypatch):
    buf = tmp_path / "buf"
    out = tmp_path / "out"
    t0 = datetime(2026, 12, 21, 10, 0, 0, tzinfo=UTC)
    now = t0 + timedelta(seconds=2)
    _write_real_segment(buf, t0, _sine(2.0))

    from audiorecorder.roombuffer import clips as clips_mod

    def boom(*_args, **_kwargs):
        raise RuntimeError("disk write failed")

    monkeypatch.setattr(clips_mod, "encode_blocks_to_m4a", boom)
    svc = _make_service(buf, now)
    queue = ClipQueue(
        svc,
        {"output_dir": str(out), "auto_transcribe": False},
        queue_transcription=lambda _p: None,
        clock=lambda: now,
    )
    try:
        job = queue.submit(ClipRequest(start=t0, end=now))
        failed = _wait_job(queue, job.id, {"failed"})
        assert failed.error_code == "cut_failed"
        assert out.exists() and list(out.iterdir()) == []
    finally:
        queue.shutdown()
        svc.shutdown()


def test_clip_touching_now_rolls_active_segment_first(tmp_path):
    buf = tmp_path / "buf"
    out = tmp_path / "out"
    t0 = datetime(2026, 12, 21, 10, 0, 0, tzinfo=UTC)
    now = t0 + timedelta(seconds=3)
    _write_real_segment(buf, t0, _sine(3.0))

    svc = _make_service(buf, now)
    rolled: list[float] = []
    svc.roll = lambda timeout=2.0: (rolled.append(timeout), True)[1]
    queue = ClipQueue(
        svc,
        {"output_dir": str(out), "auto_transcribe": False},
        queue_transcription=lambda _p: None,
        clock=lambda: now,
    )
    try:
        job = queue.submit(ClipRequest(last=timedelta(seconds=3)))
        done = _wait_job(queue, job.id, {"done"})
        assert done.recording is not None
        assert rolled == [2.0]
    finally:
        queue.shutdown()
        svc.shutdown()


def test_recording_row_shows_accent_buffer_chip_for_room_clips(tmp_path):
    clip_dir = tmp_path / "2026-12-21 10-00-00 - Room"
    clip_dir.mkdir()
    audio = clip_dir / "2026-12-21 10-00-00 - Room.m4a"
    audio.write_bytes(b"audio")
    room_sidecar_path(audio).write_text(json.dumps({"version": 1}), encoding="utf-8")

    scanned = RecordingManager(str(tmp_path)).scan()
    assert len(scanned) == 1 and scanned[0].room is True

    row_room = RecordingItemWidget(scanned[0])
    assert row_room._buffer_chip is not None
    assert row_room._buffer_chip.text() == "BUFFER"
    assert row_room._buffer_chip.property("chip") == "accent"

    normal = Recording(
        path=str(tmp_path / "call.m4a"),
        name="call",
        date=datetime(2026, 12, 21, 10, 0, 0),
        duration_seconds=10.0,
        is_transcribed=False,
        transcript_path="",
        room=False,
    )
    row_normal = RecordingItemWidget(normal)
    assert row_normal._buffer_chip is None


def test_extend_and_after_create_linked_clips_without_altering_original(tmp_path):
    buf = tmp_path / "buf"
    out = tmp_path / "out"
    t0 = datetime(2026, 12, 21, 10, 0, 0, tzinfo=UTC)
    now = t0 + timedelta(seconds=9)
    # 9 s continuous speech: 0..3s (earlier), 3..6s (original), 6..9s (later).
    _write_real_segment(buf, t0, _sine(9.0))

    svc = _make_service(buf, now)
    transcribed: list[str] = []
    queue = ClipQueue(
        svc,
        {"output_dir": str(out), "auto_transcribe": False},
        queue_transcription=lambda p: (transcribed.append(p), None)[1],
        clock=lambda: now,
    )
    try:
        orig_job = queue.submit(
            ClipRequest(start=t0 + timedelta(seconds=3), end=t0 + timedelta(seconds=6))
        )
        orig = _wait_job(queue, orig_job.id, {"done"})
        assert orig.recording is not None
        orig_sidecar_bytes = room_sidecar_path(orig.recording).read_bytes()
        orig_id = orig.recording.relative_to(out).as_posix()

        from audiorecorder.roombuffer.clips import linked_clip_from_recording

        linked = linked_clip_from_recording(orig.recording, orig_id)
        assert linked is not None

        # Extend by 3s before original.
        ext_job = queue.submit(
            ClipRequest(
                extend=(orig_id, timedelta(seconds=3)),
                linked=linked,
                transcribe=True,
                origin="api",
            )
        )
        ext = _wait_job(queue, ext_job.id, {"transcribing"})
        assert ext.recording is not None
        assert ext.recording.parent.name.endswith("-Room-earlier")
        ext_sc = read_sidecar(ext.recording)
        assert ext_sc is not None
        assert ext_sc["actual"]["end"] == orig.sidecar["actual"]["start"]
        assert ext_sc["linked_to"] == orig_id
        assert ext_sc["relation"] == "earlier"
        # Only the new recording was sent to transcription.
        assert transcribed == [str(ext.recording)]
        queue.on_transcription_completed(str(ext.recording), str(ext.recording.with_suffix(".md")))
        assert queue.get(ext_job.id).state == "done"

        # After from original.actual_end to now.
        after_job = queue.submit(
            ClipRequest(after=orig_id, linked=linked, transcribe=False, origin="api")
        )
        after = _wait_job(queue, after_job.id, {"done"})
        assert after.recording is not None
        assert after.recording.parent.name.endswith("-Room-later")
        after_sc = read_sidecar(after.recording)
        assert after_sc is not None
        assert after_sc["actual"]["start"] == orig.sidecar["actual"]["end"]
        assert after_sc["actual"]["end"] == "2026-12-21T10:00:09Z"
        assert after_sc["linked_to"] == orig_id
        assert after_sc["relation"] == "later"

        # Original clip and sidecar stayed completely untouched.
        assert room_sidecar_path(orig.recording).read_bytes() == orig_sidecar_bytes
    finally:
        queue.shutdown()
        svc.shutdown()

