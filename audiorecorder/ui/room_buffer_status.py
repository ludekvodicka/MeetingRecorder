"""Status-bar item and menu for the always-on room buffer."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtWidgets import QFrame, QHBoxLayout, QLabel, QMenu, QSizePolicy, QWidget

from audiorecorder.config import DEFAULTS
from audiorecorder.roombuffer.clips import ClipJob, ClipRequest
from audiorecorder.roombuffer.protocol import utc_now
from audiorecorder.roombuffer.service import BufferStatus
from audiorecorder.ui import theme
from audiorecorder.ui.widgets import Dot, IconLabel

SAVE_PRESETS_MINUTES = (15, 30, 60)
REFRESH_INTERVAL_MS = 30_000


def format_kept_duration(seconds: float) -> str:
    total_minutes = max(0, int(seconds // 60))
    days, rem_min = divmod(total_minutes, 24 * 60)
    hours, minutes = divmod(rem_min, 60)
    if days > 0:
        return f"{days} d {hours} h" if hours else f"{days} d"
    if hours > 0:
        return f"{hours} h {minutes} m" if minutes else f"{hours} h"
    return f"{minutes} m"


def format_size(size_bytes: int) -> str:
    if size_bytes >= 1_000_000_000:
        return f"{size_bytes / 1_000_000_000:.1f} GB"
    if size_bytes >= 1_000_000:
        return f"{round(size_bytes / 1_000_000)} MB"
    if size_bytes >= 1_000:
        return f"{round(size_bytes / 1_000)} KB"
    return f"{size_bytes} B"


def can_resume(status: BufferStatus) -> bool:
    """Resume is available while paused or after a disk-full / failure halt (V13)."""
    return status.state in ("paused", "failed")


def tray_status_label(status: BufferStatus) -> str:
    if status.state == "recording":
        return f"Room buffer: recording, {format_kept_duration(status.kept_seconds)}"
    elif status.state == "starting":
        return "Room buffer: starting"
    elif status.state == "paused":
        if status.paused_until is not None:
            until = status.paused_until.astimezone().strftime("%H:%M")
            return f"Room buffer: paused until {until}"
        return "Room buffer: paused"
    elif status.state == "missing":
        return "Room buffer: microphone missing"
    elif status.state == "failed":
        return f"Room buffer: {status.error}" if status.error else "Room buffer: stopped"
    elif status.state == "off":
        return "Room buffer: off"
    elif status.state == "unsupported":
        return "Room buffer: unavailable"
    else:
        raise ValueError(f"unknown room buffer state: {status.state}")


def tray_tooltip_fragment(status: BufferStatus) -> str | None:
    if status.state == "recording":
        return "room buffer recording"
    elif status.state == "starting":
        return "room buffer starting"
    elif status.state == "paused":
        return "room buffer paused"
    elif status.state == "missing":
        return "room buffer microphone missing"
    elif status.state == "failed":
        return "room buffer stopped"
    elif status.state in ("off", "unsupported"):
        return None
    else:
        raise ValueError(f"unknown room buffer state: {status.state}")


def _menu_heading(status: BufferStatus) -> str:
    if status.state == "recording":
        return "Room buffer · recording"
    elif status.state == "starting":
        return "Room buffer · starting"
    elif status.state == "paused":
        return "Room buffer · paused"
    elif status.state == "missing":
        return "Room buffer · microphone missing"
    elif status.state == "failed":
        return "Room buffer · stopped"
    elif status.state == "off":
        return "Room buffer · off"
    elif status.state == "unsupported":
        return "Room buffer · unavailable"
    else:
        raise ValueError(f"unknown room buffer state: {status.state}")


def _detail_line(status: BufferStatus, retention_hours: int) -> str:
    if status.kept_seconds <= 0 and status.size_bytes <= 0:
        return "No audio kept yet"
    parts = [
        f"Kept {format_kept_duration(status.kept_seconds)} of {retention_hours} h",
        format_size(status.size_bytes),
    ]
    if status.gaps:
        noun = "gap" if len(status.gaps) == 1 else "gaps"
        parts.append(f"{len(status.gaps)} {noun} ({status.gaps[-1].reason})")
    return " · ".join(parts)


def populate_tray_buffer_actions(
    menu: QMenu,
    status: BufferStatus,
    *,
    on_save: Callable[[int], None],
    on_pause: Callable[[], None],
    on_resume: Callable[[], None],
) -> None:
    """Append the room-buffer section into an existing tray menu."""
    header = menu.addAction(tray_status_label(status))
    header.setEnabled(False)
    for minutes in SAVE_PRESETS_MINUTES:
        menu.addAction(
            f"Save last {minutes} minutes",
            lambda _checked=False, m=minutes: on_save(m),
        )
    if can_resume(status):
        menu.addAction("Resume now", on_resume)
    else:
        menu.addAction("Pause for 1 hour", on_pause)


class RoomBufferStatusItem(QFrame):
    """Clickable status-bar pill showing room-buffer state with quick save/pause actions."""

    def __init__(
        self,
        service,
        clips,
        open_settings: Callable[[], None],
        *,
        config_getter: Callable[[], dict] | None = None,
        on_message: Callable[[str, int], None] | None = None,
        on_tray_notify: Callable[[str, str], None] | None = None,
        clock: Callable[[], datetime] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._service = service
        self._clips = clips
        self._open_settings = open_settings
        self._config_getter = config_getter or (lambda: {})
        self._on_message = on_message
        self._on_tray_notify = on_tray_notify
        self._clock = clock
        self._status: BufferStatus = service.status()
        self._dot_tint: str | None = None
        # job_id -> [minutes, notify_tray, tray_notified]
        self._menu_jobs: dict[str, list] = {}

        self.setObjectName("roomBufferStatus")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)

        row = QHBoxLayout(self)
        row.setContentsMargins(8, 0, 8, 0)
        row.setSpacing(6)
        self._dot = Dot("accent", 8)
        self._pause_icon = IconLabel("circle-pause", "text.secondary", 12)
        self._pause_icon.setVisible(False)
        self._label = QLabel()
        row.addWidget(self._dot)
        row.addWidget(self._pause_icon)
        row.addWidget(self._label)

        service.state_changed.connect(self._render)
        clips.job_changed.connect(self._on_job_changed)
        theme.notifier.changed.connect(self._restyle)

        self._refresh_timer = QTimer(self)
        self._refresh_timer.setInterval(REFRESH_INTERVAL_MS)
        self._refresh_timer.timeout.connect(self.refresh)
        self._refresh_timer.start()

        self._render(self._status)

    @property
    def state(self) -> str:
        return self._status.state

    @property
    def dot_tint(self) -> str | None:
        return self._dot_tint

    def text(self) -> str:
        return self._label.text()

    def refresh(self) -> None:
        self._render(self._service.status())

    def _now(self) -> datetime:
        if self._clock is not None:
            return self._clock()
        service_clock = getattr(self._service, "_clock", None)
        if callable(service_clock):
            return service_clock()
        return utc_now()

    def _retention_hours(self) -> int:
        return int(
            self._config_getter().get("room_buffer_hours", DEFAULTS["room_buffer_hours"])
        )

    def _restyle(self) -> None:
        self._render(self._status)

    def _render(self, status: BufferStatus) -> None:
        self._status = status
        state = status.state
        if state in ("off", "unsupported"):
            self._dot_tint = None
            self.setVisible(False)
            return

        if state == "recording":
            bg = theme.token("bg.selected")
            border = theme.token("accent.border")
            fg = theme.token("text.primary")
            self._dot_tint = "accent"
            self._dot.set_tint("accent")
            self._dot.setVisible(True)
            self._pause_icon.setVisible(False)
            label = f"Room buffer · {format_kept_duration(status.kept_seconds)}"
        elif state == "starting":
            bg = theme.token("bg.selected")
            border = theme.token("accent.border")
            fg = theme.token("text.primary")
            self._dot_tint = "accent"
            self._dot.set_tint("accent")
            self._dot.setVisible(True)
            self._pause_icon.setVisible(False)
            label = "Room buffer · starting"
        elif state == "paused":
            bg = theme.token("bg.raised")
            border = theme.token("border.default")
            fg = theme.token("text.secondary")
            self._dot_tint = None
            self._dot.setVisible(False)
            self._pause_icon.set_icon("circle-pause", "text.secondary")
            self._pause_icon.setVisible(True)
            if status.paused_until is not None:
                until = status.paused_until.astimezone().strftime("%H:%M")
                label = f"Room buffer paused until {until}"
            else:
                label = "Room buffer paused"
        elif state == "missing":
            bg = theme.token("warning.soft")
            border = theme.token("warning.border")
            fg = theme.token("warning")
            self._dot_tint = "warning"
            self._dot.set_tint("warning")
            self._dot.setVisible(True)
            self._pause_icon.setVisible(False)
            label = "Room buffer: microphone missing"
        elif state == "failed":
            bg = theme.token("error.soft")
            border = theme.token("error.border")
            fg = theme.token("error")
            self._dot_tint = "error"
            self._dot.set_tint("error")
            self._dot.setVisible(True)
            self._pause_icon.setVisible(False)
            err = status.error.strip()
            if err.lower().startswith("room buffer"):
                label = err
            elif err:
                label = f"Room buffer stopped: {err}"
            else:
                label = "Room buffer stopped"
        else:
            raise ValueError(f"unknown room buffer state: {state}")

        self._label.setText(label)
        self.setStyleSheet(
            f"QFrame#roomBufferStatus {{ background-color: {bg}; border: 1px solid {border};"
            " border-radius: 4px; min-height: 20px; max-height: 20px; }"
            f" QFrame#roomBufferStatus QLabel {{ color: {fg}; font-size: 11px;"
            " background: transparent; }"
        )
        tooltip_lines = [
            _menu_heading(status),
            status.mic or "Default microphone",
            _detail_line(status, self._retention_hours()),
        ]
        if state == "failed" and status.error:
            tooltip_lines.append(status.error)
        self.setToolTip("\n".join(tooltip_lines))
        self.setVisible(True)

    def build_menu(self) -> QMenu:
        status = self._service.status()
        self._render(status)
        menu = QMenu(self)

        title_action = menu.addAction(_menu_heading(status))
        title_action.setEnabled(False)
        mic_action = menu.addAction(status.mic or "Default microphone")
        mic_action.setEnabled(False)
        detail_action = menu.addAction(_detail_line(status, self._retention_hours()))
        detail_action.setEnabled(False)
        if status.state == "failed" and status.error:
            err_action = menu.addAction(status.error)
            err_action.setEnabled(False)

        menu.addSeparator()
        for minutes in SAVE_PRESETS_MINUTES:
            menu.addAction(
                f"Save last {minutes} minutes",
                lambda _checked=False, m=minutes: self.save_last(m),
            )

        menu.addSeparator()
        if can_resume(status):
            menu.addAction("Resume now", self.resume_now)
        else:
            menu.addAction("Pause for 1 hour", self.pause_one_hour)
        menu.addAction("Room buffer settings…", self._open_settings)
        return menu

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            menu = self.build_menu()
            pos = self.mapToGlobal(self.rect().topLeft())
            menu.exec(pos)
            menu.deleteLater()
            return
        super().mousePressEvent(event)

    def save_last(self, minutes: int, *, notify_tray: bool = False) -> ClipJob:
        job = self._clips.submit(
            ClipRequest(last=timedelta(minutes=minutes), origin="menu")
        )
        self._menu_jobs[job.id] = [minutes, notify_tray, False]
        self._emit_message(f"Saving last {minutes} minutes…", 5000)
        return job

    def pause_one_hour(self) -> None:
        self._service.pause(self._now() + timedelta(hours=1))

    def resume_now(self) -> None:
        self._service.resume()

    def _emit_message(self, text: str, timeout: int = 5000) -> None:
        if self._on_message is not None:
            self._on_message(text, timeout)

    def _notify_tray(self, title: str, message: str) -> None:
        if self._on_tray_notify is not None:
            self._on_tray_notify(title, message)

    def _on_job_changed(self, job: ClipJob) -> None:
        entry = self._menu_jobs.get(job.id)
        if entry is None:
            return
        _minutes, notify_tray, already_notified = entry
        name = job.recording.name if job.recording is not None else "room clip"

        if job.state in ("queued", "cutting"):
            return
        elif job.state == "transcribing":
            self._emit_message(f"Saved: {name} (transcribing…)", 5000)
            if notify_tray and not already_notified:
                entry[2] = True
                self._notify_tray("Room buffer", f"Saved: {name}")
        elif job.state == "done":
            self._menu_jobs.pop(job.id, None)
            self._emit_message(f"Saved: {name}", 5000)
            if notify_tray and not already_notified:
                self._notify_tray("Room buffer", f"Saved: {name}")
        elif job.state == "no_speech":
            self._menu_jobs.pop(job.id, None)
            self._emit_message(f"Saved (no speech): {name}", 5000)
            if notify_tray and not already_notified:
                self._notify_tray("Room buffer", f"Saved (no speech): {name}")
        elif job.state == "failed":
            self._menu_jobs.pop(job.id, None)
            self._emit_message(f"Room buffer save failed: {job.error}", 8000)
            if notify_tray:
                self._notify_tray("Room buffer", f"Save failed: {job.error}")
        else:
            raise ValueError(f"unknown clip job state: {job.state}")
