"""Tests for RoomBufferService supervision, pause, retention and shutdown."""

import json
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
from PyQt6.QtWidgets import QApplication

from audiorecorder.roombuffer.protocol import (
    EXIT_DEVICE_MISSING,
    EXIT_STOPPED,
    EXIT_WRITE_FAILED,
    WORKER_FLAG,
    format_utc,
)
from audiorecorder.roombuffer.segments import SegmentWriter
from audiorecorder.roombuffer.service import RoomBufferService
from audiorecorder.roombuffer.storage import read_events


def _pump(ms: int = 80) -> None:
    app = QApplication.instance()
    deadline = time.monotonic() + ms / 1000.0
    while time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)


class FakeStdin:
    def __init__(self, on_command=None, on_close=None):
        self.lines: list[str] = []
        self.closed = False
        self._on_command = on_command
        self._on_close = on_close

    def write(self, data: str):
        self.lines.append(data)
        if self._on_command:
            self._on_command(data.strip())

    def flush(self):
        pass

    def close(self):
        if not self.closed:
            self.closed = True
            if self._on_close:
                self._on_close()


class FakeStdout:
    def __init__(self):
        self._items: list[str] = []
        self._cond = threading.Condition()
        self._closed = False

    def emit(self, payload: dict):
        with self._cond:
            self._items.append(json.dumps(payload) + "\n")
            self._cond.notify_all()

    def close(self):
        with self._cond:
            self._closed = True
            self._cond.notify_all()

    def __iter__(self):
        return self

    def __next__(self):
        with self._cond:
            while not self._items and not self._closed:
                self._cond.wait()
            if self._items:
                return self._items.pop(0)
            raise StopIteration


class FakeChild:
    def __init__(self, argv: list[str], *, ignore_stop: bool = False):
        self.argv = argv
        self.ignore_stop = ignore_stop
        self.killed = False
        self.stdout = FakeStdout()
        self._exit_code: int | None = None
        self._done = threading.Event()
        self.stdin = FakeStdin(
            on_command=self._handle_cmd,
            on_close=self._handle_eof,
        )

    def _handle_cmd(self, cmd: str):
        if cmd == "stop" and not self.ignore_stop:
            self.finish(EXIT_STOPPED)
        elif cmd == "roll":
            self.stdout.emit({"event": "segment", "path": "rolled.ogg", "seconds": 1.0})

    def _handle_eof(self):
        if not self.ignore_stop:
            self.finish(EXIT_STOPPED)

    def finish(self, code: int):
        if self._exit_code is None:
            self._exit_code = code
            self.stdout.close()
            self._done.set()

    def poll(self):
        return self._exit_code

    def wait(self, timeout=None):
        self._done.wait(timeout=timeout)
        return 0 if self._exit_code is None else self._exit_code

    def kill(self):
        self.killed = True
        self.finish(-9)


def _write_segment(folder: Path, start: datetime, seconds: float = 1.0) -> Path:
    writer = SegmentWriter(folder, clock=lambda: start)
    writer.write(np.zeros(int(round(seconds * 48000)), dtype=np.float32))
    path = writer.close()
    assert path is not None
    return path


def test_apply_enabled_spawns_worker_with_configured_mic_and_bitrate(tmp_path):
    spawned: list[FakeChild] = []

    def launcher(argv):
        child = FakeChild(argv)
        spawned.append(child)
        child.stdout.emit({"event": "started", "mic": "Room Mic", "rate": 48000})
        return child

    cfg = {
        "room_buffer_enabled": False,
        "room_buffer_mic": "Room Mic",
        "room_buffer_bitrate": 32000,
    }
    svc = RoomBufferService(
        cfg, tmp_path, launcher=launcher, save_config_cb=lambda _c: None, platform_name="win32"
    )
    assert spawned == []
    assert svc.status().state == "off"

    svc.apply({**cfg, "room_buffer_enabled": True})
    _pump()
    assert len(spawned) == 1
    argv = spawned[0].argv
    assert WORKER_FLAG in argv
    assert "--mic" in argv and argv[argv.index("--mic") + 1] == "Room Mic"
    assert "--bitrate" in argv and argv[argv.index("--bitrate") + 1] == "32000"
    assert svc.status().state == "recording"

    # Disabling stops the child and keeps segments.
    seg = _write_segment(tmp_path, datetime(2026, 12, 21, 10, 0, 0, tzinfo=UTC))
    svc.apply({**cfg, "room_buffer_enabled": False})
    _pump()
    assert svc.status().state == "off"
    assert seg.exists()
    svc.shutdown()


def test_missing_device_exit_records_event_and_retries_after_5s(tmp_path):
    spawned: list[FakeChild] = []
    now = datetime(2026, 12, 21, 11, 0, 0, tzinfo=UTC)

    def launcher(argv):
        child = FakeChild(argv)
        spawned.append(child)
        return child

    svc = RoomBufferService(
        {"room_buffer_enabled": True, "room_buffer_mic": "Missing Mic"},
        tmp_path,
        launcher=launcher,
        clock=lambda: now,
        save_config_cb=lambda _c: None,
        platform_name="win32",
    )
    assert len(spawned) == 1
    spawned[0].finish(EXIT_DEVICE_MISSING)
    _pump()

    assert svc.status().state == "missing"
    events = read_events(tmp_path)
    assert [e["reason"] for e in events] == ["missing"]
    assert svc._retry_timer.isActive()
    assert svc._retry_timer.interval() == 5000

    # Firing the retry timer spawns a fresh worker.
    svc._on_retry_timer()
    assert len(spawned) == 2
    svc.shutdown()


def test_pause_persists_until_and_auto_resumes_when_expired(tmp_path):
    spawned: list[FakeChild] = []
    saved: list[dict] = []
    now = [datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC)]

    def launcher(argv):
        child = FakeChild(argv)
        spawned.append(child)
        child.stdout.emit({"event": "started", "mic": "Mic", "rate": 48000})
        return child

    cfg = {"room_buffer_enabled": True}
    svc = RoomBufferService(
        cfg,
        tmp_path,
        launcher=launcher,
        clock=lambda: now[0],
        save_config_cb=lambda c: saved.append(dict(c)),
        platform_name="win32",
    )
    _pump()
    assert len(spawned) == 1

    until = now[0] + timedelta(hours=1)
    svc.pause(until)
    _pump()
    assert "stop\n" in spawned[0].stdin.lines
    assert cfg["room_buffer_paused_until"] == format_utc(until)
    assert saved and saved[-1]["room_buffer_paused_until"] == format_utc(until)
    assert svc.status().state == "paused"
    assert svc._pause_timer.isActive()

    # A new service built from the saved config before `until` stays paused.
    spawned_before = len(spawned)
    svc2 = RoomBufferService(
        dict(cfg),
        tmp_path,
        launcher=launcher,
        clock=lambda: now[0] + timedelta(minutes=30),
        save_config_cb=lambda _c: None,
        platform_name="win32",
    )
    assert len(spawned) == spawned_before
    assert svc2.status().state == "paused"
    svc2.shutdown()

    # After `until` expires, the pause timer clears the key and spawns again.
    now[0] = until + timedelta(seconds=1)
    svc._on_pause_expired()
    _pump()
    assert cfg["room_buffer_paused_until"] == ""
    assert len(spawned) == spawned_before + 1
    assert svc.status().state == "recording"
    svc.shutdown()


def test_retention_while_disabled_deletes_old_and_keeps_new_and_held(tmp_path):
    now = datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC)
    old_unheld = _write_segment(tmp_path, now - timedelta(hours=80))
    old_held = _write_segment(tmp_path, now - timedelta(hours=75))
    recent = _write_segment(tmp_path, now - timedelta(hours=10))

    svc = RoomBufferService(
        {"room_buffer_enabled": False, "room_buffer_hours": 72},
        tmp_path,
        launcher=lambda argv: FakeChild(argv),
        clock=lambda: now,
        save_config_cb=lambda _c: None,
        platform_name="win32",
    )
    # Initial retention ran at start; restore old_held and re-test under hold().
    old_unheld2 = _write_segment(tmp_path, now - timedelta(hours=78))
    old_held2 = _write_segment(tmp_path, now - timedelta(hours=76))
    with svc.hold({old_held2}):
        deleted = svc._retention_tick()
    assert deleted == 1
    assert not old_unheld.exists()
    assert not old_held.exists()
    assert not old_unheld2.exists()
    assert old_held2.exists()
    assert recent.exists()
    svc.shutdown()


def test_shutdown_closes_stdin_and_kills_unresponsive_child(tmp_path):
    children: list[FakeChild] = []

    def graceful_launcher(argv):
        c = FakeChild(argv, ignore_stop=False)
        children.append(c)
        return c

    svc = RoomBufferService(
        {"room_buffer_enabled": True},
        tmp_path,
        launcher=graceful_launcher,
        save_config_cb=lambda _c: None,
        platform_name="win32",
    )
    svc.shutdown(timeout=1.0)
    assert children[0].stdin.closed
    assert not children[0].killed

    stubborn: list[FakeChild] = []

    def stubborn_launcher(argv):
        c = FakeChild(argv, ignore_stop=True)
        stubborn.append(c)
        return c

    svc2 = RoomBufferService(
        {"room_buffer_enabled": True},
        tmp_path,
        launcher=stubborn_launcher,
        save_config_cb=lambda _c: None,
        platform_name="win32",
    )
    svc2.shutdown(timeout=0.1)
    assert stubborn[0].killed


def test_disk_full_halts_without_retry_and_resume_restarts(tmp_path):
    spawned: list[FakeChild] = []

    def launcher(argv):
        c = FakeChild(argv)
        spawned.append(c)
        return c

    svc = RoomBufferService(
        {"room_buffer_enabled": True},
        tmp_path,
        launcher=launcher,
        save_config_cb=lambda _c: None,
        platform_name="win32",
    )
    spawned[0].stdout.emit(
        {"event": "error", "code": "disk_full", "message": "Room buffer stopped: disk full"}
    )
    spawned[0].finish(EXIT_WRITE_FAILED)
    _pump()
    assert svc.status().state == "failed"
    assert "disk full" in svc.status().error.lower()
    assert not svc._retry_timer.isActive()

    svc.resume()
    assert len(spawned) == 2
    svc.shutdown()


def test_non_windows_platform_reports_unsupported_and_never_spawns(tmp_path):
    spawned = []
    svc = RoomBufferService(
        {"room_buffer_enabled": True},
        tmp_path,
        launcher=lambda argv: spawned.append(argv),
        save_config_cb=lambda _c: None,
        platform_name="darwin",
    )
    assert not svc.supported
    assert svc.status().state == "unsupported"
    assert spawned == []
    svc.shutdown()


def test_delete_all_stops_worker_before_deleting_and_restarts(tmp_path):
    spawned: list[FakeChild] = []

    def launcher(argv):
        c = FakeChild(argv)
        spawned.append(c)
        return c

    now = datetime(2026, 12, 21, 9, 30, 0, tzinfo=UTC)
    _write_segment(tmp_path, now - timedelta(minutes=30))
    svc = RoomBufferService(
        {"room_buffer_enabled": True},
        tmp_path,
        launcher=launcher,
        save_config_cb=lambda _c: None,
        platform_name="win32",
        clock=lambda: now,
    )
    assert len(spawned) == 1
    assert svc.delete_all() == 1
    assert spawned[0].stdin.closed
    assert len(spawned) == 2
    svc.shutdown()
