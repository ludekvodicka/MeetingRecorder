import html
import sys

from PyQt6.QtCore import QEvent, QSize, Qt, QTimer, QUrl
from PyQt6.QtGui import QDesktopServices
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSlider,
    QSpinBox,
    QTabWidget,
    QToolButton,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from audiorecorder import macos_login, secrets, windows_login
from audiorecorder.api.discovery import RECORD_PATH, new_token
from audiorecorder.api.skill import SKILL_SOURCE, install_skill
from audiorecorder.audio.backend import SYSTEM_SOURCE_NONE, create_backend
from audiorecorder.config import API_PORT_RANGE, DEFAULTS
from audiorecorder.meetings.browser_agent import DOWNLOAD_URL, extension_folder, host_manifests
from audiorecorder.meetings.native_calls import PROFILES, qualification_key
from audiorecorder.readiness import CredentialProbe, microphone_permission
from audiorecorder.roombuffer import storage as room_buffer_storage
from audiorecorder.slides.selector import RANGES as SLIDE_RANGES
from audiorecorder.slides.selector import SlideTuning
from audiorecorder.ui import icons, theme
from audiorecorder.ui.widgets import Dot

ROOM_BUFFER_QUALITIES = (
    (16000, "Compact, 16 kbit/s (about 7 MB per hour)"),
    (24000, "Speech, 24 kbit/s (about 11 MB per hour)"),
    (32000, "Higher, 32 kbit/s (about 14 MB per hour)"),
)


def _format_kept_duration(seconds: float) -> str:
    total_minutes = max(0, int(seconds // 60))
    days, rem_min = divmod(total_minutes, 24 * 60)
    hours, minutes = divmod(rem_min, 60)
    if days > 0:
        return f"{days} d {hours} h" if hours else f"{days} d"
    if hours > 0:
        return f"{hours} h {minutes} m" if minutes else f"{hours} h"
    return f"{minutes} m"


def _format_size(size_bytes: int) -> str:
    if size_bytes >= 1_000_000_000:
        return f"{size_bytes / 1_000_000_000:.1f} GB"
    if size_bytes >= 1_000_000:
        return f"{round(size_bytes / 1_000_000)} MB"
    if size_bytes >= 1_000:
        return f"{round(size_bytes / 1_000)} KB"
    return f"{size_bytes} B"


def _format_estimated_size(hours: int, bitrate: int) -> str:
    # Opus audio payload plus 10 bytes/s of .levels envelope data.
    est_bytes = hours * 3600.0 * (bitrate / 8.0 + 10.0)
    if est_bytes >= 500_000_000:
        return f"hours (about {est_bytes / 1_000_000_000:.1f} GB)"
    mb = max(1, round(est_bytes / 1_000_000))
    return f"hours (about {mb} MB)"

COPIED_SECONDS = 1.5
# Slide tuning fields: label, unit, decimals, step, tooltip.
SLIDE_FIELDS = {
    "sample_seconds": (
        "Sample every", " s", 0, 1.0,
        "How often the meeting window is grabbed and compared. A slide has to stay for two "
        "samples to be kept, so with 5 s a slide shown for less than about 10 s can be "
        "missed. A shorter interval catches short slides and costs a little more CPU."),
    "new_content_percent": (
        "New slide when changed", " %", 1, 0.5,
        "Keep a new snapshot when at least this share of the still part of the window "
        "differs from each snapshot kept so far. Each one is compared on its own, not with "
        "an average, so many kept slides do not stop new ones: a sample is skipped only "
        "when it nearly matches one kept slide, for example when the presenter goes back. "
        "Lower it to keep text typed into a shared chart or document; very low values "
        "also keep small changes such as a notification. The window is divided into "
        "48 x 27 = 1296 cells, so 1 % is about 13 cells."),
    "settle_percent": (
        "Settled when changing under", " %", 1, 0.5,
        "A sample counts only when less than this share of the window changed since the "
        "previous sample, so a slide in transition or an animation is skipped."),
    "changed_level": (
        "Cell change level", " levels", 0, 1.0,
        "How much the brightness of a cell (1/48 x 1/27 of the window, 0 to 255 levels) "
        "must change to count as changed. Lower is more sensitive."),
    "content_area_percent": (
        "Content when detail covers", " %", 0, 1.0,
        "A view counts as a slide or shared screen when still, detailed cells cover this "
        "share of the window; otherwise it counts as a view of the people."),
    "new_people_percent": (
        "New people view when changed", " %", 0, 1.0,
        "Keep another view of the people when this share of its layout changed, for "
        "example when somebody joins or leaves."),
}


# Wide enough for the readiness lines to wrap once at most.
CONTENT_WIDTH = 640
# Share of the screen the dialog may take before it scrolls.
SCREEN_SHARE = 0.9


class SettingsDialog(QDialog):
    def __init__(
        self, config, parent=None, browser_agent=None, meeting_detector=None, lifecycle=None,
        api=None, room_buffer=None,
    ):
        super().__init__(parent)
        self.config = dict(config)
        self._lifecycle = lifecycle
        self._api = api
        self._room_buffer = room_buffer
        self._room_buffer_enabled = None
        self._room_buffer_mic = None
        self._room_buffer_hours = None
        self._room_buffer_bitrate = None
        self._room_buffer_silence = None
        self._room_buffer_size_hint = None
        self._room_buffer_folder_edit = None
        self._room_buffer_dot = None
        self._room_buffer_status_line = None
        self._room_buffer_status_detail = None
        self._room_buffer_delete_btn = None
        self._room_buffer_autostart_card = None
        self._room_buffer_autostart_btn = None
        self._windows_login = None
        self._windows_login_original = False
        self._login_original = self.config.get("launch_at_login", False)
        self._credential_status = "Unknown"
        self._credential_probe = CredentialProbe(self)
        self._credential_probe.finished.connect(self._credential_result)
        self._browser_agent = browser_agent
        self._meeting_detector = meeting_detector
        self.setWindowTitle("Settings")
        self.setMinimumWidth(450)
        self._build_ui()
        if self._lifecycle is not None:
            self._credential_probe.start()

    def _page(self, title):
        scroll = QScrollArea()
        scroll.setObjectName("settingsPage")
        scroll.setWidgetResizable(True)
        contents = QWidget()
        contents.setObjectName("settingsContents")
        scroll.setWidget(contents)
        self._tabs.addTab(scroll, title)
        layout = QVBoxLayout(contents)
        layout.setContentsMargins(0, 16, 0, 0)
        layout.setSpacing(12)
        return scroll, layout

    def _build_ui(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(20, 12, 20, 16)
        outer.setSpacing(12)
        self._tabs = QTabWidget()
        self._tabs.setDocumentMode(True)
        outer.addWidget(self._tabs)
        general_page = self._page("General")
        readiness_page = self._page("Readiness")
        slides_page = self._page("Slides")
        self._build_slides_page(slides_page[1])
        room_buffer_page = None
        if sys.platform == "win32":
            room_buffer_page = self._page("Room buffer")
            self._build_room_buffer_page(room_buffer_page[1])
        agents_page = self._page("AI agents")
        self._build_agents_page(agents_page[1])
        layout = general_page[1]

        # --- General ---
        general_group = QGroupBox("General")
        general_layout = QFormLayout(general_group)

        dir_row = QHBoxLayout()
        self._dir_edit = QLineEdit(self.config.get("output_dir", ""))
        dir_row.addWidget(self._dir_edit)
        btn_browse = QPushButton("Browse…")
        btn_browse.clicked.connect(self._browse_dir)
        dir_row.addWidget(btn_browse)
        general_layout.addRow("Output folder", dir_row)

        self._meeting_detection = QCheckBox("Show a recording prompt when a meeting is detected")
        self._meeting_detection.setChecked(self.config.get("meeting_detection", False))

        self._calendar_detection = QCheckBox("Use macOS Calendar for scheduled meeting prompts")
        self._calendar_detection.setChecked(self.config.get("calendar_detection", False))
        self._calendar_detection.setEnabled(self._meeting_detection.isChecked())
        self._calendar_detection.setVisible(sys.platform == "darwin")
        self._meeting_detection.toggled.connect(self._calendar_detection.setEnabled)

        self._automatic_recording = QCheckBox("Automatically start qualified native calls")
        self._automatic_recording.setChecked(self.config.get("automatic_recording", False))
        self._auto_stop = QCheckBox("Automatically stop recordings started by automation")
        self._auto_stop.setChecked(self.config.get("auto_stop_recording", False))
        if sys.platform == "win32":
            # Windows records who holds the microphone, exact evidence of a call, so the
            # recorder acts without a countdown and without meeting detection.
            self._automatic_recording.setText("Record calls automatically, without asking")
            self._automatic_recording.setToolTip(
                "Starts when a call takes the microphone: Teams or Zoom, or a browser "
                "while a Meet or Teams window is open."
            )
            self._auto_stop.setText("Stop and save the recording when the call ends")
            self._auto_stop.setToolTip(
                "When the call releases the microphone for 30 seconds. Off: the recorder "
                "asks instead."
            )
        else:
            self._automatic_recording.setEnabled(self._meeting_detection.isChecked())
            self._meeting_detection.toggled.connect(self._automatic_recording.setEnabled)
            self._automatic_recording.setToolTip(
                "Off by default. A visible countdown always allows cancellation. "
                "Current window/media signals are advisory until validated. "
                "Browser automation is deferred."
            )
        general_layout.addRow("", self._automatic_recording)
        general_layout.addRow("", self._auto_stop)
        self._auto_transcribe = QCheckBox(
            "Transcribe each recording with Soniox when it is saved (paid)")
        self._auto_transcribe.setChecked(self.config.get("auto_transcribe", False))
        general_layout.addRow("", self._auto_transcribe)
        self._minimize_to_tray = QCheckBox("Minimize to the system tray")
        self._minimize_to_tray.setToolTip(
            "Off, minimizing puts the window in the taskbar. On, it hides the window and "
            "the tray icon opens it again.")
        self._minimize_to_tray.setChecked(self.config.get("minimize_to_tray", False))
        general_layout.addRow("", self._minimize_to_tray)

        self._windows_login = QCheckBox("Start Meeting Recorder when I sign in to Windows")
        self._windows_login_original = (
            windows_login.is_enabled() if sys.platform == "win32" else False
        )
        self._windows_login.setChecked(self._windows_login_original)
        self._windows_login.toggled.connect(self._sync_room_buffer_autostart_card)
        self._windows_login_help = QLabel(
            "Starts hidden in the tray. Meeting detection, dictation and the room buffer "
            "are ready without opening the window."
        )
        self._windows_login_help.setObjectName("help")
        self._windows_login_help.setWordWrap(True)
        general_layout.addRow("", self._windows_login)
        general_layout.addRow("", self._windows_login_help)
        general_layout.setRowVisible(self._windows_login, sys.platform == "win32")
        general_layout.setRowVisible(self._windows_login_help, sys.platform == "win32")
        self._sync_room_buffer_autostart_card()
        self._start_delay = QSpinBox()
        self._stop_delay = QSpinBox()
        self._end_grace = QSpinBox()
        for control, key, low, high in (
            (self._start_delay, "auto_start_delay_seconds", 5, 120),
            (self._stop_delay, "auto_stop_delay_seconds", 5, 120),
            (self._end_grace, "meeting_end_grace_seconds", 15, 180),
        ):
            control.setRange(low, high)
            control.setSuffix(" seconds")
            control.setValue(self.config.get(key, 45 if key == "meeting_end_grace_seconds" else 5))
        general_layout.addRow("Start countdown", self._start_delay)
        general_layout.addRow("Stop countdown", self._stop_delay)
        general_layout.addRow("Absence grace (advanced)", self._end_grace)
        self._notification_style = QComboBox()
        self._notification_style.addItem("Native macOS notifications", "native")
        self._notification_style.addItem("In-app controls", "in-app")
        self._notification_style.setCurrentIndex(
            max(
                0,
                self._notification_style.findData(self.config.get("notification_style", "native")),
            )
        )
        general_layout.addRow("Meeting prompts", self._notification_style)

        self._launch_at_login = QCheckBox("Launch at login and keep meeting detection available")
        self._launch_at_login.setVisible(sys.platform == "darwin")
        self._launch_at_login.setChecked(self.config.get("launch_at_login", False))
        self._login_status = QLabel()
        self._login_status.setWordWrap(True)
        general_layout.addRow("Login status", self._login_status)
        login_buttons = QHBoxLayout()
        for title, enabled in (("Register", True), ("Disable", False)):
            button = QPushButton(title)
            button.clicked.connect(lambda checked=False, value=enabled: self._set_login(value))
            button.setVisible(sys.platform == "darwin")
            login_buttons.addWidget(button)
        open_login = QPushButton("Open Login Items")
        open_login.clicked.connect(
            lambda: QDesktopServices.openUrl(
                QUrl("x-apple.systempreferences:com.apple.LoginItems-Settings.extension")
            )
        )
        open_login.setVisible(sys.platform == "darwin")
        login_buttons.addWidget(open_login)
        general_layout.addRow("", login_buttons)
        general_layout.addRow("", self._launch_at_login)
        # Countdowns, native prompts and login items exist only on macOS; automatic start
        # and stop also on Windows.
        for row in (
            self._start_delay, self._stop_delay, self._end_grace, self._notification_style,
            self._login_status, login_buttons,
        ):
            general_layout.setRowVisible(row, sys.platform == "darwin")
        for row in (self._automatic_recording, self._auto_stop):
            general_layout.setRowVisible(row, sys.platform in ("darwin", "win32"))

        layout.addWidget(general_group)

        # The switch sits beside the Browser Agent state it controls, so "off" explains itself.
        detection_group = QGroupBox("Meeting detection")
        detection_layout = QFormLayout(detection_group)
        detection_layout.addRow("", self._meeting_detection)
        detection_layout.addRow("", self._calendar_detection)
        detection_layout.setRowVisible(self._calendar_detection, sys.platform == "darwin")
        layout.addWidget(detection_group)

        readiness = QGroupBox("Readiness checks")
        ready_layout = QVBoxLayout(readiness)
        self._readiness = QLabel()
        self._readiness.setWordWrap(True)
        ready_layout.addWidget(self._readiness)
        row = QHBoxLayout()
        for title, callback, everywhere in (
            ("Refresh", self._refresh_readiness, True),
            ("Request Notifications", self._request_notifications, False),
            ("Test Notification", self._test_notification, False),
            ("Test Audio (3 seconds)", self._test_audio, True),
        ):
            button = QPushButton(title)
            button.clicked.connect(callback)
            button.setVisible(everywhere or sys.platform == "darwin")
            row.addWidget(button)
        ready_layout.addLayout(row)
        privacy = QPushButton("Open Audio Privacy Settings")
        privacy.clicked.connect(
            lambda: QDesktopServices.openUrl(
                QUrl("x-apple.systempreferences:com.apple.preference.security?Privacy_Microphone")
            )
        )
        ready_layout.addWidget(privacy)
        system_privacy = QPushButton("Open System Audio Privacy Settings")
        system_privacy.clicked.connect(
            lambda: QDesktopServices.openUrl(
                QUrl(
                    "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture"
                )
            )
        )
        ready_layout.addWidget(system_privacy)
        mic_request = QPushButton("Request Microphone Access")
        mic_request.clicked.connect(self._request_microphone)
        ready_layout.addWidget(mic_request)
        for button in (privacy, system_privacy, mic_request):
            button.setVisible(sys.platform == "darwin")
        readiness_page[1].addWidget(readiness)
        readiness_page[1].addStretch()
        self._ready_timer = QTimer(self)
        self._ready_timer.setInterval(1000)
        self._ready_timer.timeout.connect(self._refresh_readiness)
        self._ready_timer.start()
        self._refresh_readiness()

        self._browser_status = QLabel()
        self._browser_status.setWordWrap(True)
        self._browser_status.setTextFormat(Qt.TextFormat.PlainText)
        self._refresh_browser_status()
        self._ready_timer.timeout.connect(self._refresh_browser_status)
        if self._room_buffer_status_line is not None:
            self._ready_timer.timeout.connect(self._refresh_room_buffer_status)
        self._meeting_detection.toggled.connect(self._refresh_browser_status)
        detection_layout.addRow("Browser agent", self._browser_status)
        browser_help = QLabel("Needs Agent access and the Meetings tools in each browser profile.")
        browser_help.setObjectName("help")
        browser_help.setWordWrap(True)
        detection_layout.addRow("", browser_help)
        detection_layout.addRow("Download", self._copyable(DOWNLOAD_URL))
        folder = extension_folder(host_manifests())
        if folder is not None:
            detection_layout.addRow("Extension folder", self._copyable(str(folder)))

        # --- Native detector diagnostics ---
        native_group = QGroupBox("Native meeting detection")
        native_layout = QVBoxLayout(native_group)
        self._native_status = QLabel()
        self._native_status.setWordWrap(True)
        native_layout.addWidget(self._native_status)
        refresh_native = QPushButton("Refresh Diagnostics")
        refresh_native.clicked.connect(self._refresh_native_status)
        native_layout.addWidget(refresh_native)
        self._refresh_native_status()
        native_group.setVisible(sys.platform == "darwin")
        self._native_calls = QCheckBox("Inspect native Teams/Zoom call controls (Accessibility)")
        self._native_calls.setChecked(self.config.get("native_call_detection", False))
        native_layout.addWidget(self._native_calls)
        native_help = QLabel(
            "Reads call-control names only, not chat text or participants. Current matchers "
            "need supervised validation. Permission and app-version approval are separate."
        )
        native_help.setObjectName("help")
        native_help.setWordWrap(True)
        native_layout.addWidget(native_help)
        access = QPushButton("Open Accessibility Settings")
        access.clicked.connect(
            lambda: QDesktopServices.openUrl(
                QUrl(
                    "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"
                )
            )
        )
        native_layout.addWidget(access)
        request_access = QPushButton("Request Accessibility Access")
        request_access.clicked.connect(self._request_native_accessibility)
        native_layout.addWidget(request_access)
        self._native_app = QComboBox()
        for bundle, name in PROFILES.items():
            self._native_app.addItem(name, bundle)
        native_layout.addWidget(self._native_app)
        self._native_call_status = QLabel()
        self._native_call_status.setWordWrap(True)
        native_layout.addWidget(self._native_call_status)
        self._test_absence = QCheckBox(
            "Include window-absence auto-stop in supervised test (45-second grace by default)"
        )
        if self._lifecycle:
            self._test_absence.setChecked(self._lifecycle.native.test_absence)
        self._test_absence.setToolTip(
            "Experimental: first verify that minimizing/switching Spaces preserves native "
            "call windows. Stay present; unknown or unreadable controls never count as absence."
        )
        native_layout.addWidget(self._test_absence)
        test_row = QHBoxLayout()
        start_test = QPushButton("Start supervised automation test (30 minutes)")
        start_test.clicked.connect(self._arm_native_test)
        test_row.addWidget(start_test)
        stop_test = QPushButton("End test")
        stop_test.clicked.connect(self._end_native_test)
        test_row.addWidget(stop_test)
        native_layout.addLayout(test_row)
        export = QPushButton("Export detector diagnostics…")
        export.clicked.connect(self._export_native_diagnostics)
        native_layout.addWidget(export)
        self._native_checks = QCheckBox(
            "I verified lobby, join/leave, minimize, full-screen/Spaces,\n"
            "reconnect and mute behavior"
        )
        native_layout.addWidget(self._native_checks)
        approve = QPushButton("Approve this tested app version")
        approve.clicked.connect(self._approve_native_version)
        native_layout.addWidget(approve)
        revoke = QPushButton("Remove approval (apply on Save)")
        revoke.clicked.connect(self._revoke_native_version)
        native_layout.addWidget(revoke)
        self._refresh_native_calls()
        layout.addWidget(native_group)

        # --- Audio ---
        audio_group = QGroupBox("Audio devices")
        audio_layout = QFormLayout(audio_group)

        self._system_combo = QComboBox()
        self._mic_combo = QComboBox()
        self._populate_devices()

        audio_layout.addRow("System audio source", self._system_combo)
        audio_layout.addRow("Microphone", self._mic_combo)

        self._system_vol = QSlider(Qt.Orientation.Horizontal)
        self._system_vol.setRange(0, 200)
        self._system_vol.setValue(int(self.config.get("system_volume", 1.0) * 100))
        audio_layout.addRow("System volume", self._system_vol)

        self._mic_vol = QSlider(Qt.Orientation.Horizontal)
        self._mic_vol.setRange(0, 200)
        self._mic_vol.setValue(int(self.config.get("mic_volume", 1.0) * 100))
        audio_layout.addRow("Mic volume", self._mic_vol)

        layout.addWidget(audio_group)

        # --- Transcription ---
        trans_group = QGroupBox("Transcription")
        trans_layout = QFormLayout(trans_group)

        self._lang_combo = QComboBox()
        self._lang_combo.addItems(["Czech (cs)", "English (en)", "Auto-detect"])
        lang = self.config.get("language", "en")
        if lang == "cs":
            self._lang_combo.setCurrentIndex(0)
        elif lang == "en":
            self._lang_combo.setCurrentIndex(1)
        else:
            self._lang_combo.setCurrentIndex(2)
        trans_layout.addRow("Language", self._lang_combo)

        self._translate_check = QCheckBox("Enable translation")
        self._translate_check.setChecked(self.config.get("enable_translation", False))
        trans_layout.addRow("", self._translate_check)

        self._translate_target = QComboBox()
        self._translate_target.addItems(["English (en)", "Czech (cs)"])
        target = self.config.get("translation_target", "en")
        self._translate_target.setCurrentIndex(0 if target == "en" else 1)
        trans_layout.addRow("Target language", self._translate_target)

        layout.addWidget(trans_group)

        # --- API Key ---
        # The key is held by the OS keyring, never by config.json, so the field starts empty
        # and an empty field on save means "keep what is stored".
        api_group = QGroupBox("Soniox API")
        api_layout = QFormLayout(api_group)

        self._api_key_edit = QLineEdit()
        self._api_key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self._api_key_edit.setPlaceholderText(
            f"Leave blank to keep the stored key; {secrets.ENV_VAR} overrides it"
        )
        api_layout.addRow("API key", self._api_key_edit)

        layout.addWidget(api_group)

        # --- Buttons ---
        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        btn_row.addStretch()
        btn_ok = QPushButton("OK")
        btn_ok.setProperty("variant", "primary")
        btn_ok.setDefault(True)
        btn_ok.clicked.connect(self._save_and_close)
        btn_cancel = QPushButton("Cancel")
        btn_cancel.clicked.connect(self.reject)
        btn_row.addWidget(btn_cancel)
        btn_row.addWidget(btn_ok)
        outer.addLayout(btn_row)
        self._pages = tuple(
            page
            for page in (general_page, readiness_page, slides_page, room_buffer_page, agents_page)
            if page is not None
        )
        self._buttons = btn_row
        self._fit_to_contents(self._pages, self._buttons)

    def _build_room_buffer_page(self, layout):
        group = QGroupBox("Room buffer")
        form = QFormLayout(group)

        self._room_buffer_enabled = QCheckBox(
            "Keep a rolling recording of the room microphone"
        )
        enabled = bool(
            self.config.get("room_buffer_enabled", DEFAULTS["room_buffer_enabled"])
        )
        self._room_buffer_enabled.setChecked(enabled)
        form.addRow("", self._room_buffer_enabled)

        note = QLabel(
            "Audio stays on this computer. Only a range you save, or an agent asks for, "
            "goes to Soniox.\nTell the people in the room that it records."
        )
        note.setObjectName("help")
        note.setWordWrap(True)
        form.addRow("", note)

        self._room_buffer_mic = QComboBox()
        form.addRow("Microphone", self._room_buffer_mic)

        keep_row = QHBoxLayout()
        self._room_buffer_hours = QSpinBox()
        self._room_buffer_hours.setRange(1, 336)
        self._room_buffer_hours.setValue(
            int(self.config.get("room_buffer_hours", DEFAULTS["room_buffer_hours"]))
        )
        keep_row.addWidget(self._room_buffer_hours)
        self._room_buffer_size_hint = QLabel()
        keep_row.addWidget(self._room_buffer_size_hint)
        keep_row.addStretch()
        form.addRow("Keep", keep_row)

        self._room_buffer_bitrate = QComboBox()
        for bitrate, label in ROOM_BUFFER_QUALITIES:
            self._room_buffer_bitrate.addItem(label, bitrate)
        stored_bitrate = self.config.get(
            "room_buffer_bitrate", DEFAULTS["room_buffer_bitrate"]
        )
        idx = self._room_buffer_bitrate.findData(stored_bitrate)
        self._room_buffer_bitrate.setCurrentIndex(idx if idx >= 0 else 1)
        form.addRow("Quality", self._room_buffer_bitrate)

        silence_row = QHBoxLayout()
        self._room_buffer_silence = QSpinBox()
        self._room_buffer_silence.setRange(1, 30)
        self._room_buffer_silence.setValue(
            int(
                self.config.get(
                    "room_buffer_silence_minutes", DEFAULTS["room_buffer_silence_minutes"]
                )
            )
        )
        silence_row.addWidget(self._room_buffer_silence)
        silence_row.addWidget(QLabel("minutes of silence end a conversation"))
        silence_row.addStretch()
        form.addRow("Conversation start (advanced)", silence_row)

        folder = self._room_buffer_folder()
        folder_row = QHBoxLayout()
        self._room_buffer_folder_edit = QLineEdit(str(folder))
        self._room_buffer_folder_edit.setReadOnly(True)
        self._room_buffer_folder_edit.setCursorPosition(0)
        folder_row.addWidget(self._room_buffer_folder_edit, 1)
        open_btn = QPushButton("Open")
        open_btn.clicked.connect(self._open_room_buffer_folder)
        folder_row.addWidget(open_btn)
        form.addRow("Folder", folder_row)

        status_col = QVBoxLayout()
        status_col.setSpacing(4)
        status_top = QHBoxLayout()
        status_top.setSpacing(6)
        self._room_buffer_dot = Dot("text.tertiary", 8)
        self._room_buffer_status_line = QLabel("Off")
        status_top.addWidget(self._room_buffer_dot)
        status_top.addWidget(self._room_buffer_status_line, 1)
        status_col.addLayout(status_top)
        self._room_buffer_status_detail = QLabel("")
        self._room_buffer_status_detail.setObjectName("help")
        self._room_buffer_status_detail.setWordWrap(True)
        status_col.addWidget(self._room_buffer_status_detail)

        delete_row = QHBoxLayout()
        self._room_buffer_delete_btn = QPushButton("Delete buffer now…")
        self._room_buffer_delete_btn.setProperty("variant", "dangerOutline")
        self._room_buffer_delete_btn.clicked.connect(self._delete_room_buffer)
        delete_row.addWidget(self._room_buffer_delete_btn)
        delete_row.addStretch()
        status_col.addLayout(delete_row)
        form.addRow("Status", status_col)

        layout.addWidget(group)

        card = QFrame()
        card.setObjectName("warningCard")
        card_row = QHBoxLayout(card)
        card_row.setContentsMargins(14, 12, 14, 12)
        card_row.setSpacing(12)
        card_text = QVBoxLayout()
        card_text.setSpacing(2)
        card_title = QLabel("The buffer records only while Meeting Recorder runs.")
        card_title.setObjectName("warningTitle")
        card_title.setWordWrap(True)
        card_body = QLabel(
            "Start it when you sign in to Windows, so the buffer runs after every restart."
        )
        card_body.setWordWrap(True)
        card_text.addWidget(card_title)
        card_text.addWidget(card_body)
        card_row.addLayout(card_text, 1)
        self._room_buffer_autostart_btn = QPushButton("Start at sign-in")
        self._room_buffer_autostart_btn.setProperty("variant", "primary")
        self._room_buffer_autostart_btn.clicked.connect(self._enable_windows_sign_in)
        card_row.addWidget(self._room_buffer_autostart_btn)
        self._room_buffer_autostart_card = card
        layout.addWidget(card)
        layout.addStretch()

        self._room_buffer_enabled.toggled.connect(self._sync_room_buffer_fields)
        self._room_buffer_enabled.toggled.connect(self._sync_room_buffer_autostart_card)
        self._room_buffer_hours.valueChanged.connect(self._update_room_buffer_size_hint)
        self._room_buffer_bitrate.currentIndexChanged.connect(self._update_room_buffer_size_hint)
        self._sync_room_buffer_fields(enabled)
        self._update_room_buffer_size_hint()
        self._refresh_room_buffer_status()
        self._sync_room_buffer_autostart_card()

    def _enable_windows_sign_in(self):
        if self._windows_login is not None:
            self._windows_login.setChecked(True)

    def _sync_room_buffer_autostart_card(self):
        if (
            self._room_buffer_autostart_card is None
            or self._room_buffer_enabled is None
            or self._windows_login is None
        ):
            return
        self._room_buffer_autostart_card.setVisible(
            self._room_buffer_enabled.isChecked() and not self._windows_login.isChecked()
        )

    def _room_buffer_folder(self):
        if self._room_buffer is not None:
            return self._room_buffer.folder
        return room_buffer_storage.buffer_dir()

    def _open_room_buffer_folder(self):
        folder = self._room_buffer_folder()
        folder.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))

    def _sync_room_buffer_fields(self, enabled):
        for widget in (
            self._room_buffer_mic,
            self._room_buffer_hours,
            self._room_buffer_bitrate,
            self._room_buffer_silence,
        ):
            widget.setEnabled(bool(enabled))

    def _update_room_buffer_size_hint(self):
        hours = self._room_buffer_hours.value()
        bitrate = self._room_buffer_bitrate.currentData() or DEFAULTS["room_buffer_bitrate"]
        self._room_buffer_size_hint.setText(_format_estimated_size(hours, bitrate))

    def _refresh_room_buffer_status(self):
        if self._room_buffer_status_line is None:
            return
        if self._room_buffer is None:
            self._room_buffer_dot.set_tint("text.tertiary")
            self._room_buffer_status_line.setText("Off")
            self._room_buffer_status_detail.setText("")
            return
        st = self._room_buffer.status()
        if st.state == "recording":
            tint = "accent"
            if st.started_at is not None:
                since = st.started_at.astimezone().strftime("%Y-%m-%d %H:%M")
                line = f"Recording since {since}"
            else:
                line = "Recording"
        elif st.state == "starting":
            tint = "accent"
            line = "Starting…"
        elif st.state == "paused":
            tint = "text.tertiary"
            if st.paused_until is not None:
                until = st.paused_until.astimezone().strftime("%H:%M")
                line = f"Paused until {until}"
            else:
                line = "Paused"
        elif st.state == "missing":
            tint = "warning"
            line = "Microphone missing (retrying every 5 s)"
        elif st.state == "failed":
            tint = "error"
            line = f"Stopped: {st.error}" if st.error else "Stopped"
        elif st.state == "off":
            tint = "text.tertiary"
            line = "Off"
        elif st.state == "unsupported":
            tint = "text.tertiary"
            line = "Unavailable on this platform"
        else:
            raise ValueError(f"unknown room buffer state: {st.state}")

        self._room_buffer_dot.set_tint(tint)
        self._room_buffer_status_line.setText(line)

        if st.kept_seconds > 0 or st.size_bytes > 0:
            parts = [
                f"{_format_kept_duration(st.kept_seconds)} kept",
                _format_size(st.size_bytes),
            ]
            if st.gaps:
                last_gap = st.gaps[-1]
                when = last_gap.at.astimezone().strftime("%Y-%m-%d %H:%M")
                noun = "gap" if len(st.gaps) == 1 else "gaps"
                parts.append(f"{len(st.gaps)} {noun}: {when} ({last_gap.reason})")
            self._room_buffer_status_detail.setText(" · ".join(parts))
        else:
            self._room_buffer_status_detail.setText("No audio kept yet")

    def _delete_room_buffer(self):
        reply = QMessageBox.question(
            self,
            "Delete room buffer",
            "Delete all recorded room buffer segments?\n"
            "Clips already saved in your library are kept.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        if self._room_buffer is not None:
            self._room_buffer.delete_all()
        else:
            room_buffer_storage.delete_all(self._room_buffer_folder())
        self._refresh_room_buffer_status()

    def _build_slides_page(self, layout):
        group = QGroupBox("Slide snapshots")
        form = QFormLayout(group)
        note = QLabel(
            "These values decide when Slides keeps a snapshot of the meeting window. "
            "OK applies them at once, also to a recording that is running.")
        note.setWordWrap(True)
        form.addRow(note)
        tuning = SlideTuning.from_config(self.config.get("slide_tuning"))
        self._slide_spins = {}
        for name, (label, unit, decimals, step, tip) in SLIDE_FIELDS.items():
            spin = QDoubleSpinBox()
            spin.setRange(*SLIDE_RANGES[name])
            spin.setDecimals(decimals)
            spin.setSingleStep(step)
            spin.setSuffix(unit)
            spin.setValue(getattr(tuning, name))
            self._slide_spins[name] = spin
            form.addRow(self._explained(label, tip), spin)
        defaults = QPushButton("Restore defaults")
        defaults.clicked.connect(self._restore_slide_defaults)
        form.addRow("", defaults)
        layout.addWidget(group)
        layout.addStretch()

    def _build_agents_page(self, layout):
        group = QGroupBox("Local API")
        form = QFormLayout(group)
        note = QLabel(
            "Lets an AI agent or a script on this computer control Meeting Recorder over HTTP "
            "on 127.0.0.1: start and stop a recording, transcribe, summarize, rename, move "
            "and delete recordings. Every request needs the token. Agents on this computer "
            "read it from the record file, which exists while the API is allowed.")
        note.setWordWrap(True)
        form.addRow(note)
        self._local_api_enabled = QCheckBox("Allow the local API")
        self._local_api_enabled.setChecked(bool(self.config.get("api_enabled")))
        form.addRow("", self._local_api_enabled)
        self._local_api_port = QSpinBox()
        self._local_api_port.setRange(*API_PORT_RANGE)
        self._local_api_port.setValue(self.config.get("api_port", DEFAULTS["api_port"]))
        form.addRow("Port", self._local_api_port)

        token_row = QWidget()
        token_layout = QHBoxLayout(token_row)
        token_layout.setContentsMargins(0, 0, 0, 0)
        token_layout.setSpacing(4)
        # Hidden, because this window may well be on a shared screen during a call.
        self._local_api_token = QLineEdit(self.config.get("api_token") or "")
        self._local_api_token.setReadOnly(True)
        self._local_api_token.setEchoMode(QLineEdit.EchoMode.Password)
        self._local_api_token.setPlaceholderText("Created when you allow the API")
        token_layout.addWidget(self._local_api_token, 1)
        copy = QPushButton("Copy")
        copy.clicked.connect(
            lambda: QApplication.clipboard().setText(self._local_api_token.text()))
        token_layout.addWidget(copy)
        renew = QPushButton("New token")
        renew.setToolTip("Replace the token; clients that kept the old one are refused.")
        renew.clicked.connect(lambda: self._local_api_token.setText(new_token()))
        token_layout.addWidget(renew)
        form.addRow("Bearer token", token_row)
        status = QLabel(self._api.status() if self._api is not None else "Off")
        status.setWordWrap(True)
        form.addRow("Status", status)
        form.addRow("Record file", self._copyable(str(RECORD_PATH)))
        layout.addWidget(group)

        skill_group = QGroupBox("Agent skill")
        skill_form = QFormLayout(skill_group)
        skill_note = QLabel(
            "The skill tells Claude Code and Codex how to use the local API through the "
            "mrctl.py client beside it. Install it once, and again after an update.")
        skill_note.setWordWrap(True)
        skill_form.addRow(skill_note)
        skill_form.addRow("Skill folder", self._copyable(str(SKILL_SOURCE)))
        install = QPushButton("Install for Claude Code and Codex")
        install.clicked.connect(self._install_skill)
        skill_form.addRow("", install)
        self._skill_result = QLabel("")
        self._skill_result.setWordWrap(True)
        self._skill_result.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        skill_form.addRow(self._skill_result)
        layout.addWidget(skill_group)
        layout.addStretch()

    def _install_skill(self):
        try:
            results = install_skill()
        except OSError as error:
            self._skill_result.setText(f"Not installed: {error}")
            return
        lines = []
        for agent, target, status in results:
            if status in ("installed", "updated"):
                lines.append(f"{agent}: {status} in {target}")
            elif status == "linked":
                lines.append(f"{agent}: {target} is a link and was left as it is")
            elif status == "refused":
                lines.append(f"{agent}: {target} holds another skill and was left as it is")
            else:
                raise ValueError(f"unknown skill install status: {status}")
        self._skill_result.setText("\n".join(lines))

    def _explained(self, label, explanation):
        """A form label with an (i) button that shows the explanation on hover or click."""
        row = QWidget()
        row_layout = QHBoxLayout(row)
        row_layout.setContentsMargins(0, 0, 0, 0)
        row_layout.setSpacing(4)
        row_layout.addWidget(QLabel(label))
        info = QToolButton()
        info.setAutoRaise(True)
        info.setCursor(Qt.CursorShape.WhatsThisCursor)
        info.setIcon(icons.icon("info", theme.solid("text.secondary"), 14))
        info.setIconSize(QSize(14, 14))
        info.setAccessibleName(f"About {label}")
        # Rich text, so Qt wraps the tooltip instead of drawing one very long line.
        text = f"<p>{html.escape(explanation)}</p>"
        info.setToolTip(text)
        info.clicked.connect(
            lambda: QToolTip.showText(info.mapToGlobal(info.rect().bottomLeft()), text, info))
        row_layout.addWidget(info)
        row_layout.addStretch()
        return row

    def _restore_slide_defaults(self):
        for name, value in SlideTuning().to_config().items():
            self._slide_spins[name].setValue(value)

    def _fit_to_contents(self, pages, buttons):
        """Open large enough to show every tab; scroll only on a screen too small for it."""
        available = self.screen().availableGeometry()
        margins = self.layout().contentsMargins()
        scroll = pages[0][0]
        frame = 2 * scroll.frameWidth() + 2 * self._tabs.style().pixelMetric(
            self._tabs.style().PixelMetric.PM_DefaultFrameWidth)
        chrome_width = margins.left() + margins.right() + frame
        chrome_height = (margins.top() + margins.bottom() + frame + 2 * self.layout().spacing()
                         + self._tabs.tabBar().sizeHint().height() + buttons.sizeHint().height())
        contents = [page.widget() for page, _ in pages]
        widest = max(content.minimumSizeHint().width() for content in contents)
        width = min(max(CONTENT_WIDTH, widest),
                    int(available.width() * SCREEN_SHARE) - chrome_width)
        # Wrapped labels need more height the narrower they are.
        height = max(self._content_height(content, width) for content in contents)
        limit = int(available.height() * SCREEN_SHARE) - chrome_height
        if height > limit:
            height = limit
            width += scroll.verticalScrollBar().sizeHint().width()
        self.resize(width + chrome_width, height + chrome_height)

    def _copyable(self, text):
        """A read-only value with a button that puts it on the clipboard."""
        row = QWidget()
        row_layout = QHBoxLayout(row)
        row_layout.setContentsMargins(0, 0, 0, 0)
        row_layout.setSpacing(4)
        value = QLineEdit(text)
        value.setReadOnly(True)
        value.setCursorPosition(0)
        row_layout.addWidget(value, 1)
        button = QToolButton()
        button.setProperty("variant", "quiet")
        button.setToolTip("Copy to clipboard")

        def show(copied):
            glyph, tint = ("check", "success") if copied else ("copy", "text.secondary")
            button.setIcon(icons.icon(glyph, theme.solid(tint), 16))
            button.setIconSize(QSize(16, 16))
            button.setToolTip("Copied" if copied else "Copy to clipboard")

        # Owned by the button, so a dialog closed within the delay takes the timer along.
        reset = QTimer(button)
        reset.setSingleShot(True)
        reset.setInterval(int(COPIED_SECONDS * 1000))
        reset.timeout.connect(lambda: show(False))

        def copy():
            QApplication.clipboard().setText(text)
            show(True)
            reset.start()

        button.clicked.connect(copy)
        show(False)
        row_layout.addWidget(button)
        return row

    @staticmethod
    def _content_height(contents, width):
        height = contents.layout().totalHeightForWidth(width)
        return height if height >= 0 else contents.sizeHint().height()

    def _browse_dir(self):
        d = QFileDialog.getExistingDirectory(self, "Select output directory", self._dir_edit.text())
        if d:
            self._dir_edit.setText(d)

    def _refresh_browser_status(self):
        if self._browser_agent is None:
            message = "Available after Meeting Recorder starts"
        elif not self._browser_agent.status().active:
            message = (
                "Not connected: meeting detection is off. Check the box above and press OK."
                if not self._meeting_detection.isChecked()
                else "Connects when you press OK."
            )
        else:
            status = self._browser_agent.status()
            lines = [status.summary.removeprefix("Browser Agent: ")]
            for profile in status.profiles:
                tools = ", ".join(profile.tools) or "no meeting tools enabled"
                suffix = f" ({profile.error})" if profile.error else ""
                lines.append(f"{profile.label}: {tools}{suffix}")
            lines.extend(status.errors)
            message = "\n".join(lines)
        if message == self._browser_status.text():
            return
        self._browser_status.setText(message)
        # The profile list arrives after the dialog opened; grow with it instead of scrolling.
        if hasattr(self, "_pages"):
            QTimer.singleShot(0, lambda: self._fit_to_contents(self._pages, self._buttons))

    def _refresh_native_status(self):
        if self._meeting_detector is None:
            message = "Available after Meeting Recorder starts"
        else:
            status = self._meeting_detector.diagnostics()
            if not status.scanned:
                message = "Waiting for the first scan"
            else:
                native = "OK" if status.native_available else "unavailable"
                visible = ", ".join(status.visible_apps) or "none"
                matched = ", ".join(status.matched_apps) or "none"
                message = (
                    f"Native window scan: {native}. Visible supported apps: {visible}. "
                    f"Matched calls: {matched}. Teams media monitor: {status.teams_media}."
                )
                if status.error:
                    message += f" Last error: {status.error}"
        self._native_status.setText(message)

    def _populate_devices(self):
        try:
            backend = create_backend()

            self._system_combo.addItem("Default", None)
            self._system_combo.addItem("None (microphone only)", SYSTEM_SOURCE_NONE)
            for dev in backend.list_system_sources():
                self._system_combo.addItem(dev.name, dev.name)

            self._mic_combo.addItem("Default", None)
            mics = backend.list_microphones()
            for dev in mics:
                self._mic_combo.addItem(dev.name, dev.name)

            self._select_stored(self._system_combo, self.config.get("system_source_name"))
            self._select_stored(self._mic_combo, self.config.get("mic_source_name"))

            if self._room_buffer_mic is not None:
                self._room_buffer_mic.addItem("Default", None)
                for dev in mics:
                    self._room_buffer_mic.addItem(dev.name, dev.name)
                self._select_stored(
                    self._room_buffer_mic, self.config.get("room_buffer_mic")
                )

            backend.close()
        except Exception as e:
            self._system_combo.addItem(f"Error: {e}", None)
            self._mic_combo.addItem(f"Error: {e}", None)
            if self._room_buffer_mic is not None:
                self._room_buffer_mic.addItem(f"Error: {e}", None)

    @staticmethod
    def _select_stored(combo, stored):
        """Preselect the stored device, keeping Default when it is gone or never set."""
        if stored is None:
            return
        idx = combo.findData(stored)
        if idx < 0:
            combo.addItem(f"Unavailable — {stored}", stored)
            idx = combo.count() - 1
        combo.setCurrentIndex(idx)

    def _save_and_close(self):
        launch_at_login = self._launch_at_login.isChecked()
        # Only an explicit change to the preference may register; a refresh or unrelated
        # Save must never reverse external revocation.
        if launch_at_login != self._login_original and not self._set_login(launch_at_login):
            return
        self.config["output_dir"] = self._dir_edit.text()
        self.config["meeting_detection"] = self._meeting_detection.isChecked()
        self.config["calendar_detection"] = self._calendar_detection.isChecked()
        self.config["automatic_recording"] = self._automatic_recording.isChecked()
        self.config["native_call_detection"] = self._native_calls.isChecked()
        self.config["launch_at_login"] = launch_at_login
        self.config["auto_stop_recording"] = self._auto_stop.isChecked()
        self.config["auto_transcribe"] = self._auto_transcribe.isChecked()
        self.config["minimize_to_tray"] = self._minimize_to_tray.isChecked()
        self.config["auto_start_delay_seconds"] = self._start_delay.value()
        self.config["auto_stop_delay_seconds"] = self._stop_delay.value()
        self.config["meeting_end_grace_seconds"] = self._end_grace.value()
        self.config["notification_style"] = self._notification_style.currentData()

        lang_map = {0: "cs", 1: "en", 2: "auto"}
        self.config["language"] = lang_map.get(self._lang_combo.currentIndex(), "en")

        self.config["enable_translation"] = self._translate_check.isChecked()

        target_map = {0: "en", 1: "cs"}
        self.config["translation_target"] = target_map.get(
            self._translate_target.currentIndex(), "en"
        )

        self.config["system_source_name"] = self._system_combo.currentData()
        self.config["mic_source_name"] = self._mic_combo.currentData()
        self.config["system_volume"] = self._system_vol.value() / 100.0
        self.config["mic_volume"] = self._mic_vol.value() / 100.0
        self.config["slide_tuning"] = {
            name: spin.value() for name, spin in self._slide_spins.items()}
        self.config["api_enabled"] = self._local_api_enabled.isChecked()
        self.config["api_port"] = self._local_api_port.value()
        if self.config["api_enabled"] and not self._local_api_token.text():
            self._local_api_token.setText(new_token())
        self.config["api_token"] = self._local_api_token.text() or None

        if self._room_buffer_enabled is not None:
            self.config["room_buffer_enabled"] = self._room_buffer_enabled.isChecked()
            self.config["room_buffer_mic"] = self._room_buffer_mic.currentData()
            self.config["room_buffer_hours"] = self._room_buffer_hours.value()
            self.config["room_buffer_bitrate"] = self._room_buffer_bitrate.currentData()
            self.config["room_buffer_silence_minutes"] = self._room_buffer_silence.value()

        if sys.platform == "win32" and self._windows_login is not None:
            win_login = self._windows_login.isChecked()
            if win_login != self._windows_login_original:
                try:
                    windows_login.set_enabled(win_login)
                except OSError as error:
                    QMessageBox.warning(self, "Start at sign-in", str(error))
                    return
                self._windows_login_original = win_login

        entered_key = self._api_key_edit.text().strip()
        if entered_key:
            try:
                secrets.set_api_key(entered_key)
            except secrets.SecretsError as e:
                QMessageBox.warning(self, "API Key", str(e))
                return

        self.accept()

    def _set_login(self, enabled):
        try:
            macos_login.set_login_item_enabled(enabled)
        except RuntimeError as error:
            QMessageBox.warning(self, "Launch at login", str(error))
            return False
        self._launch_at_login.setChecked(enabled)
        self._login_original = enabled
        self.config["launch_at_login"] = enabled
        self._refresh_readiness()
        return True

    def _refresh_readiness(self):
        status = macos_login.login_item_status()
        self._login_status.setText(status.state + (f" — {status.error}" if status.error else ""))
        lines = [
            "Window/media/browser signals are advisory. Native call controls require "
            "Accessibility access and tested app-version approval (or supervised test mode)."
        ]
        if self._lifecycle:
            native = self._lifecycle.notifications.status
            lines.append(
                f"Notifications: {native.authorization}; alerts: {native.alerts}; "
                f"sound: {native.sound}. {native.error}"
            )
            ready, reason = self._lifecycle.window._automatic_capture_ready()
            lines.append(f"Automatic capture ready: {ready}; {reason}")
            lines.append(
                f"Recording: {self._lifecycle.controller.state}; "
                f"countdown: {self._lifecycle.controller.remaining}"
            )
            test = self._lifecycle.window._last_capture_test
            if test:
                matches = all(
                    test["config"].get(key) == self.config.get(key)
                    for key in ("system_source_name", "mic_source_name")
                )
                lines.append(
                    f"Last capture: {test['status']}; time {test['time']:.0f}; "
                    f"resolved system: {test['system']}; mic: {test['mic']}; "
                    f"matches saved devices: {matches}; frames: {test.get('frames', 'unknown')}"
                )
            else:
                lines.append(
                    "System audio: not tested. OS permission does not prove received audio."
                )
        else:
            lines.append("Notifications / capture: not tested in this process.")
        lines.append("Microphone: " + self._microphone_status())
        lines.append(f"Soniox (optional): {self._credential_status}. Recording needs no key.")
        lines.append(
            "Calendar: opt-in; Accessibility is used only for native call controls. "
            "Focus may suppress banners."
        )
        if self._lifecycle:
            native = self._lifecycle.native
            lines.append(
                f"Native call-control access: {native.permission}; "
                f"supervised test: {native.testing}"
            )
        self._readiness.setText("\n".join(lines))
        if hasattr(self, "_native_call_status"):
            self._refresh_native_calls()

    @staticmethod
    def _microphone_status():
        return microphone_permission()

    def _refresh_native_calls(self):
        if not self._lifecycle:
            self._native_call_status.setText("Available in the running recorder")
            return
        info = self._lifecycle.native.diagnostics()
        age = f"{info['age_seconds']:.1f}s" if info["age_seconds"] is not None else "not sampled"
        parts = [
            f"Accessibility: {info['permission']}; enabled: {info['enabled']}; "
            f"probe busy: {info['busy']}; sample age: {age}"
        ]
        if info["testing"]:
            parts.append(
                f"Window-absence stopping: {'armed' if info.get('testing_absence') else 'off'}"
            )
            parts.append(
                "SUPERVISED TEST: automatic start/stop temporarily enabled; "
                "stay present and use Cancel/Keep Recording/Stop if needed. "
                "Ending or expiring the test leaves an active recording running."
            )
        for app in info["apps"]:
            parts.append(
                f"{PROFILES[app['bundle']]} {app['version']}: {app['state']}; "
                f"complete: {app['complete']}; controls: {', '.join(app['controls'])}; "
                f"tracked state: {', '.join(app['tracked_states']) or 'none'}; "
                f"approved: {app['approved']}; reason: {app['reason']}"
                f"; closure watch: {app.get('closure_watch', 'unavailable')}; "
                f"closed call windows: {app.get('closed_window_count', 0)}; "
                f"empty inventory confirmed: {app.get('empty_windows_confirmed', False)}"
            )
        if info["error"]:
            parts.append(info["error"])
        self._native_call_status.setText("\n".join(parts))

    def _request_native_accessibility(self):
        if sys.platform == "darwin":
            import ApplicationServices as AX

            AX.AXIsProcessTrustedWithOptions({AX.kAXTrustedCheckOptionPrompt: True})
            if self._lifecycle:
                self._lifecycle.native.request()

    def _arm_native_test(self):
        if not self._lifecycle:
            return
        if self._lifecycle.native.permission != "granted":
            QMessageBox.information(
                self,
                "Accessibility required",
                "Enable native call inspection, save Settings, then grant "
                "the installed recorder Accessibility access and refresh.",
            )
            return
        ready, reason = self._lifecycle.window._automatic_capture_ready()
        if not ready:
            QMessageBox.information(self, "Test audio first", reason)
            return
        if not self._lifecycle.arm_native_test(
            self._native_app.currentData(), self._test_absence.isChecked()
        ):
            QMessageBox.information(self, "Audio busy", "Finish the current audio operation first.")
        self._refresh_native_calls()

    def _end_native_test(self):
        if self._lifecycle:
            self._lifecycle.end_native_test()
        self._refresh_native_calls()

    def _export_native_diagnostics(self):
        if not self._lifecycle:
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "Export call-control diagnostics", "native-call-diagnostics.json", "JSON (*.json)"
        )
        if path:
            try:
                controller = self._lifecycle.controller
                self._lifecycle.native.export_diagnostics(
                    path,
                    {
                        "state": controller.state,
                        "origin": controller.origin,
                        "remaining": controller.remaining,
                        "events": list(self._lifecycle.events),
                    },
                )
            except OSError as error:
                QMessageBox.warning(self, "Could not export diagnostics", str(error))

    def _approve_native_version(self):
        if not self._lifecycle:
            return
        native = self._lifecycle.native
        bundle = self._native_app.currentData()
        if not self._native_checks.isChecked() or not native.can_approve(bundle):
            QMessageBox.information(
                self,
                "Complete supervised checks first",
                "Approval requires observed joined and confirmed ended states in this session "
                "plus the full real-call checklist. Unknown/hidden alone does not prove an end.",
            )
            return
        stored = dict(self.config.get("native_call_qualifications", {}))
        stored[bundle] = qualification_key(
            bundle, native.versions[bundle], native.signers[bundle]
        )
        self.config["native_call_qualifications"] = stored
        absence = dict(self.config.get("native_call_absence_qualifications", {}))
        if self._test_absence.isChecked() and "absence-stop" in native.transitions[bundle]:
            absence[bundle] = qualification_key(
                bundle, native.versions[bundle], native.signers[bundle]
            )
        else:
            absence.pop(bundle, None)
        self.config["native_call_absence_qualifications"] = absence
        QMessageBox.information(
            self,
            "Approval prepared",
            "Save Settings to apply approval for this app version. "
            "App or matcher updates require testing again.",
        )

    def _revoke_native_version(self):
        stored = dict(self.config.get("native_call_qualifications", {}))
        stored.pop(self._native_app.currentData(), None)
        self.config["native_call_qualifications"] = stored
        absence = dict(self.config.get("native_call_absence_qualifications", {}))
        absence.pop(self._native_app.currentData(), None)
        self.config["native_call_absence_qualifications"] = absence

    def _credential_result(self, status):
        self._credential_status = status
        self._refresh_readiness()

    def _request_microphone(self):
        if sys.platform == "darwin":
            import AVFoundation

            AVFoundation.AVCaptureDevice.requestAccessForMediaType_completionHandler_(
                AVFoundation.AVMediaTypeAudio, lambda granted: None
            )

    def _request_notifications(self):
        if self._lifecycle:
            self._lifecycle.notifications.request()

    def _test_notification(self):
        if self._lifecycle:
            self._lifecycle.notify("error", "Meeting Recorder notification test")

    def _test_audio(self):
        if self._lifecycle:
            self._lifecycle.window._test_audio()

    def event(self, event):
        if event.type() == QEvent.Type.WindowActivate and hasattr(self, "_readiness"):
            self._refresh_readiness()
            if self._lifecycle:
                self._lifecycle.notifications.refresh()
        return super().event(event)

    def select_tab(self, title):
        for i in range(self._tabs.count()):
            if self._tabs.tabText(i) == title:
                self._tabs.setCurrentIndex(i)
                return

    def get_config(self):
        return self.config
