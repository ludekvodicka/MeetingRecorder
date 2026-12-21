from datetime import UTC, datetime, timedelta
from pathlib import Path

from PyQt6.QtCore import QObject, pyqtSignal

from audiorecorder.roombuffer.clips import ClipJob, ClipRequest
from audiorecorder.roombuffer.service import BufferStatus, Gap
from audiorecorder.ui.room_buffer_status import RoomBufferStatusItem


class FakeService(QObject):
    state_changed = pyqtSignal(object)

    def __init__(self, status: BufferStatus, clock):
        super().__init__()
        self._status = status
        self._clock = clock
        self.paused_until = []
        self.resumed = 0

    def status(self) -> BufferStatus:
        return self._status

    def emit_status(self, status: BufferStatus) -> None:
        self._status = status
        self.state_changed.emit(status)

    def pause(self, until: datetime) -> None:
        self.paused_until.append(until)

    def resume(self) -> None:
        self.resumed += 1


class FakeClips(QObject):
    job_changed = pyqtSignal(object)

    def __init__(self):
        super().__init__()
        self.submitted: list[ClipRequest] = []
        self._next_id = 1

    def submit(self, request: ClipRequest) -> ClipJob:
        self.submitted.append(request)
        job = ClipJob(id=f"job-{self._next_id}", state="queued", request=request)
        self._next_id += 1
        return job


def _status(
    state: str,
    *,
    kept_seconds: float = 0.0,
    size_bytes: int = 0,
    mic: str = "Room Microphone",
    paused_until: datetime | None = None,
    gaps: tuple[Gap, ...] = (),
    error: str = "",
) -> BufferStatus:
    return BufferStatus(
        state=state,
        mic=mic,
        kept_seconds=kept_seconds,
        size_bytes=size_bytes,
        oldest=None,
        gaps=gaps,
        paused_until=paused_until,
        last_audio_at=None,
        last_speech_at=None,
        error=error,
    )


def _action_by_text(menu, text):
    return next(a for a in menu.actions() if a.text() == text)


def test_states_rendering_and_visibility():
    now = datetime(2026, 12, 21, 13, 30, tzinfo=UTC)
    service = FakeService(
        _status("recording", kept_seconds=(2 * 24 + 14) * 3600, size_bytes=612_000_000),
        clock=lambda: now,
    )
    clips = FakeClips()
    item = RoomBufferStatusItem(
        service, clips, lambda: None, config_getter=lambda: {"room_buffer_hours": 72}
    )
    try:
        assert not item.isHidden()
        assert item.dot_tint == "accent"
        assert item.text() == "Room buffer · 2 d 14 h"

        until = datetime(2026, 12, 21, 14, 30, tzinfo=UTC)
        expected_local = until.astimezone().strftime("%H:%M")
        service.emit_status(_status("paused", paused_until=until))
        assert not item.isHidden()
        assert item.dot_tint is None
        assert item.text() == f"Room buffer paused until {expected_local}"

        service.emit_status(_status("missing"))
        assert not item.isHidden()
        assert item.dot_tint == "warning"
        assert item.text() == "Room buffer: microphone missing"

        service.emit_status(_status("failed", error="disk full"))
        assert not item.isHidden()
        assert item.dot_tint == "error"
        assert item.text() == "Room buffer stopped: disk full"

        service.emit_status(_status("off"))
        assert item.isHidden()

        service.emit_status(_status("unsupported"))
        assert item.isHidden()
    finally:
        item.deleteLater()


def test_save_last_15_minutes_submits_menu_clip_and_reports_progress():
    now = datetime(2026, 12, 21, 13, 30, tzinfo=UTC)
    service = FakeService(_status("recording", kept_seconds=3600), clock=lambda: now)
    clips = FakeClips()
    messages = []
    tray_notices = []
    item = RoomBufferStatusItem(
        service,
        clips,
        lambda: None,
        on_message=lambda text, ms: messages.append((text, ms)),
        on_tray_notify=lambda title, body: tray_notices.append((title, body)),
    )
    try:
        menu = item.build_menu()
        try:
            _action_by_text(menu, "Save last 15 minutes").trigger()
        finally:
            menu.deleteLater()

        assert len(clips.submitted) == 1
        req = clips.submitted[0]
        assert req.last == timedelta(minutes=15)
        assert req.origin == "menu"
        assert messages[0][0] == "Saving last 15 minutes…"

        done_job = ClipJob(
            id="job-1",
            state="done",
            request=req,
            recording=Path("2026-12-21 13-15-00 - Room.m4a"),
        )
        clips.job_changed.emit(done_job)
        assert messages[-1][0] == "Saved: 2026-12-21 13-15-00 - Room.m4a"
        assert tray_notices == []

        # Tray save emits tray notification on completion or failure (V17).
        tray_job = item.save_last(30, notify_tray=True)
        tray_job.state = "failed"
        tray_job.error = "No speech in range"
        clips.job_changed.emit(tray_job)
        assert tray_notices == [("Room buffer", "Save failed: No speech in range")]
    finally:
        item.deleteLater()


def test_pause_for_one_hour_and_resume_when_paused_or_failed():
    now = datetime(2026, 12, 21, 13, 30, tzinfo=UTC)
    service = FakeService(_status("recording", kept_seconds=3600), clock=lambda: now)
    clips = FakeClips()
    opened = []
    item = RoomBufferStatusItem(service, clips, lambda: opened.append(True))
    try:
        menu = item.build_menu()
        try:
            texts = [a.text() for a in menu.actions() if not a.isSeparator()]
            assert "Pause for 1 hour" in texts
            assert "Resume now" not in texts
            _action_by_text(menu, "Pause for 1 hour").trigger()
            _action_by_text(menu, "Room buffer settings…").trigger()
        finally:
            menu.deleteLater()

        assert service.paused_until == [now + timedelta(hours=1)]
        assert opened == [True]

        # While paused -> Resume now.
        service.emit_status(_status("paused", paused_until=now + timedelta(hours=1)))
        menu = item.build_menu()
        try:
            _action_by_text(menu, "Resume now").trigger()
        finally:
            menu.deleteLater()
        assert service.resumed == 1

        # While halted on disk full / failed -> Resume now (V13).
        service.emit_status(_status("failed", error="disk full"))
        menu = item.build_menu()
        try:
            _action_by_text(menu, "Resume now").trigger()
        finally:
            menu.deleteLater()
        assert service.resumed == 2
    finally:
        item.deleteLater()


def test_item_stays_blue_during_call_recording_and_sits_before_browser_agent(
    monkeypatch, tmp_path
):
    from audiorecorder.ui import main_window as mw

    monkeypatch.setattr(mw.sys, "platform", "win32")
    # mw.sys is the shared sys module, so the window would also build the Windows slide
    # source, which needs ctypes.WinDLL, on the Linux and macOS builders.
    monkeypatch.setattr(mw, "create_slide_source", lambda: (None, "Windows only"))
    window = mw.MainWindow(
        {
            "output_dir": str(tmp_path),
            "meeting_detection": False,
            "room_buffer_enabled": True,
        }
    )
    try:
        st = _status("recording", kept_seconds=7200, size_bytes=22_000_000)
        window._buffer_item._render(st)
        # Simulate a call recording becoming active: room buffer stays blue (accent).
        window._is_recording = True
        window._state_card.set_state("recording", recording_line="Recording system audio")
        assert window._buffer_item.dot_tint == "accent"
        assert "rec" not in window._buffer_item.styleSheet()

        # RoomBufferStatusItem sits before Browser Agent in the status bar (V15).
        browser_widget = window._browser_status_label.parentWidget()
        window.show()
        from PyQt6.QtWidgets import QApplication

        QApplication.processEvents()
        assert window._buffer_item.geometry().x() < browser_widget.geometry().x()
    finally:
        window._quitting = True
        window.close()
        window.deleteLater()
