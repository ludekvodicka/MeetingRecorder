from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from PyQt6.QtWidgets import QMessageBox

from audiorecorder.roombuffer.service import BufferStatus, Gap
from audiorecorder.ui import main_window as main_window_module
from audiorecorder.ui import settings_dialog as settings_module
from audiorecorder.ui import theme
from audiorecorder.ui.main_window import MainWindow
from audiorecorder.ui.settings_dialog import SettingsDialog


class FakeDevice:
    def __init__(self, name):
        self.name = name


class FakeBackend:
    mics = [FakeDevice("Room Microphone"), FakeDevice("Headset Microphone")]

    def list_system_sources(self):
        return []

    def list_microphones(self):
        return list(self.mics)

    def close(self):
        pass


class FakeRoomBuffer:
    def __init__(self, folder, status=None):
        self.folder = folder
        self._status = status or BufferStatus(
            state="off",
            mic="",
            kept_seconds=0.0,
            size_bytes=0,
            oldest=None,
            gaps=(),
            paused_until=None,
            last_audio_at=None,
            last_speech_at=None,
            error="",
            started_at=None,
        )
        self.deleted_calls = 0

    def status(self):
        return self._status

    def delete_all(self):
        self.deleted_calls += 1
        self._status = BufferStatus(
            state=self._status.state,
            mic=self._status.mic,
            kept_seconds=0.0,
            size_bytes=0,
            oldest=None,
            gaps=(),
            paused_until=self._status.paused_until,
            last_audio_at=self._status.last_audio_at,
            last_speech_at=self._status.last_speech_at,
            error="",
            started_at=self._status.started_at,
        )
        return 2


def _make_dialog(monkeypatch, tmp_path, *, platform="win32", config=None, room_buffer=None):
    monkeypatch.setattr(settings_module, "create_backend", FakeBackend)
    monkeypatch.setattr(settings_module.secrets, "has_stored_key", lambda: False)
    monkeypatch.setattr(settings_module.sys, "platform", platform)
    monkeypatch.setattr(settings_module.macos_login, "login_item_registered", lambda: False)
    base = {
        "output_dir": str(tmp_path),
        "language": "en",
        "translation_target": "en",
    }
    if config:
        base.update(config)
    return SettingsDialog(base, room_buffer=room_buffer)


def test_warning_border_token_in_both_themes():
    for theme_name in ("dark", "light"):
        assert "warning.border" in theme.TOKENS[theme_name]
        css = theme.stylesheet(theme_name)
        assert "@warning.border" not in css


def test_defaults_show_room_buffer_tab_at_index_3_with_fields_disabled(monkeypatch, tmp_path):
    buf = FakeRoomBuffer(tmp_path / "buf")
    dialog = _make_dialog(monkeypatch, tmp_path, platform="win32", room_buffer=buf)
    try:
        tab_names = [dialog._tabs.tabText(i) for i in range(dialog._tabs.count())]
        assert tab_names == ["General", "Readiness", "Slides", "Room buffer", "AI agents"]
        assert not dialog._room_buffer_enabled.isChecked()
        assert not dialog._room_buffer_mic.isEnabled()
        assert not dialog._room_buffer_hours.isEnabled()
        assert not dialog._room_buffer_bitrate.isEnabled()
        assert not dialog._room_buffer_silence.isEnabled()
        assert dialog._room_buffer_mic.itemText(0) == "Default"
        assert dialog._room_buffer_mic.itemData(0) is None
        assert dialog._room_buffer_hours.value() == 2
        assert dialog._room_buffer_bitrate.currentData() == 24000
        assert dialog._room_buffer_silence.value() == 3
        assert "22 MB" in dialog._room_buffer_size_hint.text()
    finally:
        dialog.deleteLater()


def test_enabling_and_saving_persists_keys_and_mainwindow_calls_apply_once(monkeypatch, tmp_path):
    buf = FakeRoomBuffer(tmp_path / "buf")
    dialog = _make_dialog(monkeypatch, tmp_path, platform="win32", room_buffer=buf)
    try:
        dialog._room_buffer_enabled.setChecked(True)
        assert dialog._room_buffer_mic.isEnabled()
        assert dialog._room_buffer_hours.isEnabled()
        assert dialog._room_buffer_bitrate.isEnabled()
        assert dialog._room_buffer_silence.isEnabled()

        mic_idx = dialog._room_buffer_mic.findData("Room Microphone")
        assert mic_idx >= 1
        dialog._room_buffer_mic.setCurrentIndex(mic_idx)
        dialog._room_buffer_hours.setValue(48)
        br_idx = dialog._room_buffer_bitrate.findData(32000)
        dialog._room_buffer_bitrate.setCurrentIndex(br_idx)
        dialog._room_buffer_silence.setValue(5)
        dialog._save_and_close()

        saved = dialog.get_config()
        assert saved["room_buffer_enabled"] is True
        assert saved["room_buffer_mic"] == "Room Microphone"
        assert saved["room_buffer_hours"] == 48
        assert saved["room_buffer_bitrate"] == 32000
        assert saved["room_buffer_silence_minutes"] == 5
    finally:
        dialog.deleteLater()

    # Verify MainWindow._open_settings passes room_buffer and invokes apply() once on accept.
    applied = []
    received_kwargs = {}

    class StubDialog:
        def __init__(self, cfg, parent=None, **kwargs):
            received_kwargs.update(kwargs)
            self._cfg = dict(cfg, room_buffer_enabled=True, room_buffer_hours=48)

        def exec(self):
            return True

        def get_config(self):
            return self._cfg

    monkeypatch.setattr(main_window_module, "SettingsDialog", StubDialog)
    monkeypatch.setattr(main_window_module, "save_config", lambda _cfg: None)
    stub_window = SimpleNamespace(
        config={"output_dir": str(tmp_path), "room_buffer_enabled": False},
        _browser_agent=None,
        _native_meeting_detector=None,
        _lifecycle=None,
        _api=SimpleNamespace(configure=lambda _c: None),
        _room_buffer=SimpleNamespace(apply=lambda cfg: applied.append(dict(cfg))),
        _slides=None,
        _refresh_list=lambda: None,
        _sync_tray_icon=lambda: None,
        _sync_meeting_detection=lambda: None,
        _status_bar=SimpleNamespace(showMessage=lambda *_a: None),
    )
    MainWindow._open_settings(stub_window)
    assert received_kwargs["room_buffer"] is stub_window._room_buffer
    assert len(applied) == 1
    assert applied[0]["room_buffer_enabled"] is True
    assert applied[0]["room_buffer_hours"] == 48


def test_delete_buffer_now_respects_confirmation(monkeypatch, tmp_path):
    buf = FakeRoomBuffer(
        tmp_path / "buf",
        status=BufferStatus(
            state="recording",
            mic="Room Microphone",
            kept_seconds=3600 * 10,
            size_bytes=120_000_000,
            oldest=datetime(2026, 12, 20, 8, 0, tzinfo=UTC),
            gaps=(),
            paused_until=None,
            last_audio_at=None,
            last_speech_at=None,
            error="",
            started_at=datetime(2026, 12, 20, 8, 0, tzinfo=UTC),
        ),
    )
    dialog = _make_dialog(monkeypatch, tmp_path, platform="win32", room_buffer=buf)
    try:
        monkeypatch.setattr(
            settings_module.QMessageBox,
            "question",
            lambda *_a, **_kw: QMessageBox.StandardButton.No,
        )
        dialog._delete_room_buffer()
        assert buf.deleted_calls == 0

        monkeypatch.setattr(
            settings_module.QMessageBox,
            "question",
            lambda *_a, **_kw: QMessageBox.StandardButton.Yes,
        )
        dialog._delete_room_buffer()
        assert buf.deleted_calls == 1
        assert "No audio kept" in dialog._room_buffer_status_detail.text()
    finally:
        dialog.deleteLater()


def test_unavailable_stored_mic_is_shown_and_preserved(monkeypatch, tmp_path):
    dialog = _make_dialog(
        monkeypatch,
        tmp_path,
        platform="win32",
        config={"room_buffer_enabled": True, "room_buffer_mic": "Missing USB Mic"},
    )
    try:
        assert dialog._room_buffer_mic.currentText() == "Unavailable — Missing USB Mic"
        assert dialog._room_buffer_mic.currentData() == "Missing USB Mic"
        dialog._save_and_close()
        assert dialog.get_config()["room_buffer_mic"] == "Missing USB Mic"
    finally:
        dialog.deleteLater()


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_non_windows_hides_room_buffer_tab_and_saves_cleanly(monkeypatch, tmp_path, platform):
    dialog = _make_dialog(monkeypatch, tmp_path, platform=platform)
    try:
        tab_names = [dialog._tabs.tabText(i) for i in range(dialog._tabs.count())]
        assert "Room buffer" not in tab_names
        assert tab_names == ["General", "Readiness", "Slides", "AI agents"]
        dialog._save_and_close()
    finally:
        dialog.deleteLater()


def test_status_line_shows_recording_since_and_gap_detail(monkeypatch, tmp_path):
    started = datetime(2026, 12, 19, 7, 58, tzinfo=UTC)
    gap_at = datetime(2026, 12, 21, 1, 10, tzinfo=UTC)
    buf = FakeRoomBuffer(
        tmp_path / "buf",
        status=BufferStatus(
            state="recording",
            mic="Room Microphone",
            kept_seconds=(2 * 24 + 14) * 3600,
            size_bytes=612_000_000,
            oldest=started,
            gaps=(Gap(at=gap_at, reason="sleep"),),
            paused_until=None,
            last_audio_at=None,
            last_speech_at=None,
            error="",
            started_at=started,
        ),
    )
    dialog = _make_dialog(monkeypatch, tmp_path, platform="win32", room_buffer=buf)
    try:
        assert dialog._room_buffer_status_line.text().startswith("Recording since ")
        detail = dialog._room_buffer_status_detail.text()
        assert "2 d 14 h kept" in detail
        assert "612 MB" in detail
        assert "1 gap:" in detail
        assert "(sleep)" in detail
    finally:
        dialog.deleteLater()
