"""Supervision, pause, retention and status for the --room-buffer child worker."""

import contextlib
import logging
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from PyQt6.QtCore import QObject, QTimer, pyqtSignal

from audiorecorder.api.discovery import launch_command
from audiorecorder.config import DEFAULTS, save_config
from audiorecorder.roombuffer.protocol import (
    CMD_ROLL,
    CMD_STOP,
    EXIT_DEVICE_MISSING,
    EXIT_STALLED,
    EXIT_STOPPED,
    EXIT_STREAM_FAILED,
    EXIT_WRITE_FAILED,
    WORKER_FLAG,
    format_utc,
    parse_utc,
    utc_now,
)
from audiorecorder.roombuffer.storage import (
    append_event,
    buffer_dir,
    delete_all,
    delete_older_than,
    list_segments,
    read_events,
)

log = logging.getLogger(__name__)

RETRY_DELAY_MS = 5000
RETENTION_INTERVAL_MS = 3600 * 1000
SPEECH_ACTIVITY_DBFS = -45.0
MAX_TIMER_MS = 2_000_000_000


@dataclass(frozen=True)
class Gap:
    at: datetime
    reason: str


@dataclass(frozen=True)
class BufferStatus:
    state: str
    mic: str
    kept_seconds: float
    size_bytes: int
    oldest: datetime | None
    gaps: tuple[Gap, ...]
    paused_until: datetime | None
    last_audio_at: datetime | None
    last_speech_at: datetime | None
    error: str
    started_at: datetime | None = None


def _attach_kill_on_close_job(proc: subprocess.Popen):
    """Bind a Windows child to a Job Object with KILL_ON_JOB_CLOSE (V10)."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.argtypes = (wintypes.LPVOID, wintypes.LPCWSTR)
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.SetInformationJobObject.argtypes = (
            wintypes.HANDLE,
            ctypes.c_int,
            wintypes.LPVOID,
            wintypes.DWORD,
        )
        kernel32.SetInformationJobObject.restype = wintypes.BOOL
        kernel32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
        kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel32.CloseHandle.restype = wintypes.BOOL

        class _IoCounters(ctypes.Structure):
            _fields_ = [(name, ctypes.c_uint64) for name in (
                "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
            )]

        class _BasicLimit(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class _ExtendedLimit(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", _BasicLimit),
                ("IoInfo", _IoCounters),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return None
        info = _ExtendedLimit()
        info.BasicLimitInformation.LimitFlags = 0x00002000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok = kernel32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info))
        if not ok or not kernel32.AssignProcessToJobObject(job, int(proc._handle)):
            kernel32.CloseHandle(job)
            return None
        return job
    except Exception:
        return None


def _close_job_handle(job) -> None:
    if not job or sys.platform != "win32":
        return
    with contextlib.suppress(Exception):
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.CloseHandle(job)


def _worker_argv(folder: Path, mic: str | None, bitrate: int) -> tuple[list[str], str | None]:
    base, cwd = launch_command()
    # Keep python.exe (not pythonw.exe) for source runs so stdin/stdout pipes work reliably.
    if not getattr(sys, "frozen", False) and base and base[0].lower().endswith("pythonw.exe"):
        python_exe = Path(base[0]).with_name("python.exe")
        if python_exe.is_file():
            base = [str(python_exe), *base[1:]]
    argv = [
        *base,
        WORKER_FLAG,
        "--dir",
        str(folder),
        "--mic",
        mic or "",
        "--bitrate",
        str(bitrate),
    ]
    return argv, cwd


def spawn_worker_process(argv: list[str], cwd: str | None = None) -> subprocess.Popen:
    env = {**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"}
    kwargs: dict = {
        "stdin": subprocess.PIPE,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.DEVNULL,
        "text": True,
        "encoding": "utf-8",
        "bufsize": 1,
        "env": env,
        "cwd": cwd,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    proc = subprocess.Popen(argv, **kwargs)
    job = _attach_kill_on_close_job(proc)
    if job is not None:
        proc._room_buffer_job = job
    return proc


class RoomBufferService(QObject):
    """Owns the --room-buffer worker lifecycle, pause state, retention and status."""

    state_changed = pyqtSignal(object)
    level = pyqtSignal(float)
    _worker_event = pyqtSignal(int, object)
    _worker_exited = pyqtSignal(int, int)

    def __init__(
        self,
        config: dict,
        folder: Path | None = None,
        *,
        launcher: Callable[..., object] | None = None,
        clock: Callable[[], datetime] = utc_now,
        save_config_cb: Callable[[dict], None] | None = None,
        platform_name: str | None = None,
        parent: QObject | None = None,
    ):
        super().__init__(parent)
        self._config: dict = config
        self._folder: Path = Path(folder) if folder is not None else buffer_dir()
        self._launcher = launcher
        self._clock: Callable[[], datetime] = clock
        self._save_config: Callable[[dict], None] = (
            save_config if save_config_cb is None else save_config_cb
        )
        self._platform: str = sys.platform if platform_name is None else platform_name
        self._supported: bool = self._platform == "win32"

        self._child = None
        self._generation: int = 0
        self._active_mic_arg: str = ""
        self._active_bitrate: int = 0
        self._running_mic: str = ""
        self._state: str = "off" if self._supported else "unsupported"
        self._error: str = ""
        self._started_at: datetime | None = None
        self._last_audio_at: datetime | None = None
        self._last_speech_at: datetime | None = None
        self._disk_full_halted: bool = False
        self._shutting_down: bool = False

        self._hold_lock = threading.Lock()
        self._held_counts: dict[Path, int] = {}
        self._roll_event = threading.Event()
        self._stdin_lock = threading.Lock()

        self._worker_event.connect(self._on_worker_event)
        self._worker_exited.connect(self._on_worker_exit)

        self._retry_timer = QTimer(self)
        self._retry_timer.setSingleShot(True)
        self._retry_timer.timeout.connect(self._on_retry_timer)

        self._pause_timer = QTimer(self)
        self._pause_timer.setSingleShot(True)
        self._pause_timer.timeout.connect(self._on_pause_expired)

        self._retention_timer = QTimer(self)
        self._retention_timer.setInterval(RETENTION_INTERVAL_MS)
        self._retention_timer.timeout.connect(self._retention_tick)
        self._retention_timer.start()

        self._retention_tick()
        self._schedule_pause_timer()
        self._reconcile()

    @property
    def folder(self) -> Path:
        return self._folder

    @property
    def supported(self) -> bool:
        return self._supported

    def _cfg(self, key: str):
        return self._config.get(key, DEFAULTS[key])

    def _paused_until_dt(self) -> datetime | None:
        raw = self._cfg("room_buffer_paused_until")
        if not isinstance(raw, str) or not raw.strip():
            return None
        try:
            until = parse_utc(raw)
        except ValueError:
            return None
        return until if until > self._clock() else None

    def _is_paused(self) -> bool:
        return self._paused_until_dt() is not None

    def _schedule_pause_timer(self) -> None:
        self._pause_timer.stop()
        until = self._paused_until_dt()
        if until is None:
            return
        remaining_ms = max(1, int((until - self._clock()).total_seconds() * 1000))
        self._pause_timer.start(min(remaining_ms, MAX_TIMER_MS))

    def _on_pause_expired(self) -> None:
        if self._shutting_down:
            return
        until = self._paused_until_dt()
        if until is not None:
            self._schedule_pause_timer()
            return
        if self._config.get("room_buffer_paused_until"):
            self._config["room_buffer_paused_until"] = ""
            with contextlib.suppress(OSError):
                self._save_config(self._config)
        self._reconcile()

    def _on_retry_timer(self) -> None:
        if not self._shutting_down:
            self._reconcile()

    def apply(self, config: dict) -> None:
        """Apply updated settings: start, stop, or respawn when mic/bitrate changed."""
        self._config = config
        if not self._supported or self._shutting_down:
            self._publish()
            return
        self._disk_full_halted = False
        self._schedule_pause_timer()
        enabled = bool(self._cfg("room_buffer_enabled"))
        mic = self._cfg("room_buffer_mic") or ""
        bitrate = int(self._cfg("room_buffer_bitrate"))
        if (
            self._child is not None
            and enabled
            and not self._is_paused()
            and (mic != self._active_mic_arg or bitrate != self._active_bitrate)
        ):
            self._stop_child(reason=None)
        self._reconcile()

    def pause(self, until: datetime) -> None:
        if not self._supported or self._shutting_down:
            return
        self._config["room_buffer_paused_until"] = format_utc(until)
        with contextlib.suppress(OSError):
            self._save_config(self._config)
        self._retry_timer.stop()
        self._schedule_pause_timer()
        self._reconcile()

    def resume(self) -> None:
        if not self._supported or self._shutting_down:
            return
        changed = bool(self._config.get("room_buffer_paused_until"))
        self._config["room_buffer_paused_until"] = ""
        self._disk_full_halted = False
        self._error = ""
        self._pause_timer.stop()
        if changed:
            with contextlib.suppress(OSError):
                self._save_config(self._config)
        self._reconcile()

    def roll(self, timeout: float = 2.0) -> bool:
        """Ask the running worker to flush and close its current segment."""
        if self._child is None:
            return False
        self._roll_event.clear()
        with self._stdin_lock:
            child = self._child
            if child is None or child.stdin is None:
                return False
            try:
                child.stdin.write(f"{CMD_ROLL}\n")
                child.stdin.flush()
            except OSError:
                return False
        return self._roll_event.wait(timeout=timeout)

    @contextmanager
    def hold(self, paths: set[Path]):
        """Pin segment paths so hourly retention and delete_all never remove them (D7)."""
        resolved = [Path(p) for p in paths]
        with self._hold_lock:
            for p in resolved:
                self._held_counts[p] = self._held_counts.get(p, 0) + 1
        try:
            yield
        finally:
            with self._hold_lock:
                for p in resolved:
                    remaining = self._held_counts.get(p, 0) - 1
                    if remaining <= 0:
                        self._held_counts.pop(p, None)
                    else:
                        self._held_counts[p] = remaining

    def _held_paths(self) -> set[Path]:
        with self._hold_lock:
            return set(self._held_counts.keys())

    def delete_all(self) -> int:
        """Stop the worker so Windows releases open handles, then delete unpinned segments (V13)."""
        was_running = self._child is not None
        if was_running:
            self._stop_child(reason=None)
        deleted = delete_all(self._folder, keep=self._held_paths())
        self._disk_full_halted = False
        self._error = ""
        if not self._shutting_down:
            self._reconcile()
        else:
            self._publish()
        return deleted

    def _retention_tick(self) -> int:
        hours = int(self._cfg("room_buffer_hours"))
        cutoff = self._clock() - timedelta(hours=hours)
        return delete_older_than(self._folder, cutoff, keep=self._held_paths())

    def _reconcile(self) -> None:
        if not self._supported:
            self._state = "unsupported"
            self._publish()
            return
        if self._shutting_down:
            return
        enabled = bool(self._cfg("room_buffer_enabled"))
        paused = self._is_paused()
        wanted = enabled and not paused and not self._disk_full_halted
        if wanted:
            if self._child is None:
                self._spawn()
        else:
            if self._child is not None:
                self._stop_child(reason="paused" if paused else "off")
            self._retry_timer.stop()
            if self._disk_full_halted and enabled and not paused:
                self._state = "failed"
            elif not enabled:
                self._state = "off"
                self._error = ""
            elif paused:
                self._state = "paused"
                self._error = ""
            self._publish()

    def _spawn(self) -> None:
        self._retry_timer.stop()
        self._folder.mkdir(parents=True, exist_ok=True)
        mic = self._cfg("room_buffer_mic") or ""
        bitrate = int(self._cfg("room_buffer_bitrate"))
        argv, cwd = _worker_argv(self._folder, mic, bitrate)
        self._generation += 1
        gen = self._generation
        self._active_mic_arg = mic
        self._active_bitrate = bitrate
        self._state = "starting"
        self._error = ""
        self._running_mic = mic
        self._started_at = None

        launcher = spawn_worker_process if self._launcher is None else self._launcher
        try:
            child = launcher(argv, cwd=cwd) if self._launcher is None else launcher(argv)
        except Exception as err:
            log.warning("Failed to start room buffer worker: %s", err)
            self._state = "failed"
            self._error = str(err)
            append_event(self._folder, "failed", self._clock())
            self._retry_timer.start(RETRY_DELAY_MS)
            self._publish()
            return

        self._child = child
        self._publish()
        thread = threading.Thread(
            target=self._read_child,
            args=(gen, child),
            name=f"room-buffer-reader-{gen}",
            daemon=True,
        )
        thread.start()

    def _read_child(self, gen: int, child) -> None:
        stdout = getattr(child, "stdout", None)
        if stdout is not None:
            try:
                for raw in stdout:
                    line = raw.strip()
                    if not line:
                        continue
                    try:
                        import json

                        payload = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(payload, dict):
                        if payload.get("event") == "segment":
                            self._roll_event.set()
                        self._worker_event.emit(gen, payload)
            except OSError:
                pass
        code = child.wait()
        self._roll_event.set()
        self._worker_exited.emit(gen, int(code))

    def _on_worker_event(self, gen: int, payload: dict) -> None:
        if gen != self._generation or self._shutting_down:
            return
        event = payload.get("event")
        if event == "started":
            self._state = "recording"
            self._running_mic = str(payload.get("mic") or self._active_mic_arg)
            self._started_at = self._clock()
            self._error = ""
            self._publish()
        elif event == "segment":
            self._last_audio_at = self._clock()
            self._publish()
        elif event == "gap":
            reason = str(payload.get("reason") or "gap")
            at_raw = payload.get("at")
            try:
                at = parse_utc(at_raw) if isinstance(at_raw, str) else self._clock()
            except ValueError:
                at = self._clock()
            append_event(self._folder, reason, at)
            self._publish()
        elif event == "level":
            dbfs = float(payload.get("dbfs", -128.0))
            now = self._clock()
            self._last_audio_at = now
            if dbfs >= SPEECH_ACTIVITY_DBFS:
                self._last_speech_at = now
            self.level.emit(dbfs)
        elif event == "error":
            self._error = str(payload.get("message") or "Room buffer error")
            if payload.get("code") == "disk_full":
                self._disk_full_halted = True
            self._publish()

    def _on_worker_exit(self, gen: int, code: int) -> None:
        if gen != self._generation:
            return
        child = self._child
        self._child = None
        if child is not None:
            _close_job_handle(getattr(child, "_room_buffer_job", None))
        if self._shutting_down:
            return
        if code == EXIT_STOPPED:
            self._state = "paused" if self._is_paused() else "off"
            self._publish()
            return
        elif code == EXIT_DEVICE_MISSING:
            self._state = "missing"
            self._error = "Microphone not found"
            append_event(self._folder, "missing", self._clock())
            self._retry_timer.start(RETRY_DELAY_MS)
        elif code == EXIT_STREAM_FAILED:
            self._state = "failed"
            self._error = "Could not open microphone"
            append_event(self._folder, "failed", self._clock())
            self._retry_timer.start(RETRY_DELAY_MS)
        elif code == EXIT_STALLED:
            self._state = "failed"
            self._error = "Microphone stream stalled"
            append_event(self._folder, "stalled", self._clock())
            self._retry_timer.start(RETRY_DELAY_MS)
        elif code == EXIT_WRITE_FAILED:
            self._state = "failed"
            self._disk_full_halted = True
            if not self._error:
                self._error = "Room buffer stopped: disk full"
            append_event(self._folder, "disk_full", self._clock())
        else:
            self._state = "failed"
            self._error = f"Worker exited with code {code}"
            append_event(self._folder, "crashed", self._clock())
            self._retry_timer.start(RETRY_DELAY_MS)
        self._publish()

    def _stop_child(self, *, reason: str | None, timeout: float = 2.0) -> None:
        child = self._child
        if child is None:
            return
        self._generation += 1
        self._child = None
        if reason is not None:
            append_event(self._folder, reason, self._clock())
        with self._stdin_lock:
            stdin = getattr(child, "stdin", None)
            if stdin is not None:
                with contextlib.suppress(OSError):
                    stdin.write(f"{CMD_STOP}\n")
                    stdin.flush()
                with contextlib.suppress(OSError):
                    stdin.close()
        deadline = time.monotonic() + timeout
        exited = False
        while time.monotonic() < deadline:
            if child.poll() is not None:
                exited = True
                break
            time.sleep(0.02)
        if not exited:
            with contextlib.suppress(OSError):
                child.kill()
            with contextlib.suppress(Exception):
                child.wait(timeout=1.0)
        _close_job_handle(getattr(child, "_room_buffer_job", None))

    def shutdown(self, timeout: float = 2.0) -> None:
        if self._shutting_down:
            return
        self._shutting_down = True
        self._retry_timer.stop()
        self._pause_timer.stop()
        self._retention_timer.stop()
        self._stop_child(reason=None, timeout=timeout)

    def status(self) -> BufferStatus:
        segments = list_segments(self._folder)
        kept = round(sum(seg.seconds for seg in segments), 3)
        size_bytes = 0
        for seg in segments:
            with contextlib.suppress(OSError):
                size_bytes += seg.path.stat().st_size
            with contextlib.suppress(OSError):
                size_bytes += seg.levels.stat().st_size
        oldest = segments[0].start if segments else None
        events = read_events(self._folder)
        gaps = tuple(Gap(at=ev["at"], reason=ev["reason"]) for ev in events)
        mic = self._running_mic or (self._cfg("room_buffer_mic") or "")
        return BufferStatus(
            state=self._state,
            mic=mic,
            kept_seconds=kept,
            size_bytes=size_bytes,
            oldest=oldest,
            gaps=gaps,
            paused_until=self._paused_until_dt(),
            last_audio_at=self._last_audio_at,
            last_speech_at=self._last_speech_at,
            error=self._error,
            started_at=self._started_at,
        )

    def _publish(self) -> None:
        self.state_changed.emit(self.status())
