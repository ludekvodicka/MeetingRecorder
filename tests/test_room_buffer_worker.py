"""Tests for the --room-buffer worker process logic."""

import errno
import io
import json
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import av
import numpy as np

from audiorecorder.roombuffer.protocol import (
    EXIT_DEVICE_MISSING,
    EXIT_STALLED,
    EXIT_STOPPED,
    EXIT_WRITE_FAILED,
    SAMPLE_RATE,
    WORKER_FLAG,
)
from audiorecorder.roombuffer.storage import list_segments
from audiorecorder.roombuffer.worker import (
    DeviceMissingError,
    find_wasapi_input,
    run_worker,
)


def _decode_duration(path: Path) -> tuple[float, int]:
    with av.open(str(path)) as container:
        rate = container.streams.audio[0].codec_context.rate
        samples = sum(frame.samples for frame in container.decode(audio=0))
        return samples / rate, rate


def _sine(seconds: float, rate: int, amplitude: float = 0.2) -> np.ndarray:
    count = int(round(seconds * rate))
    t = np.arange(count, dtype=np.float32) / rate
    return (amplitude * np.sin(2.0 * np.pi * 440.0 * t)).astype(np.float32)


class ScriptedSource:
    """Feeds pre-built blocks (or callables) into the worker queue without hardware."""

    def __init__(self, actions, *, sample_rate: int = SAMPLE_RATE, name: str = "Test Mic"):
        self._actions = list(actions)
        self.sample_rate = sample_rate
        self.device_name = name
        self.closed = False

    def start(self, out_queue):
        def _feed():
            for action in self._actions:
                if callable(action):
                    action(out_queue)
                else:
                    out_queue.put(action)

        threading.Thread(target=_feed, daemon=True).start()

    def close(self):
        self.closed = True


class BlockingPipe:
    """Line-oriented stdin double that blocks until lines or EOF are pushed."""

    def __init__(self):
        self._items = []
        self._cond = threading.Condition()
        self._eof = False

    def push(self, line: str):
        with self._cond:
            self._items.append(line)
            self._cond.notify_all()

    def close(self):
        with self._cond:
            self._eof = True
            self._cond.notify_all()

    def __iter__(self):
        return self

    def __next__(self):
        with self._cond:
            while not self._items and not self._eof:
                self._cond.wait()
            if self._items:
                return self._items.pop(0)
            raise StopIteration


def _parse_events(buffer: io.StringIO) -> list[dict]:
    return [json.loads(line) for line in buffer.getvalue().splitlines() if line.strip()]


def test_44100_source_is_resampled_to_48k_within_20ms(tmp_path):
    stdin = BlockingPipe()
    stdout = io.StringIO()
    blocks = [_sine(0.5, rate=44100) for _ in range(4)]

    def _finish(_q):
        time.sleep(0.05)
        stdin.close()

    source = ScriptedSource([*blocks, _finish], sample_rate=44100)
    code = run_worker(
        tmp_path,
        source_factory=lambda _mic: source,
        stdin=stdin,
        stdout=stdout,
        stall_timeout=2.0,
    )
    assert code == EXIT_STOPPED
    segments = list_segments(tmp_path)
    assert len(segments) == 1
    duration, rate = _decode_duration(segments[0].path)
    assert rate == SAMPLE_RATE
    assert abs(duration - 2.0) <= 0.02


def test_stalled_source_exits_stalled_and_closes_readable_segment(tmp_path):
    stdin = BlockingPipe()
    stdout = io.StringIO()
    source = ScriptedSource([_sine(1.0, rate=SAMPLE_RATE)])

    code = run_worker(
        tmp_path,
        source_factory=lambda _mic: source,
        stdin=stdin,
        stdout=stdout,
        stall_timeout=0.15,
    )
    stdin.close()

    assert code == EXIT_STALLED
    segments = list_segments(tmp_path)
    assert len(segments) == 1
    duration, rate = _decode_duration(segments[0].path)
    assert rate == SAMPLE_RATE
    assert duration == 1.0


def test_monotonic_jump_600s_rolls_segment_and_emits_sleep_gap(tmp_path):
    stdin = BlockingPipe()
    stdout = io.StringIO()
    mono = [100.0]
    wall = [datetime(2026, 12, 21, 10, 0, 0, tzinfo=UTC)]

    def _jump(q):
        time.sleep(0.05)
        mono[0] += 600.0
        wall[0] += timedelta(seconds=600)
        q.put(_sine(1.0, rate=SAMPLE_RATE))

    def _stop(_q):
        time.sleep(0.05)
        stdin.close()

    source = ScriptedSource([_sine(1.0, rate=SAMPLE_RATE), _jump, _stop])
    code = run_worker(
        tmp_path,
        source_factory=lambda _mic: source,
        stdin=stdin,
        stdout=stdout,
        mono_clock=lambda: mono[0],
        wall_clock=lambda: wall[0],
        stall_timeout=2.0,
    )
    assert code == EXIT_STOPPED
    events = _parse_events(stdout)
    gaps = [ev for ev in events if ev["event"] == "gap"]
    assert len(gaps) == 1
    assert gaps[0]["reason"] == "sleep"
    assert len(list_segments(tmp_path)) == 2


def test_missing_microphone_exits_3_and_writes_no_file(tmp_path):
    stdout = io.StringIO()

    class MissingSource:
        def start(self, _q):
            raise DeviceMissingError("gone")

        def close(self):
            pass

    code = run_worker(
        tmp_path,
        mic_name="No Such Mic",
        source_factory=lambda _mic: MissingSource(),
        stdin=io.StringIO(""),
        stdout=stdout,
    )
    assert code == EXIT_DEVICE_MISSING
    assert list(tmp_path.iterdir()) == []


def test_closing_stdin_mid_segment_exits_0_within_2s_and_decodes(tmp_path):
    stdin = BlockingPipe()
    stdout = io.StringIO()

    def _feed_and_eof(q):
        q.put(_sine(1.0, rate=SAMPLE_RATE))
        time.sleep(0.05)
        stdin.close()

    started = time.monotonic()
    code = run_worker(
        tmp_path,
        source_factory=lambda _mic: ScriptedSource([_feed_and_eof]),
        stdin=stdin,
        stdout=stdout,
        stall_timeout=5.0,
    )
    elapsed = time.monotonic() - started
    assert code == EXIT_STOPPED
    assert elapsed < 2.0
    segments = list_segments(tmp_path)
    assert len(segments) == 1
    duration, _ = _decode_duration(segments[0].path)
    assert duration == 1.0


def test_roll_command_flushes_segment_and_continues(tmp_path):
    stdin = BlockingPipe()
    stdout = io.StringIO()
    wall = [datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC)]

    def _run_sequence(q):
        q.put(_sine(1.0, rate=SAMPLE_RATE))
        time.sleep(0.05)
        stdin.push("roll\n")
        time.sleep(0.05)
        wall[0] += timedelta(seconds=5)
        q.put(_sine(1.0, rate=SAMPLE_RATE))
        time.sleep(0.05)
        stdin.push("stop\n")

    code = run_worker(
        tmp_path,
        source_factory=lambda _mic: ScriptedSource([_run_sequence]),
        stdin=stdin,
        stdout=stdout,
        wall_clock=lambda: wall[0],
        stall_timeout=2.0,
    )
    assert code == EXIT_STOPPED
    seg_events = [ev for ev in _parse_events(stdout) if ev["event"] == "segment"]
    assert len(seg_events) == 2
    assert len(list_segments(tmp_path)) == 2


def test_disk_full_emits_error_and_exits_write_failed(tmp_path):
    stdout = io.StringIO()

    class FullDiskWriter:
        last_closed_seconds = 0.0
        current_samples = 0

        def __init__(self, *_args, **_kwargs):
            pass

        def write(self, _block):
            raise OSError(errno.ENOSPC, "No space left on device")

        def roll(self):
            return None

        def close(self):
            return None

    code = run_worker(
        tmp_path,
        source_factory=lambda _mic: ScriptedSource([_sine(0.5, rate=SAMPLE_RATE)]),
        writer_factory=FullDiskWriter,
        stdin=BlockingPipe(),
        stdout=stdout,
        stall_timeout=1.0,
    )
    assert code == EXIT_WRITE_FAILED
    errors = [ev for ev in _parse_events(stdout) if ev["event"] == "error"]
    assert len(errors) == 1
    assert errors[0]["code"] == "disk_full"


def test_find_wasapi_input_filters_to_wasapi_non_loopback_inputs():
    class FakePA:
        def get_host_api_info_by_type(self, _host_type):
            return {"index": 2, "defaultInputDevice": 1}

        def get_device_count(self):
            return 3

        def get_device_info_by_index(self, idx):
            devices = {
                0: {"index": 0, "hostApi": 0, "name": "USB Mic", "maxInputChannels": 1},
                1: {
                    "index": 1,
                    "hostApi": 2,
                    "name": "USB Mic",
                    "maxInputChannels": 2,
                    "isLoopbackDevice": False,
                },
                2: {
                    "index": 2,
                    "hostApi": 2,
                    "name": "Speakers [Loopback]",
                    "maxInputChannels": 2,
                    "isLoopbackDevice": True,
                },
            }
            return devices[idx]

    pa = FakePA()
    assert find_wasapi_input(pa, "", 13)["index"] == 1
    assert find_wasapi_input(pa, "USB Mic", 13)["index"] == 1
    assert find_wasapi_input(pa, "Speakers [Loopback]", 13) is None


def test_main_dispatches_room_buffer_without_importing_pyqt6(tmp_path):
    script = (
        "import sys; "
        "import audiorecorder.roombuffer.worker as w; "
        "w.main = lambda argv: (print('PYQT6=' + str('PyQt6' in sys.modules)), 0)[1]; "
        "import runpy; "
        f"sys.argv = ['audiorecorder', '{WORKER_FLAG}', '--dir', r'{tmp_path}']; "
        "runpy.run_module('audiorecorder', run_name='__main__')"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert "PYQT6=False" in result.stdout
