import pytest
from PyQt6.QtCore import QCoreApplication, QEvent, Qt
from PyQt6.QtWidgets import QMainWindow

from audiorecorder.ui.main_window import MainWindow


class Window(MainWindow):
    # Only the window-state handling of MainWindow, without its services.
    def __init__(self, minimize_to_tray, tray=True):
        QMainWindow.__init__(self)
        self.config = {"minimize_to_tray": minimize_to_tray}
        self._tray_icon = object() if tray else None

    def _fit_header(self):
        pass


def minimize(window):
    window.show()
    window.setWindowState(window.windowState() | Qt.WindowState.WindowMinimized)
    window.changeEvent(QEvent(QEvent.Type.WindowStateChange))
    QCoreApplication.processEvents()


@pytest.fixture
def windows():
    created = []
    yield created
    for window in created:
        window.deleteLater()


def test_minimize_hides_into_the_tray_and_opens_again_as_a_normal_window(windows):
    window = Window(minimize_to_tray=True)
    windows.append(window)
    minimize(window)
    assert not window.isVisible()
    assert not window.isMinimized()

    window._show_from_tray()
    assert window.isVisible()
    assert not window.isMinimized()


@pytest.mark.parametrize("enabled,tray", [(False, True), (True, False)])
def test_minimize_stays_in_the_taskbar_without_the_setting_or_tray(windows, enabled, tray):
    window = Window(minimize_to_tray=enabled, tray=tray)
    windows.append(window)
    minimize(window)
    assert window.isVisible()
    assert window.isMinimized()


def test_a_maximized_window_comes_back_maximized(windows):
    window = Window(minimize_to_tray=True)
    windows.append(window)
    window.showMaximized()
    minimize(window)
    assert not window.isVisible()

    window._show_from_tray()
    assert window.isMaximized()
    assert not window.isMinimized()
