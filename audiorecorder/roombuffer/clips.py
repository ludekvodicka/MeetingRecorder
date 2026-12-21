"""Serial clip job queue: cut room buffer segments into library recordings with sidecars."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import threading
import uuid
from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

import av
import numpy as np
from PyQt6.QtCore import QObject, Qt, pyqtSignal, pyqtSlot

from audiorecorder.audio.encoder import encode_blocks_to_m4a
from audiorecorder.config import DEFAULTS
from audiorecorder.recordings.manager import (
    new_recording_path,
    remove_empty_folder,
    room_sidecar_path,
)
from audiorecorder.roombuffer.protocol import SAMPLE_RATE, format_utc, parse_utc, utc_now
from audiorecorder.roombuffer.timeline import (
    JOIN_SILENCE_SECONDS,
    LinkedClip,
    NoAudioInRange,
    ResolvedClip,
    SegmentSlice,
    resolve,
)
from audiorecorder.transcription.jobs import atomic_write

log = logging.getLogger(__name__)

CLIP_BITRATE = 64000
ROLL_TOUCH_NOW_SECONDS = 30.0
SIDECAR_VERSION = 1


@dataclass(frozen=True)
class ClipRequest:
    last: timedelta | None = None
    start: datetime | None = None
    end: datetime | None = None
    extend: tuple[str, timedelta] | None = None
    after: str | None = None
    transcribe: bool = False
    allow_long: bool = False
    origin: str = "api"
    linked: LinkedClip | None = None


@dataclass
class ClipJob:
    id: str
    state: str  # "queued" | "cutting" | "transcribing" | "done" | "no_speech" | "failed"
    request: ClipRequest
    recording: Path | None = None
    error: str = ""
    error_code: str = ""
    sidecar: dict | None = None


def _norm_path(path: Path | str) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def title_for_request(request: ClipRequest) -> str:
    if request.extend is not None:
        return "Room earlier"
    if request.after is not None:
        return "Room later"
    if request.last is not None or request.start is not None:
        return "Room"
    raise ValueError("ClipRequest has no range selector")


def read_sidecar(recording_path: Path | str) -> dict | None:
    """Read and validate a recording's .room.json sidecar, or None if absent/unreadable."""
    path = room_sidecar_path(recording_path)
    if not path.is_file():
        return None
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(parsed, dict) or parsed.get("version") != SIDECAR_VERSION:
        return None
    return parsed


def linked_clip_from_recording(
    recording_path: Path | str,
    recording_id: str,
) -> LinkedClip | None:
    """Build a LinkedClip from an existing recording's .room.json sidecar, or None."""
    sidecar = read_sidecar(recording_path)
    if sidecar is None:
        return None
    actual = sidecar.get("actual")
    if not isinstance(actual, dict):
        return None
    start_raw = actual.get("start")
    end_raw = actual.get("end")
    if not isinstance(start_raw, str) or not isinstance(end_raw, str):
        return None
    try:
        return LinkedClip(
            recording_id=recording_id,
            actual_start=parse_utc(start_raw),
            actual_end=parse_utc(end_raw),
        )
    except ValueError:
        return None


def build_sidecar(
    resolved: ResolvedClip,
    *,
    mic: str,
    gap_offsets: list[float] | None = None,
    slice_starts: list[float] | None = None,
) -> dict:
    """Serialize resolved clip metadata for <recording>.room.json."""
    gaps_list = []
    for index, gap in enumerate(resolved.gaps):
        offset = gap_offsets[index] if gap_offsets and index < len(gap_offsets) else gap.clip_offset
        gaps_list.append(
            {
                "start": format_utc(gap.start),
                "end": format_utc(gap.end),
                "reason": gap.reason,
                "clip_offset": round(float(offset or 0.0), 3),
            }
        )

    offsets_list = []
    if slice_starts and len(slice_starts) == len(resolved.offsets):
        for offset_sec, point in zip(slice_starts, resolved.offsets, strict=True):
            offsets_list.append({"clip": round(offset_sec, 3), "utc": format_utc(point.utc)})
    else:
        for point in resolved.offsets:
            offsets_list.append({"clip": round(point.clip, 3), "utc": format_utc(point.utc)})

    return {
        "version": SIDECAR_VERSION,
        "requested": {
            "start": format_utc(resolved.requested_start),
            "end": format_utc(resolved.requested_end),
        },
        "actual": {
            "start": format_utc(resolved.actual_start),
            "end": format_utc(resolved.actual_end),
        },
        "started_at": format_utc(resolved.actual_start),
        "snap": {
            "seconds": round(resolved.snap_seconds, 3),
            "reason": resolved.snap_reason,
        },
        "truncated_at_oldest": bool(resolved.truncated_at_oldest),
        "gaps": gaps_list,
        "offsets": offsets_list,
        "mic": mic,
        "linked_to": resolved.linked_to,
        "relation": resolved.relation,
    }


def write_sidecar(recording_path: Path | str, payload: dict) -> Path:
    path = room_sidecar_path(recording_path)
    atomic_write(path, json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
    return path


def _decode_segment_slice(item: SegmentSlice) -> Iterator[np.ndarray]:
    """Decode exact mono 48 kHz float32 samples for one segment slice."""
    start_sample = max(0, int(round(item.offset_seconds * SAMPLE_RATE)))
    target_samples = max(0, int(round(item.seconds * SAMPLE_RATE)))
    if target_samples <= 0:
        return

    with av.open(str(item.segment.path)) as container:
        if not container.streams.audio:
            return
        resampler = av.AudioResampler(format="flt", layout="mono", rate=SAMPLE_RATE)
        pos = 0
        emitted = 0

        def _emit(chunk: np.ndarray) -> np.ndarray | None:
            nonlocal pos, emitted
            if chunk.size == 0 or emitted >= target_samples:
                return None
            chunk_start = pos
            chunk_end = pos + int(chunk.size)
            pos = chunk_end
            if chunk_end <= start_sample:
                return None
            local_start = max(0, start_sample - chunk_start)
            remaining = target_samples - emitted
            local_end = min(int(chunk.size), local_start + remaining)
            if local_end <= local_start:
                return None
            taken = chunk[local_start:local_end]
            emitted += int(taken.size)
            return taken

        for frame in container.decode(audio=0):
            for resampled in resampler.resample(frame):
                arr = resampled.to_ndarray().reshape(-1).astype(np.float32, copy=False)
                out = _emit(arr)
                if out is not None:
                    yield out
            if emitted >= target_samples:
                break

        if emitted < target_samples:
            for resampled in resampler.resample(None):
                arr = resampled.to_ndarray().reshape(-1).astype(np.float32, copy=False)
                out = _emit(arr)
                if out is not None:
                    yield out
                if emitted >= target_samples:
                    break


def _has_gap_before(
    resolved: ResolvedClip, prev_slice: SegmentSlice, cur_slice: SegmentSlice
) -> bool:
    return any(g.start == prev_slice.end and g.end == cur_slice.start for g in resolved.gaps)


def decode_joined(
    resolved: ResolvedClip,
    *,
    gap_offsets: list[float] | None = None,
    anchor_offsets: list[float] | None = None,
) -> Iterator[np.ndarray]:
    """Stream mono 48 kHz blocks for resolved slices, inserting 1 s silence at each gap."""
    total_samples = 0
    silence_samples = int(round(JOIN_SILENCE_SECONDS * SAMPLE_RATE))
    silence_block = np.zeros(silence_samples, dtype=np.float32)

    prev_slice: SegmentSlice | None = None
    for item in resolved.slices:
        if prev_slice is None:
            if anchor_offsets is not None:
                anchor_offsets.append(0.0)
        elif _has_gap_before(resolved, prev_slice, item):
            if gap_offsets is not None:
                gap_offsets.append(total_samples / SAMPLE_RATE)
            yield silence_block
            total_samples += silence_samples
            if anchor_offsets is not None:
                anchor_offsets.append(total_samples / SAMPLE_RATE)

        for chunk in _decode_segment_slice(item):
            total_samples += int(chunk.size)
            yield chunk
        prev_slice = item


def _touches_now(request: ClipRequest, now: datetime) -> bool:
    if request.last is not None or request.after is not None:
        return True
    if request.start is not None:
        if request.end is None:
            return True
        return (now - request.end).total_seconds() < ROLL_TOUCH_NOW_SECONDS
    if request.extend is not None and request.linked is not None:
        return (now - request.linked.actual_start).total_seconds() < ROLL_TOUCH_NOW_SECONDS
    return False


def _wants_transcribe(request: ClipRequest, config: dict) -> bool:
    if request.origin == "api":
        return bool(request.transcribe)
    if request.origin == "menu":
        return bool(config.get("auto_transcribe", False))
    raise ValueError(f"unknown clip origin: {request.origin}")


class ClipQueue(QObject):
    """Runs clip cut jobs serially on one worker thread and coordinates transcription on Qt."""

    job_changed = pyqtSignal(object)
    drained = pyqtSignal()
    _cut_ready = pyqtSignal(str, str, bool, bool)

    def __init__(
        self,
        service,
        config_or_getter: dict | Callable[[], dict],
        *,
        queue_transcription: Callable[[str], str | None],
        on_saved: Callable[[str], None] | None = None,
        clock: Callable[[], datetime] = utc_now,
        parent: QObject | None = None,
    ):
        super().__init__(parent)
        self._service = service
        self._get_config: Callable[[], dict] = (
            config_or_getter if callable(config_or_getter) else (lambda: config_or_getter)
        )
        self._queue_transcription = queue_transcription
        self._on_saved = on_saved
        self._clock = clock

        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._jobs: dict[str, ClipJob] = {}
        self._pending: deque[ClipJob] = deque()
        self._active_job: ClipJob | None = None
        self._pending_handoffs: set[str] = set()
        self._transcribing: dict[str, str] = {}  # normalized recording path -> job id
        self._closed = False

        self._cut_ready.connect(self._on_cut_ready, Qt.ConnectionType.QueuedConnection)
        self._worker = threading.Thread(
            target=self._run_loop, name="room-buffer-clips", daemon=True
        )
        self._worker.start()

    def submit(self, request: ClipRequest) -> ClipJob:
        job = ClipJob(id=uuid.uuid4().hex[:12], state="queued", request=request)
        with self._cond:
            if self._closed:
                job.state = "failed"
                job.error_code = "closing"
                job.error = "The application is closing."
                return job
            self._jobs[job.id] = job
            self._pending.append(job)
            self._cond.notify()
        self.job_changed.emit(job)
        return job

    def get(self, job_id: str) -> ClipJob | None:
        with self._lock:
            return self._jobs.get(job_id)

    def is_running(self) -> bool:
        with self._lock:
            return (
                bool(self._pending)
                or self._active_job is not None
                or bool(self._pending_handoffs)
            )

    def shutdown(self, timeout: float = 2.0) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()
        if self._worker.is_alive():
            self._worker.join(timeout=timeout)

    def _run_loop(self) -> None:
        while True:
            with self._cond:
                while not self._pending and not self._closed:
                    self._cond.wait()
                if not self._pending and self._closed:
                    return
                job = self._pending.popleft()
                self._active_job = job
            try:
                self._run_job(job)
            finally:
                emit_drained = False
                with self._lock:
                    self._active_job = None
                    emit_drained = not self._pending and not self._pending_handoffs
                if emit_drained:
                    self.drained.emit()

    def _fail_job(self, job: ClipJob, code: str, message: str) -> None:
        with self._lock:
            job.state = "failed"
            job.error_code = code
            job.error = message
        self.job_changed.emit(job)

    def _run_job(self, job: ClipJob) -> None:
        request = job.request
        config = dict(self._get_config())
        now = self._clock()

        if _touches_now(request, now):
            with contextlib.suppress(Exception):
                self._service.roll(timeout=2.0)
            now = self._clock()

        silence_minutes = int(
            config.get("room_buffer_silence_minutes", DEFAULTS["room_buffer_silence_minutes"])
        )
        max_minutes = int(
            config.get(
                "room_buffer_max_transcribe_minutes",
                DEFAULTS["room_buffer_max_transcribe_minutes"],
            )
        )

        try:
            extend_arg = (
                (request.linked, request.extend[1])
                if request.extend is not None and request.linked is not None
                else None
            )
            after_arg = request.linked if request.after is not None else None
            resolved = resolve(
                self._service.folder,
                now=now,
                silence_minutes=silence_minutes,
                last=request.last,
                start=request.start,
                end=request.end,
                extend=extend_arg,
                after=after_arg,
            )
        except NoAudioInRange as err:
            if request.extend is not None:
                code = "no_earlier_audio"
            elif request.after is not None:
                code = "no_later_audio"
            else:
                code = "no_audio"
            self._fail_job(job, code, str(err))
            return
        except ValueError as err:
            self._fail_job(job, "bad_range", str(err))
            return

        wants_transcribe = _wants_transcribe(request, config)
        if wants_transcribe and resolved.seconds > max_minutes * 60 and not request.allow_long:
            self._fail_job(
                job,
                "too_long",
                f"Clip is {resolved.seconds / 60:.1f} min, over the {max_minutes} min limit. "
                "Pass allow_long to transcribe it anyway.",
            )
            return

        with self._lock:
            job.state = "cutting"
        self.job_changed.emit(job)

        target: Path | None = None
        try:
            with self._service.hold(resolved.paths):
                output_dir = config.get("output_dir", DEFAULTS["output_dir"])
                started_local = resolved.actual_start.astimezone()
                title = title_for_request(request)
                target = Path(new_recording_path(output_dir, started_local, title))
                gap_offsets: list[float] = []
                anchor_offsets: list[float] = []
                blocks = decode_joined(
                    resolved,
                    gap_offsets=gap_offsets,
                    anchor_offsets=anchor_offsets,
                )
                encode_blocks_to_m4a(blocks, SAMPLE_RATE, str(target), bitrate=CLIP_BITRATE)
                mic = self._service.status().mic
                sidecar = build_sidecar(
                    resolved,
                    mic=mic,
                    gap_offsets=gap_offsets,
                    slice_starts=anchor_offsets,
                )
                write_sidecar(target, sidecar)
        except Exception as err:
            if target is not None:
                with contextlib.suppress(OSError):
                    target.unlink(missing_ok=True)
                with contextlib.suppress(OSError):
                    room_sidecar_path(target).unlink(missing_ok=True)
                remove_empty_folder(target)
            log.warning("Room buffer clip job %s failed while cutting: %s", job.id, err)
            self._fail_job(job, "cut_failed", str(err))
            return

        with self._lock:
            job.recording = target
            job.sidecar = sidecar
            self._pending_handoffs.add(job.id)
            # Cleared with the handoff, not later in _run_loop: otherwise the queue can still
            # read busy after the handoff finished, and closing the window is refused.
            self._active_job = None
        self._cut_ready.emit(
            job.id, str(target), resolved.has_speech, resolved.has_speech and wants_transcribe
        )

    @pyqtSlot(str, str, bool, bool)
    def _on_cut_ready(
        self, job_id: str, target_path: str, has_speech: bool, should_transcribe: bool
    ) -> None:
        if self._on_saved is not None:
            self._on_saved(target_path)

        # The final state is set only here, on the main thread after the handoff: a client
        # that reads "done" then finds the recording in the library and the queue idle.
        job = self.get(job_id)
        if job is not None:
            with self._lock:
                if not has_speech:
                    job.state = "no_speech"
                elif should_transcribe:
                    job.state = "transcribing"
                    self._transcribing[_norm_path(target_path)] = job.id
                else:
                    job.state = "done"
        if should_transcribe and job is not None:
            problem = self._queue_transcription(target_path)
            if problem is None:
                pass
            elif problem == "no-api-key":
                with self._lock:
                    self._transcribing.pop(_norm_path(target_path), None)
                    job.state = "failed"
                    job.error_code = "no_api_key"
                    job.error = "No Soniox API key is configured."
            elif problem == "closing":
                with self._lock:
                    self._transcribing.pop(_norm_path(target_path), None)
                    job.state = "failed"
                    job.error_code = "closing"
                    job.error = "The application is closing."
            elif problem == "busy":
                with self._lock:
                    self._transcribing.pop(_norm_path(target_path), None)
                    job.state = "failed"
                    job.error_code = "busy"
                    job.error = "This recording is already being processed."
            else:
                raise ValueError(f"unknown transcription problem: {problem}")

        emit_drained = False
        with self._lock:
            self._pending_handoffs.discard(job_id)
            emit_drained = (
                not self._pending
                and self._active_job is None
                and not self._pending_handoffs
            )
        if job is not None:
            self.job_changed.emit(job)
        if emit_drained:
            self.drained.emit()

    def on_transcription_completed(self, path: str, output: str) -> None:
        """Called on the main thread when ProcessingQueue completes a transcription."""
        key = _norm_path(path)
        with self._lock:
            job_id = self._transcribing.pop(key, None)
            job = self._jobs.get(job_id) if job_id is not None else None
            if job is None:
                return
            job.state = "done" if output else "no_speech"
        self.job_changed.emit(job)

    def on_transcription_failed(self, path: str, error: str) -> None:
        """Called on the main thread when ProcessingQueue fails a transcription."""
        key = _norm_path(path)
        with self._lock:
            job_id = self._transcribing.pop(key, None)
            job = self._jobs.get(job_id) if job_id is not None else None
            if job is None:
                return
            job.state = "failed"
            job.error_code = "transcribe_failed"
            job.error = str(error)
        self.job_changed.emit(job)
