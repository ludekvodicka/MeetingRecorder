from types import SimpleNamespace

import pytest
from PyQt6.QtWidgets import QWidget

from audiorecorder.meetings.lifecycle import Lifecycle, Observation
from audiorecorder.ui import main_window
from audiorecorder.ui.main_window import MainWindow


class Tray:
    ActivationReason = main_window.QSystemTrayIcon.ActivationReason

    def __init__(self, icon, parent):
        self.menu = None
        self.visible = False
        self.deleted = False
        self.activation_slots = []
        self.activated = SimpleNamespace(connect=self.activation_slots.append)

    def setContextMenu(self, menu):
        self.menu = menu

    def setToolTip(self, text):
        self.tooltip = text

    def show(self):
        self.visible = True

    def hide(self):
        self.visible = False

    def deleteLater(self):
        self.deleted = True


class Window(QWidget):
    _sync_tray_icon = MainWindow._sync_tray_icon
    _create_tray_icon = MainWindow._create_tray_icon
    _tray_activated = MainWindow._tray_activated
    _update_tray_actions = MainWindow._update_tray_actions
    _update_lifecycle_tray = MainWindow._update_lifecycle_tray
    _start_recording = MainWindow._start_recording
    start_recording = MainWindow.start_recording
    _stop_recording = MainWindow._stop_recording
    _recording_start_blocked = MainWindow._recording_start_blocked

    def __init__(self):
        super().__init__()
        self._dictation_active = False
        self._encoder_queue = []
        self._active_encoders = []
        self._lifecycle = SimpleNamespace(controller=Lifecycle({}), process=lambda: None)
        self.config = {}
        self._tray_icon = None
        self.opened = False
        self.quit_requested = False

    def _show_from_tray(self):
        self.opened = True

    def _quit_from_tray(self):
        self.quit_requested = True


@pytest.fixture
def window(monkeypatch):
    monkeypatch.setattr(main_window.sys, "platform", "darwin")
    monkeypatch.setattr(main_window, "QSystemTrayIcon", Tray)
    window = Window()
    window._sync_tray_icon()
    yield window
    window.deleteLater()


def action(window, text):
    return next(a for a in window._tray_icon.menu.actions() if a.text() == text)


def test_menu_actions_use_the_recording_lifecycle_without_opening_window(window):
    menu = window._tray_icon.menu
    assert [a.text() for a in menu.actions() if not a.isSeparator()] == [
        "Start Recording", "Stop Recording", "Open Meeting Recorder", "Quit Meeting Recorder"
    ]
    menu.aboutToShow.emit()
    window._tray_start.trigger()
    controller = window._lifecycle.controller
    assert controller.state == "starting"
    recording = controller.recording
    window._tray_start.trigger()
    assert controller.recording == recording
    assert len([effect for effect in controller.drain() if effect.kind == "start"]) == 1
    assert controller.origin == "manual"
    assert not window.opened

    controller.started(controller.recording, True)
    window._update_lifecycle_tray("Recording")
    window._tray_stop.trigger()
    assert controller.state == "stopping"
    window._tray_stop.trigger()
    assert len([effect for effect in controller.drain() if effect.kind == "stop"]) == 1
    assert not window.opened
    action(window, "Open Meeting Recorder").trigger()
    assert window.opened
    assert not window.quit_requested
    action(window, "Quit Meeting Recorder").trigger()
    assert window.quit_requested


def test_windows_has_no_tray_until_minimize_to_tray_is_on(monkeypatch):
    monkeypatch.setattr(main_window.sys, "platform", "win32")
    monkeypatch.setattr(main_window, "QSystemTrayIcon", Tray)
    window = Window()
    window._sync_tray_icon()
    assert window._tray_icon is None

    window.config["minimize_to_tray"] = True
    window._sync_tray_icon()
    tray = window._tray_icon
    assert tray.visible
    assert tray.tooltip == "Meeting Recorder"
    [slot] = tray.activation_slots
    slot(Tray.ActivationReason.Context)
    assert not window.opened
    slot(Tray.ActivationReason.Trigger)
    assert window.opened

    window.config["minimize_to_tray"] = False
    window._sync_tray_icon()
    assert window._tray_icon is None
    assert not tray.visible
    assert tray.deleted
    window.deleteLater()


def test_macos_keeps_its_tray_without_the_setting_and_opens_only_from_the_menu(window):
    window._sync_tray_icon()
    assert window._tray_icon.visible
    assert not window._tray_icon.activation_slots


@pytest.mark.parametrize(
    "state,start,stop",
    [
        ("idle", True, False),
        ("start-pending", True, False),
        ("starting", False, False),
        ("recording", False, True),
        ("end-grace", False, True),
        ("stop-pending", False, True),
        ("stopping", False, False),
        ("capture-unresolved", False, False),
    ],
)
def test_menu_follows_manual_and_automatic_recording_states(window, state, start, stop):
    window._lifecycle.controller.state = state
    window._update_lifecycle_tray(state)
    assert window._tray_start.isEnabled() == start
    assert window._tray_stop.isEnabled() == stop
    assert all(action.isVisible() for action in window._tray_icon.menu.actions())


@pytest.mark.parametrize("blocker", ["dictation", "encoders", "closing"])
def test_opening_menu_refreshes_start_availability(window, blocker):
    window._update_tray_actions()
    assert window._tray_start.isEnabled()
    if blocker == "dictation":
        window._dictation_active = True
    elif blocker == "encoders":
        window._encoder_queue = [object(), object()]
        window._active_encoders = [object()]
    else:
        window._lifecycle.controller.closing = True
    window._tray_icon.menu.aboutToShow.emit()
    assert not window._tray_start.isEnabled()


def test_start_menu_takes_over_an_automatic_countdown_once(window):
    controller = window._lifecycle.controller
    controller.configure({"meeting_detection": True, "automatic_recording": True})
    now = [100.0]
    controller.clock = lambda: now[0]
    for timestamp in (100.0, 101.0):
        now[0] = timestamp
        controller.observe([
            Observation("call", "test", "active", timestamp, auto_start=True, observable=True)
        ])
    assert controller.state == "start-pending"
    controller.drain()

    window._tray_icon.menu.aboutToShow.emit()
    window._tray_start.trigger()
    window._tray_start.trigger()
    effects = controller.drain()
    assert controller.state == "starting"
    assert controller.origin == "manual"
    assert len([effect for effect in effects if effect.kind == "withdraw"]) == 1
    assert len([effect for effect in effects if effect.kind == "start"]) == 1


def test_start_rechecks_capacity_after_menu_opens(window):
    window._tray_icon.menu.aboutToShow.emit()
    assert window._tray_start.isEnabled()
    window._encoder_queue = [object(), object(), object()]
    window._tray_start.trigger()
    assert window._lifecycle.controller.state == "idle"
    assert not window._lifecycle.controller.drain()


def test_windows_tray_exists_when_buffer_enabled_with_dynamic_actions_and_tooltip(monkeypatch):
    from datetime import UTC, datetime

    from PyQt6.QtWidgets import QApplication

    from audiorecorder.roombuffer.service import BufferStatus

    monkeypatch.setattr(main_window.sys, "platform", "win32")
    monkeypatch.setattr(main_window, "QSystemTrayIcon", Tray)
    monkeypatch.setattr(main_window, "_is_tray_available", lambda: True)

    state_box = [
        BufferStatus(
            state="recording",
            mic="Room Microphone",
            kept_seconds=(2 * 24 + 14) * 3600,
            size_bytes=600_000_000,
            oldest=None,
            gaps=(),
            paused_until=None,
            last_audio_at=None,
            last_speech_at=None,
            error="",
        )
    ]
    saved_calls = []
    paused_calls = []
    resumed_calls = []

    window = Window()
    window._room_buffer = SimpleNamespace(
        status=lambda: state_box[0],
        pause=paused_calls.append,
        resume=lambda: resumed_calls.append(True),
    )
    window._buffer_item = SimpleNamespace(
        save_last=lambda m, notify_tray=False: saved_calls.append((m, notify_tray)),
        pause_one_hour=lambda: paused_calls.append("1h"),
        resume_now=lambda: resumed_calls.append(True),
    )
    try:
        # Off -> no tray, quitOnLastWindowClosed is True.
        window.config["minimize_to_tray"] = False
        window.config["room_buffer_enabled"] = False
        window._sync_tray_icon()
        assert window._tray_icon is None
        assert QApplication.instance().quitOnLastWindowClosed() is True

        # Buffer on -> tray exists even without minimize_to_tray, quitOnLastWindowClosed is False.
        window.config["room_buffer_enabled"] = True
        window._sync_tray_icon()
        assert window._tray_icon is not None
        assert window._tray_icon.visible
        assert QApplication.instance().quitOnLastWindowClosed() is False
        assert window._tray_icon.tooltip == "Meeting Recorder · room buffer recording"

        # Lifecycle 200 ms tick composes buffer state into tooltip instead of overwriting it (V7).
        window._update_lifecycle_tray("Idle")
        assert window._tray_icon.tooltip == "Meeting Recorder · room buffer recording"
        window._update_lifecycle_tray("Recording")
        assert window._tray_icon.tooltip == "Meeting Recorder · Recording · room buffer recording"

        texts = [a.text() for a in window._tray_icon.menu.actions() if not a.isSeparator()]
        assert texts == [
            "Start Recording",
            "Stop Recording",
            "Room buffer: recording, 2 d 14 h",
            "Save last 15 minutes",
            "Save last 30 minutes",
            "Save last 60 minutes",
            "Pause for 1 hour",
            "Open Meeting Recorder",
            "Quit Meeting Recorder",
        ]
        assert all(a.isVisible() for a in window._tray_icon.menu.actions())

        action(window, "Save last 15 minutes").trigger()
        assert saved_calls == [(15, True)]
        action(window, "Pause for 1 hour").trigger()
        assert paused_calls == ["1h"]

        # Paused -> menu switches to Resume now.
        until = datetime(2026, 12, 21, 14, 30, tzinfo=UTC)
        state_box[0] = BufferStatus(
            state="paused",
            mic="Room Microphone",
            kept_seconds=3600,
            size_bytes=10_000_000,
            oldest=None,
            gaps=(),
            paused_until=until,
            last_audio_at=None,
            last_speech_at=None,
            error="",
        )
        window._tray_icon.menu.aboutToShow.emit()
        action(window, "Resume now").trigger()
        assert len(resumed_calls) == 1

        # Halted on disk full / failed -> menu also offers Resume now (V13).
        state_box[0] = BufferStatus(
            state="failed",
            mic="Room Microphone",
            kept_seconds=3600,
            size_bytes=10_000_000,
            oldest=None,
            gaps=(),
            paused_until=None,
            last_audio_at=None,
            last_speech_at=None,
            error="disk full",
        )
        window._tray_icon.menu.aboutToShow.emit()
        action(window, "Resume now").trigger()
        assert len(resumed_calls) == 2

        # Buffer off again -> tray disappears cleanly.
        window.config["room_buffer_enabled"] = False
        window._sync_tray_icon()
        assert window._tray_icon is None
        assert QApplication.instance().quitOnLastWindowClosed() is True
    finally:
        window.deleteLater()


def test_tray_retry_on_windows_recovers_and_falls_back_to_showing_window(monkeypatch):
    monkeypatch.setattr(main_window.sys, "platform", "win32")
    monkeypatch.setattr(main_window, "QSystemTrayIcon", Tray)

    available = [False]
    monkeypatch.setattr(main_window, "_is_tray_available", lambda: available[0])

    window = Window()
    window.config["room_buffer_enabled"] = True
    window._background_launch = True
    try:
        window._sync_tray_icon()
        assert window._tray_icon is None
        assert window._tray_retry_timer is not None
        assert window._tray_retry_timer.isActive()

        # Becomes available before 30 s -> tray created, retry timer stopped.
        available[0] = True
        main_window._on_tray_retry_tick(window)
        assert window._tray_icon is not None
        assert not window._tray_retry_timer.isActive()
        assert not window.opened

        # Reset and exhaust all 30 attempts -> raises window on --background launch (V11).
        window._tray_icon = None
        available[0] = False
        window._sync_tray_icon()
        for _ in range(main_window.TRAY_RETRY_MAX_ATTEMPTS):
            main_window._on_tray_retry_tick(window)
        assert window._tray_icon is None
        assert not window._tray_retry_timer.isActive()
        assert window.opened
    finally:
        main_window._stop_tray_retry(window)
        window.deleteLater()
