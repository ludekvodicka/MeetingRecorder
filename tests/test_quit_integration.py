"""A real Qt loop must wait for a pending capture start before completing Quit."""

import os
import subprocess
import sys
import textwrap


def test_quit_during_start_reconciles_late_success_and_releases_capture(tmp_path):
    script = textwrap.dedent("""
        import sys
        import time
        from PyQt6.QtCore import QTimer
        from PyQt6.QtWidgets import QApplication
        from audiorecorder.app import QuitFilter
        from audiorecorder.audio.session import CaptureSession
        from audiorecorder.ui import main_window as mw

        class Backend:
            active_system_source = 'Test system'
            active_mic_source = 'Test microphone'
            capture_stamp = 'test'
            def set_level_callbacks(self, *args): pass
            def set_error_callback(self, callback): pass
            def set_system_tap(self, callback): pass
            def set_mic_tap(self, callback): pass
            def start(self, *args): time.sleep(.08)
            def stop(self): return None, None
            def close(self): pass

        app = QApplication([])
        app.setQuitOnLastWindowClosed(False)
        mw.CaptureSession = lambda: CaptureSession(Backend)
        window = mw.MainWindow({'output_dir': sys.argv[1], 'meeting_detection': False})
        quit_filter = QuitFilter(window)
        app.installEventFilter(quit_filter)
        observed = []
        QTimer.singleShot(0, window._start_recording)
        QTimer.singleShot(20, app.quit)
        QTimer.singleShot(40, lambda: observed.append(window._lifecycle.controller.closing))
        QTimer.singleShot(3000, lambda: app.exit(9))
        code = app.exec()
        assert code == 0, code
        assert observed == [True], observed
        assert window._capture_session.backend is None
        assert window._lifecycle.controller.state == 'idle'
        assert window._exit_ready
        app.removeEventFilter(quit_filter)
    """)
    env = {**os.environ, "QT_QPA_PLATFORM": "offscreen"}
    result = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path)],
        capture_output=True,
        text=True,
        timeout=10,
        env=env,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_close_and_tray_quit_prompts_with_room_buffer(monkeypatch, tmp_path):
    from PyQt6.QtWidgets import QMessageBox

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
    shutdown_calls = []
    orig_shutdown = window._room_buffer.shutdown
    window._room_buffer.shutdown = lambda timeout=2.0: (
        shutdown_calls.append(timeout),
        orig_shutdown(timeout=timeout),
    )
    asked = []
    answer = [QMessageBox.StandardButton.No]

    def fake_question(parent, title, text, buttons):
        asked.append((parent, title, text))
        return answer[0]

    monkeypatch.setattr(mw.QMessageBox, "question", fake_question)
    try:
        # Close button with buffer on and No -> keeps running, buffer not shut down.
        window.show()
        window.close()
        assert len(asked) == 1
        assert asked[0][1] == "Quit and stop the room buffer?"
        assert not window._quitting
        assert shutdown_calls == []

        # Combined dialog when both recording and buffer are active (V17).
        window._is_recording = True
        window.close()
        assert len(asked) == 2
        assert asked[1][1] == "Recording in Progress"
        assert "room buffer" in asked[1][2]
        assert not window._quitting
        window._is_recording = False

        # Tray quit while hidden uses parent=None (V17) and answering No keeps running.
        window.hide()
        window._quit_from_tray()
        assert len(asked) == 3
        assert asked[2][0] is None
        assert asked[2][1] == "Quit and stop the room buffer?"
        assert not window._quitting
        assert shutdown_calls == []

        # Close with Yes -> shuts down room buffer and accepts exit.
        answer[0] = QMessageBox.StandardButton.Yes
        window.show()
        window.close()
        assert len(asked) == 4
        assert window._exit_ready
        assert len(shutdown_calls) == 1
    finally:
        window.deleteLater()


def test_end_session_and_api_quit_skip_prompt_with_room_buffer(monkeypatch, tmp_path):
    from PyQt6.QtWidgets import QMessageBox

    from audiorecorder.api.commands import RemoteControl
    from audiorecorder.ui import main_window as mw

    monkeypatch.setattr(mw.sys, "platform", "win32")
    # mw.sys is the shared sys module, so the window would also build the Windows slide
    # source, which needs ctypes.WinDLL, on the Linux and macOS builders.
    monkeypatch.setattr(mw, "create_slide_source", lambda: (None, "Windows only"))
    asked = []
    monkeypatch.setattr(
        mw.QMessageBox,
        "question",
        lambda *args: asked.append(args) or QMessageBox.StandardButton.No,
    )

    # 1. end_session stops room buffer and closes without asking.
    w1 = mw.MainWindow(
        {
            "output_dir": str(tmp_path / "one"),
            "meeting_detection": False,
            "room_buffer_enabled": True,
        }
    )
    shutdown1 = []
    orig1 = w1._room_buffer.shutdown
    w1._room_buffer.shutdown = lambda timeout=2.0: (
        shutdown1.append(timeout),
        orig1(timeout=timeout),
    )
    try:
        w1.end_session()
        assert len(shutdown1) == 1
        w1.close()
        assert asked == []
        assert w1._exit_ready
    finally:
        w1.deleteLater()

    # 2. /v1/app/quit calls quit_without_prompt without asking.
    w2 = mw.MainWindow(
        {
            "output_dir": str(tmp_path / "two"),
            "meeting_detection": False,
            "room_buffer_enabled": True,
        }
    )
    scheduled = []
    import audiorecorder.api.commands as commands_mod

    monkeypatch.setattr(
        commands_mod.QTimer, "singleShot", lambda _ms, cb: scheduled.append(cb)
    )
    try:
        RemoteControl(w2).quit({}, {})
        assert len(scheduled) == 1
        scheduled[0]()
        assert asked == []
        assert w2._exit_ready
    finally:
        w2.deleteLater()
