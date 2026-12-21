from types import SimpleNamespace

from audiorecorder.macos_launch import login_launch


def test_login_context_uses_apple_event_not_saved_preference():
    event = SimpleNamespace(
        eventID=lambda: int.from_bytes(b"oapp", "big"),
        paramDescriptorForKeyword_=lambda key: SimpleNamespace(
            enumCodeValue=lambda: int.from_bytes(b"lgit", "big")
        ),
    )
    assert login_launch(event)
    assert not login_launch(None)
    event.eventID = lambda: 0
    assert not login_launch(event)


def test_background_flag_skips_initial_show_and_second_instance_raises_window(
    tmp_path, monkeypatch
):
    from unittest.mock import Mock

    import pytest

    from audiorecorder import app as module
    from audiorecorder import macos_launch, macos_notifications, windows_login

    class Signal:
        def __init__(self):
            self.callbacks = []

        def connect(self, callback):
            self.callbacks.append(callback)

        def emit(self, *args):
            for callback in self.callbacks:
                callback(*args)

    application = Mock()
    application.commitDataRequest = Signal()
    application.aboutToQuit = Signal()
    application.exec.return_value = 0

    instance = Mock()
    instance.take_ownership.return_value = True
    instance.another_instance_started = Signal()

    window, updates, notifications = Mock(), Mock(), Mock()
    launch = SimpleNamespace(login=False, finished=True)
    config = {"output_dir": str(tmp_path)}
    raised = Mock()
    refreshed = []

    monkeypatch.setattr(module.sys, "argv", ["meeting-recorder", "--background"])
    monkeypatch.setattr(module, "_configure_logging", lambda: None)
    monkeypatch.setattr(module, "QApplication", lambda argv: application)
    monkeypatch.setattr(module, "SingleInstance", lambda name, legacy: instance)
    monkeypatch.setattr(module, "MainWindow", lambda cfg, notif: window)
    monkeypatch.setattr(module, "QuitFilter", lambda value: "quit-filter")
    monkeypatch.setattr(module, "UpdateIndicator", lambda *args: "update-indicator")
    monkeypatch.setattr(module.AppUpdates, "create", lambda parent: updates)
    monkeypatch.setattr(module, "load_config", lambda: config)
    monkeypatch.setattr(module, "save_config", lambda cfg: None)
    monkeypatch.setattr(module, "_raise", raised)
    monkeypatch.setattr(module.QTimer, "singleShot", lambda delay, callback: callback())
    monkeypatch.setattr(macos_launch, "LaunchContext", lambda: launch)
    monkeypatch.setattr(macos_notifications, "Notifications", lambda: notifications)
    monkeypatch.setattr(
        windows_login, "refresh_if_enabled", lambda: refreshed.append(True) or True
    )

    with pytest.raises(SystemExit) as stopped:
        module.main()
    assert stopped.value.code == 0
    assert refreshed == [True]
    window.set_background_launch.assert_called_once_with(True)
    # --background skips showing the window initially.
    assert raised.call_count == 0
    # A second instance raises the existing hidden window.
    instance.another_instance_started.emit()
    raised.assert_called_once_with(window)
