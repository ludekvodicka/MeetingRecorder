from types import SimpleNamespace

import pytest
from PyQt6.QtWidgets import QMessageBox

from audiorecorder import windows_login
from audiorecorder.ui import main_window as main_window_module
from audiorecorder.ui import settings_dialog as settings_module
from audiorecorder.ui.settings_dialog import SettingsDialog


class FakeKey:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class FakeWinreg:
    HKEY_CURRENT_USER = object()
    REG_SZ = 1

    def __init__(self):
        self.values: dict[tuple[str, str], str] = {}
        self.subkeys: list[str] = []

    def OpenKey(self, hive, subkey):
        assert hive is self.HKEY_CURRENT_USER
        self.subkeys.append(subkey)
        return FakeKey()

    def CreateKey(self, hive, subkey):
        assert hive is self.HKEY_CURRENT_USER
        self.subkeys.append(subkey)
        return FakeKey()

    def QueryValueEx(self, key, name):
        pair = (self.subkeys[-1], name)
        if pair not in self.values:
            raise FileNotFoundError(name)
        return self.values[pair], self.REG_SZ

    def SetValueEx(self, key, name, reserved, kind, value):
        assert kind == self.REG_SZ
        self.values[(self.subkeys[-1], name)] = value

    def DeleteValue(self, key, name):
        pair = (self.subkeys[-1], name)
        if pair not in self.values:
            raise FileNotFoundError(name)
        del self.values[pair]


class FakeBackend:
    def list_system_sources(self):
        return []

    def list_microphones(self):
        return []

    def close(self):
        pass


def test_enable_disable_and_external_removal():
    reg = FakeWinreg()
    assert not windows_login.is_enabled(reg=reg, platform_name="win32")

    exe = r"C:\Program Files\Meeting Recorder\MeetingRecorder.exe"
    windows_login.set_enabled(True, [exe], reg=reg, platform_name="win32")
    assert windows_login.is_enabled(reg=reg, platform_name="win32")
    assert reg.values[(windows_login.RUN_KEY, windows_login.VALUE_NAME)] == (
        f'"{exe}" --background'
    )

    # Refresh rewrites with the updated launch path while enabled.
    exe2 = r"C:\Apps\MeetingRecorder.exe"
    assert windows_login.refresh_if_enabled([exe2], reg=reg, platform_name="win32") is True
    assert reg.values[(windows_login.RUN_KEY, windows_login.VALUE_NAME)] == (
        f"{exe2} --background"
    )

    # Disabling removes the value cleanly.
    windows_login.set_enabled(False, reg=reg, platform_name="win32")
    assert not windows_login.is_enabled(reg=reg, platform_name="win32")
    assert windows_login.refresh_if_enabled([exe2], reg=reg, platform_name="win32") is False

    # Disabling again when already absent does not raise.
    windows_login.set_enabled(False, reg=reg, platform_name="win32")


def test_source_run_uses_pythonw_and_module_flag(tmp_path):
    python_exe = tmp_path / "python.exe"
    pythonw_exe = tmp_path / "pythonw.exe"
    python_exe.write_bytes(b"")
    pythonw_exe.write_bytes(b"")

    cmdline = windows_login.build_command(
        platform_name="win32", executable=python_exe, frozen=False
    )
    assert cmdline.endswith("-m audiorecorder --background")
    assert "pythonw.exe" in cmdline


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_non_windows_platforms_are_noop(platform):
    reg = FakeWinreg()
    windows_login.set_enabled(True, ["meeting-recorder"], reg=reg, platform_name=platform)
    assert not windows_login.is_enabled(reg=reg, platform_name=platform)
    assert reg.values == {}


def test_settings_checkbox_reads_real_registry_and_amber_card_commits_on_ok(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(settings_module, "create_backend", FakeBackend)
    monkeypatch.setattr(settings_module.secrets, "has_stored_key", lambda: False)
    monkeypatch.setattr(settings_module.sys, "platform", "win32")
    monkeypatch.setattr(windows_login.sys, "platform", "win32")

    # 1. Buffer off, sign-in off -> amber card hidden.
    dialog = SettingsDialog({"output_dir": str(tmp_path), "room_buffer_enabled": False})
    try:
        assert not dialog._windows_login.isChecked()
        assert dialog._room_buffer_autostart_card.isHidden()

        # Ticking buffer -> amber card becomes visible.
        dialog._room_buffer_enabled.setChecked(True)
        assert not dialog._room_buffer_autostart_card.isHidden()

        # Clicking Start at sign-in ticks the General checkbox and hides card,
        # without writing to registry yet (Cancel discards it per V15).
        dialog._room_buffer_autostart_btn.click()
        assert dialog._windows_login.isChecked()
        assert dialog._room_buffer_autostart_card.isHidden()
        assert not windows_login.is_enabled()
        dialog.reject()
        assert not windows_login.is_enabled()
    finally:
        dialog.deleteLater()

    # 2. Reopen, enable via Start at sign-in, click OK -> registry value written.
    dialog2 = SettingsDialog({"output_dir": str(tmp_path), "room_buffer_enabled": True})
    try:
        assert not dialog2._room_buffer_autostart_card.isHidden()
        dialog2._room_buffer_autostart_btn.click()
        dialog2._save_and_close()
        assert windows_login.is_enabled()
    finally:
        dialog2.deleteLater()

    # 3. Reopen -> checkbox reflects real registry (True) and amber card stays hidden.
    dialog3 = SettingsDialog({"output_dir": str(tmp_path), "room_buffer_enabled": True})
    try:
        assert dialog3._windows_login.isChecked()
        assert dialog3._room_buffer_autostart_card.isHidden()
    finally:
        dialog3.deleteLater()

    # 4. External removal (e.g. Task Manager) -> checkbox reads as off and amber card reappears.
    windows_login.set_enabled(False)
    dialog4 = SettingsDialog({"output_dir": str(tmp_path), "room_buffer_enabled": True})
    try:
        assert not dialog4._windows_login.isChecked()
        assert not dialog4._room_buffer_autostart_card.isHidden()
    finally:
        dialog4.deleteLater()


def test_windows_sign_in_enables_tray_and_quit_prompt_even_with_buffer_off(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(main_window_module.sys, "platform", "win32")
    monkeypatch.setattr(windows_login.sys, "platform", "win32")
    windows_login.set_enabled(True, ["MeetingRecorder.exe"])

    stub = SimpleNamespace(
        config={
            "output_dir": str(tmp_path),
            "minimize_to_tray": False,
            "room_buffer_enabled": False,
        },
        _is_recording=False,
    )
    assert main_window_module._tray_wanted(stub) is True
    assert main_window_module._buffer_keeps_running(stub) is True

    asked = []
    monkeypatch.setattr(
        main_window_module.QMessageBox,
        "question",
        lambda parent, title, text, buttons: asked.append((title, text))
        or QMessageBox.StandardButton.No,
    )
    assert main_window_module._confirm_quit(stub, None) is False
    assert asked == [
        ("Quit and stop the room buffer?", "The room buffer stops until the next start. Quit?")
    ]
