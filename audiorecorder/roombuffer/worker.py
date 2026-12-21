"""Child process worker (--room-buffer) that records one microphone into Ogg/Opus segments."""

import argparse
import contextlib
import errno
import json
import queue
import sys
import threading
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

import numpy as np

from audiorecorder.audio.resample import Downsampler
from audiorecorder.roombuffer.protocol import (
    CMD_ROLL,
    CMD_STOP,
    DEFAULT_BITRATE,
    DEFAULT_SEGMENT_SECONDS,
    DRIFT_THRESHOLD_SECONDS,
    EXIT_DEVICE_MISSING,
    EXIT_STALLED,
    EXIT_STOPPED,
    EXIT_STREAM_FAILED,
    EXIT_WRITE_FAILED,
    SAMPLE_RATE,
    STALL_TIMEOUT_SECONDS,
    format_utc,
    utc_now,
)
from audiorecorder.roombuffer.segments import SegmentWriter, dbfs_byte

CHUNK_SIZE = 1024
LEVEL_EMIT_INTERVAL_SECONDS = 0.5

_STOP_SENTINEL = object()
_ROLL_SENTINEL = object()


class DeviceMissingError(RuntimeError):
    """Configured microphone was not found among WASAPI input devices."""


class StreamFailedError(RuntimeError):
    """Opening or reading the microphone stream failed."""


def find_wasapi_input(pa, mic_name: str, wasapi_type: int):
    """Resolve a WASAPI input device strictly by hostApi, non-loopback and input channels."""
    try:
        wasapi = pa.get_host_api_info_by_type(wasapi_type)
    except OSError:
        return None
    host_index = wasapi["index"]

    def is_valid_input(info: dict) -> bool:
        return (
            info.get("hostApi") == host_index
            and not bool(info.get("isLoopbackDevice", False))
            and int(info.get("maxInputChannels", 0)) > 0
        )

    if not mic_name:
        default_idx = int(wasapi.get("defaultInputDevice", -1))
        if default_idx < 0:
            return None
        try:
            info = pa.get_device_info_by_index(default_idx)
        except OSError:
            return None
        return info if is_valid_input(info) else None

    for idx in range(pa.get_device_count()):
        try:
            info = pa.get_device_info_by_index(idx)
        except OSError:
            continue
        if is_valid_input(info) and info.get("name") == mic_name:
            return info
    return None


class WasapiInputSource:
    """Live WASAPI microphone source backed by a fresh PyAudio instance."""

    def __init__(self, mic_name: str):
        self._mic_name = mic_name
        self._pa = None
        self._stream = None
        self.device_name: str = ""
        self.sample_rate: int = SAMPLE_RATE
        self.channels: int = 1

    def start(self, out_queue: queue.Queue) -> None:
        import pyaudiowpatch as pyaudio

        pa = pyaudio.PyAudio()
        self._pa = pa
        info = find_wasapi_input(pa, self._mic_name, pyaudio.paWASAPI)
        if info is None:
            self.close()
            raise DeviceMissingError(f"Microphone not found: {self._mic_name or '(default)'}")

        native_rate = max(8000, int(info["defaultSampleRate"]))
        max_channels = max(1, int(info["maxInputChannels"]))
        attempts: list[tuple[int, int]] = []
        for ch in (1, max_channels):
            for rate in (SAMPLE_RATE, native_rate):
                pair = (ch, rate)
                if pair not in attempts:
                    attempts.append(pair)

        last_err: Exception | None = None
        for channels, rate in attempts:
            try:
                def _make_callback(ch: int):
                    def _callback(in_data, frame_count, time_info, status):
                        block = np.frombuffer(in_data, dtype=np.float32).reshape(-1, ch).copy()
                        out_queue.put(block)
                        return (None, pyaudio.paContinue)

                    return _callback

                stream = pa.open(
                    format=pyaudio.paFloat32,
                    channels=channels,
                    rate=rate,
                    input=True,
                    input_device_index=info["index"],
                    frames_per_buffer=CHUNK_SIZE,
                    stream_callback=_make_callback(channels),
                )
                self._stream = stream
                self.device_name = str(info["name"])
                self.sample_rate = rate
                self.channels = channels
                return
            except Exception as err:
                last_err = err
        self.close()
        raise StreamFailedError(f"Could not open microphone {info['name']}: {last_err}")

    def close(self) -> None:
        stream, self._stream = self._stream, None
        if stream is not None:
            with contextlib.suppress(Exception):
                stream.stop_stream()
            with contextlib.suppress(Exception):
                stream.close()
        pa, self._pa = self._pa, None
        if pa is not None:
            with contextlib.suppress(Exception):
                pa.terminate()


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="audiorecorder --room-buffer", add_help=False)
    parser.add_argument("--dir", required=True, dest="directory")
    parser.add_argument("--mic", default="")
    parser.add_argument("--bitrate", type=int, default=DEFAULT_BITRATE)
    parser.add_argument("--max-seconds", type=float, default=DEFAULT_SEGMENT_SECONDS)
    return parser.parse_args(argv)


def _emit(stdout, payload: dict) -> None:
    try:
        stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
        stdout.flush()
    except OSError:
        pass


def _emit_write_error(stdout, err: OSError) -> int:
    if err.errno == errno.ENOSPC:
        _emit(
            stdout,
            {
                "event": "error",
                "code": "disk_full",
                "message": "Room buffer stopped: disk full",
            },
        )
    else:
        _emit(
            stdout,
            {
                "event": "error",
                "code": "write_failed",
                "message": f"Room buffer stopped: {err}",
            },
        )
    return EXIT_WRITE_FAILED


def _to_mono_48k(block: np.ndarray, downsampler: Downsampler | None) -> np.ndarray:
    arr = np.asarray(block, dtype=np.float32)
    if downsampler is not None:
        return downsampler.convert(arr)
    if arr.ndim > 1:
        return arr.mean(axis=1).astype(np.float32)
    return arr


def _start_stdin_watcher(stdin, stop_event: threading.Event, out_queue: queue.Queue) -> None:
    if stdin is None:
        return

    def _watch() -> None:
        try:
            for raw in stdin:
                cmd = raw.strip()
                if cmd == CMD_STOP:
                    stop_event.set()
                    out_queue.put(_STOP_SENTINEL)
                    return
                elif cmd == CMD_ROLL:
                    out_queue.put(_ROLL_SENTINEL)
        except OSError:
            pass
        stop_event.set()
        out_queue.put(_STOP_SENTINEL)

    thread = threading.Thread(target=_watch, name="room-buffer-stdin", daemon=True)
    thread.start()


def run_worker(
    folder: Path,
    mic_name: str = "",
    bitrate: int = DEFAULT_BITRATE,
    max_seconds: float = DEFAULT_SEGMENT_SECONDS,
    *,
    source_factory: Callable[[str], object] = WasapiInputSource,
    writer_factory: Callable[..., SegmentWriter] = SegmentWriter,
    stdin=None,
    stdout=None,
    mono_clock: Callable[[], float] = time.monotonic,
    wall_clock: Callable[[], datetime] = utc_now,
    stall_timeout: float = STALL_TIMEOUT_SECONDS,
    level_interval: float = LEVEL_EMIT_INTERVAL_SECONDS,
) -> int:
    out = sys.stdout if stdout is None else stdout
    frames: queue.Queue = queue.Queue()
    source = source_factory(mic_name)
    try:
        source.start(frames)
    except DeviceMissingError:
        return EXIT_DEVICE_MISSING
    except StreamFailedError:
        return EXIT_STREAM_FAILED
    except Exception:
        return EXIT_STREAM_FAILED

    writer = writer_factory(folder, bitrate=bitrate, max_seconds=max_seconds, clock=wall_clock)
    downsampler = (
        None if source.sample_rate == SAMPLE_RATE else Downsampler(source.sample_rate, SAMPLE_RATE)
    )
    stop_event = threading.Event()
    _start_stdin_watcher(stdin, stop_event, frames)

    _emit(out, {"event": "started", "mic": source.device_name, "rate": SAMPLE_RATE})

    start_mono = mono_clock()
    start_wall = wall_clock()
    samples = 0
    last_level_mono = start_mono - level_interval

    def _emit_segment(path: Path | None) -> None:
        if path is not None:
            _emit(
                out,
                {
                    "event": "segment",
                    "path": str(path),
                    "seconds": round(writer.last_closed_seconds, 3),
                },
            )

    def _reset_clock(now_mono: float, now_wall: datetime) -> None:
        nonlocal start_mono, start_wall, samples
        start_mono = now_mono
        start_wall = now_wall
        samples = 0

    try:
        while not stop_event.is_set():
            try:
                item = frames.get(timeout=stall_timeout)
            except queue.Empty:
                if stop_event.is_set():
                    break
                try:
                    _emit_segment(writer.close())
                except OSError as err:
                    return _emit_write_error(out, err)
                return EXIT_STALLED

            if item is _STOP_SENTINEL:
                break
            if item is _ROLL_SENTINEL:
                try:
                    _emit_segment(writer.roll())
                except OSError as err:
                    return _emit_write_error(out, err)
                _reset_clock(mono_clock(), wall_clock())
                continue
            if isinstance(item, Exception):
                try:
                    _emit_segment(writer.close())
                except OSError as err:
                    return _emit_write_error(out, err)
                return EXIT_STREAM_FAILED

            mono_block = _to_mono_48k(item, downsampler)
            if mono_block.size == 0:
                continue

            now_mono = mono_clock()
            now_wall = wall_clock()
            elapsed_mono = now_mono - start_mono
            elapsed_wall = (now_wall - start_wall).total_seconds()
            audio_seconds = (samples + mono_block.size) / SAMPLE_RATE
            audio_drift = elapsed_mono - audio_seconds
            wall_drift = abs(elapsed_wall - elapsed_mono)
            if audio_drift > DRIFT_THRESHOLD_SECONDS or wall_drift > DRIFT_THRESHOLD_SECONDS:
                try:
                    _emit_segment(writer.roll())
                except OSError as err:
                    return _emit_write_error(out, err)
                _emit(out, {"event": "gap", "reason": "sleep", "at": format_utc(now_wall)})
                _reset_clock(now_mono, now_wall)

            try:
                closed = writer.write(mono_block)
            except OSError as err:
                return _emit_write_error(out, err)
            samples += int(mono_block.size)
            if closed is not None:
                _emit_segment(closed)
                _reset_clock(now_mono, now_wall)
                samples = writer.current_samples

            if now_mono - last_level_mono >= level_interval:
                _emit(out, {"event": "level", "dbfs": dbfs_byte(mono_block)})
                last_level_mono = now_mono

        try:
            _emit_segment(writer.close())
        except OSError as err:
            return _emit_write_error(out, err)
        return EXIT_STOPPED
    finally:
        source.close()


def main(argv: list[str]) -> int:
    args = _parse_args(argv)
    return run_worker(
        Path(args.directory),
        mic_name=args.mic,
        bitrate=args.bitrate,
        max_seconds=args.max_seconds,
        stdin=sys.stdin,
        stdout=sys.stdout,
    )
