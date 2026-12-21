"""Ogg/Opus segment writer with 100 ms signed-int8 dBFS level logs."""

import contextlib
import math
import struct
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import av
import numpy as np

from audiorecorder.roombuffer.protocol import (
    DEFAULT_BITRATE,
    DEFAULT_SEGMENT_SECONDS,
    SAMPLE_RATE,
    utc_now,
)
from audiorecorder.roombuffer.storage import levels_path_for, next_segment_path

OPUS_FRAME_SAMPLES = 960
LEVEL_WINDOW_SAMPLES = 4800
LEVEL_FLUSH_ENTRIES = 10


def dbfs_byte(samples: np.ndarray) -> int:
    """RMS level in dBFS, clamped to signed int8 [-128, 0]."""
    if samples.size == 0:
        return -128
    rms = float(np.sqrt(np.mean(np.square(samples, dtype=np.float64))))
    if rms <= 0.0:
        return -128
    db = 20.0 * math.log10(rms)
    return max(-128, min(0, int(round(db))))


class SegmentWriter:
    """Streams mono 48 kHz float32 audio into UTC-named Ogg/Opus segments."""

    def __init__(
        self,
        folder: Path,
        bitrate: int = DEFAULT_BITRATE,
        max_seconds: float = DEFAULT_SEGMENT_SECONDS,
        clock: Callable[[], datetime] = utc_now,
    ):
        self._folder = Path(folder)
        self._bitrate = int(bitrate)
        self._max_seconds = float(max_seconds)
        self._max_samples = max(OPUS_FRAME_SAMPLES, int(round(self._max_seconds * SAMPLE_RATE)))
        self._clock = clock

        self._container = None
        self._stream = None
        self._resampler = None
        self._levels_file = None
        self._current_path: Path | None = None
        self._current_start: datetime | None = None
        self._samples = 0
        self._level_pending = np.zeros(0, dtype=np.float32)
        self._levels_written = 0
        self._levels_since_flush = 0
        self._pending_start_hint: datetime | None = None
        self.last_closed_seconds: float = 0.0

    @property
    def current_path(self) -> Path | None:
        return self._current_path

    @property
    def current_samples(self) -> int:
        return self._samples

    def _open_segment(self, start_hint: datetime | None = None) -> None:
        self._folder.mkdir(parents=True, exist_ok=True)
        now = self._clock().astimezone(UTC).replace(microsecond=0)
        requested = start_hint if start_hint is not None and start_hint > now else now
        path, start_utc = next_segment_path(self._folder, requested)
        container = av.open(str(path), mode="w", format="ogg")
        try:
            stream = container.add_stream("libopus", rate=SAMPLE_RATE, layout="mono")
            stream.codec_context.bit_rate = self._bitrate
            fmt = stream.codec_context.format.name
            resampler = av.AudioResampler(
                format=fmt, layout="mono", rate=SAMPLE_RATE, frame_size=OPUS_FRAME_SAMPLES
            )
            levels_file = levels_path_for(path).open("wb")
        except Exception:
            container.close()
            raise
        self._container = container
        self._stream = stream
        self._resampler = resampler
        self._levels_file = levels_file
        self._current_path = path
        self._current_start = start_utc
        self._samples = 0
        self._level_pending = np.zeros(0, dtype=np.float32)
        self._levels_written = 0
        self._levels_since_flush = 0

    def _encode_chunk(self, chunk: np.ndarray) -> None:
        if chunk.size == 0:
            return
        clipped = np.ascontiguousarray(np.clip(chunk, -1.0, 1.0), dtype=np.float32)
        frame = av.AudioFrame.from_ndarray(clipped.reshape(1, -1), format="flt", layout="mono")
        frame.sample_rate = SAMPLE_RATE
        for resampled in self._resampler.resample(frame):
            for packet in self._stream.encode(resampled):
                self._container.mux(packet)
        self._samples += int(clipped.size)
        self._record_levels(clipped)

    def _record_levels(self, chunk: np.ndarray) -> None:
        data = np.concatenate((self._level_pending, chunk)) if self._level_pending.size else chunk
        offset = 0
        out = bytearray()
        total = data.size
        while total - offset >= LEVEL_WINDOW_SAMPLES:
            window = data[offset : offset + LEVEL_WINDOW_SAMPLES]
            out.extend(struct.pack("b", dbfs_byte(window)))
            offset += LEVEL_WINDOW_SAMPLES
            self._levels_written += 1
            self._levels_since_flush += 1
        self._level_pending = data[offset:].copy() if offset < total else np.zeros(0, np.float32)
        if out:
            self._levels_file.write(out)
            if self._levels_since_flush >= LEVEL_FLUSH_ENTRIES:
                self._levels_file.flush()
                self._levels_since_flush = 0

    def write(self, mono48k: np.ndarray) -> Path | None:
        """Write mono 48 kHz float32 samples; returns closed segment path on roll."""
        samples = np.asarray(mono48k, dtype=np.float32)
        if samples.ndim > 1:
            samples = samples.mean(axis=1).astype(np.float32)
        if samples.size == 0:
            return None

        closed: Path | None = None
        offset = 0
        total = samples.size
        while offset < total:
            if self._container is None:
                self._open_segment(self._pending_start_hint)
                self._pending_start_hint = None
            room = self._max_samples - self._samples
            take = min(room, total - offset)
            # Feed bounded slices so a large synthetic write stays O(1) memory.
            end = offset + take
            pos = offset
            while pos < end:
                step = min(pos + SAMPLE_RATE, end)
                self._encode_chunk(samples[pos:step])
                pos = step
            offset = end
            if self._samples >= self._max_samples:
                next_hint = self._current_start + timedelta(
                    seconds=int(round(self._samples / SAMPLE_RATE))
                )
                closed = self.roll()
                self._pending_start_hint = next_hint
        return closed

    def roll(self) -> Path | None:
        """Flush and close the active segment; the next write opens a fresh one."""
        if self._container is None:
            return None
        path = self._current_path
        seconds = self._samples / SAMPLE_RATE
        container = self._container
        stream = self._stream
        resampler = self._resampler
        levels_file = self._levels_file
        pending_level = self._level_pending
        levels_written = self._levels_written

        self._container = None
        self._stream = None
        self._resampler = None
        self._levels_file = None
        self._current_path = None
        self._current_start = None
        self._samples = 0
        self._level_pending = np.zeros(0, dtype=np.float32)
        self._levels_written = 0
        self._levels_since_flush = 0
        self._pending_start_hint = None
        self.last_closed_seconds = seconds

        write_error: Exception | None = None
        try:
            for resampled in resampler.resample(None):
                for packet in stream.encode(resampled):
                    container.mux(packet)
            for packet in stream.encode(None):
                container.mux(packet)
        except Exception as err:
            write_error = err
        finally:
            try:
                container.close()
            except Exception as err:
                if write_error is None:
                    write_error = err
            try:
                if pending_level.size >= LEVEL_WINDOW_SAMPLES // 2 or (
                    levels_written == 0 and pending_level.size > 0
                ):
                    levels_file.write(struct.pack("b", dbfs_byte(pending_level)))
                levels_file.flush()
            except Exception as err:
                if write_error is None:
                    write_error = err
            finally:
                with contextlib.suppress(Exception):
                    levels_file.close()
        if write_error is not None:
            raise write_error
        return path

    def close(self) -> Path | None:
        return self.roll()
