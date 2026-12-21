"""Keep one QApplication alive across mixed QtCore/QtWidgets test modules."""

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


@pytest.fixture(scope="session", autouse=True)
def qt_application():
    from PyQt6.QtWidgets import QApplication

    # A QCoreApplication created by an earlier module cannot later be upgraded to a
    # QApplication. A session owner also prevents collection between UI test modules.
    application = QApplication.instance() or QApplication([])
    yield application


@pytest.fixture(autouse=True)
def isolate_call_watch(monkeypatch, tmp_path):
    # The real monitors read this computer's microphone records and audio sessions, and
    # the call log would write into the user's settings folder.
    from audiorecorder.ui import main_window

    monkeypatch.setattr(main_window, "create_microphone_monitor", lambda: None)
    monkeypatch.setattr(main_window, "create_output_monitor", lambda: None)
    monkeypatch.setattr(main_window, "CALL_LOG_PATH", tmp_path / "call-detection.log")


@pytest.fixture(autouse=True)
def isolate_native_window_watchers(monkeypatch):
    # Unit/integration fixtures use synthetic process IDs, never subscribe to desktop apps.
    from audiorecorder.meetings import call_monitor

    class Watcher:
        def __init__(self, callback):
            self.callback = callback
            self.status = {}

        def watch(self, bundle, process, identifiers):
            self.status[bundle] = f"watching {len(identifiers)}/{len(identifiers)} call windows"

        def close(self):
            pass

        def unwatch(self, bundle):
            self.status.pop(bundle, None)

    monkeypatch.setattr(call_monitor, "WindowClosureWatcher", Watcher)


@pytest.fixture(autouse=True)
def isolate_room_buffer(monkeypatch, tmp_path):
    # Never touch the real user's room-buffer folder or spawn real microphone workers in tests.
    from audiorecorder.roombuffer import service, storage

    monkeypatch.setenv(storage.BUFFER_DIR_ENV, str(tmp_path / "room-buffer"))

    class _NoopChild:
        stdin = None
        stdout = None

        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

        def kill(self):
            pass

    monkeypatch.setattr(service, "spawn_worker_process", lambda *_a, **_kw: _NoopChild())


@pytest.fixture(autouse=True)
def isolate_windows_login(monkeypatch):
    # Never read or modify the real HKCU Run registry key during tests (V7).
    from audiorecorder import windows_login

    store: dict[str, str] = {}

    class _FakeKey:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _FakeWinreg:
        HKEY_CURRENT_USER = object()
        REG_SZ = 1

        @staticmethod
        def OpenKey(hive, subkey):
            return _FakeKey()

        @staticmethod
        def CreateKey(hive, subkey):
            return _FakeKey()

        @staticmethod
        def QueryValueEx(key, name):
            if name not in store:
                raise FileNotFoundError(name)
            return store[name], _FakeWinreg.REG_SZ

        @staticmethod
        def SetValueEx(key, name, reserved, kind, value):
            store[name] = value

        @staticmethod
        def DeleteValue(key, name):
            if name not in store:
                raise FileNotFoundError(name)
            del store[name]

    monkeypatch.setattr(
        windows_login, "_get_winreg", lambda reg=None: _FakeWinreg if reg is None else reg
    )


