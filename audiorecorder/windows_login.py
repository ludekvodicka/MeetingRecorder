"""Windows sign-in startup via HKCU\\...\\Run (hidden in the system tray)."""

from __future__ import annotations

import contextlib
import subprocess
import sys

from audiorecorder.api.discovery import launch_command

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
VALUE_NAME = "MeetingRecorder"
BACKGROUND_FLAG = "--background"


def _get_winreg(reg=None):
    if reg is not None:
        return reg
    if sys.platform != "win32":
        return None
    import winreg

    return winreg


def build_command(
    command: list[str] | None = None,
    *,
    platform_name: str | None = None,
    executable=None,
    frozen: bool | None = None,
) -> str:
    """Format the command line written to the Windows Run registry value."""
    if command is None:
        argv, _cwd = launch_command(
            platform_name="win32" if platform_name is None else platform_name,
            executable=executable,
            frozen=frozen,
        )
    else:
        argv = list(command)
    if BACKGROUND_FLAG not in argv:
        argv.append(BACKGROUND_FLAG)
    return subprocess.list2cmdline(argv)


def is_enabled(*, reg=None, platform_name: str | None = None) -> bool:
    """Read the real HKCU Run entry so external removal (e.g. Task Manager) is reflected."""
    platform = sys.platform if platform_name is None else platform_name
    if platform != "win32":
        return False
    mod = _get_winreg(reg)
    if mod is None:
        return False
    try:
        with mod.OpenKey(mod.HKEY_CURRENT_USER, RUN_KEY) as key:
            value, _kind = mod.QueryValueEx(key, VALUE_NAME)
        return isinstance(value, str) and bool(value.strip())
    except (FileNotFoundError, OSError):
        return False


def set_enabled(
    enabled: bool,
    command: list[str] | None = None,
    *,
    reg=None,
    platform_name: str | None = None,
) -> None:
    """Write or delete the HKCU Run value for starting hidden at sign-in."""
    platform = sys.platform if platform_name is None else platform_name
    if platform != "win32":
        return
    mod = _get_winreg(reg)
    if mod is None:
        return
    with mod.CreateKey(mod.HKEY_CURRENT_USER, RUN_KEY) as key:
        if enabled:
            cmdline = build_command(command, platform_name=platform)
            mod.SetValueEx(key, VALUE_NAME, 0, mod.REG_SZ, cmdline)
        else:
            with contextlib.suppress(FileNotFoundError):
                mod.DeleteValue(key, VALUE_NAME)


def refresh_if_enabled(
    command: list[str] | None = None,
    *,
    reg=None,
    platform_name: str | None = None,
) -> bool:
    """Rewrite the Run entry with the current launch path when sign-in start is enabled."""
    if not is_enabled(reg=reg, platform_name=platform_name):
        return False
    set_enabled(True, command=command, reg=reg, platform_name=platform_name)
    return True
