"""Start with Windows for the current user. Nothing is stored in settings.json."""

import os
import sys
import tempfile
import winreg
from pathlib import Path

from safekeep import Problem

NAME = "DockwatchTLC"
FLAG = "--tray"
RUN = r"Software\Microsoft\Windows\CurrentVersion\Run"
# Task Manager and Windows Settings record their own on/off switch here.
APPROVED = (
    r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run"
)
LONGEST = 260  # Microsoft's documented limit for a Run command.


def _read(key):
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as k:
            return winreg.QueryValueEx(k, NAME)[0]
    except FileNotFoundError:
        return None


def _delete(key):
    if _read(key) is None:
        return
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, key, 0, winreg.KEY_SET_VALUE
        ) as k:
            winreg.DeleteValue(k, NAME)
    except FileNotFoundError:
        pass


def _write(command):
    with winreg.CreateKeyEx(
        winreg.HKEY_CURRENT_USER, RUN, 0, winreg.KEY_SET_VALUE
    ) as k:
        winreg.SetValueEx(k, NAME, 0, winreg.REG_SZ, command)


def command():
    if not getattr(sys, "frozen", False):
        raise Problem("Start with Windows needs the packaged Dockwatch-TLC.exe.")
    exe = Path(sys.executable)
    # Opening the EXE inside a ZIP runs a copy that Windows later deletes.
    if exe.resolve().is_relative_to(Path(tempfile.gettempdir()).resolve()):
        raise Problem(
            "Extract the ZIP to a permanent folder and run Dockwatch from there "
            "before turning on Start with Windows."
        )
    text = f'"{exe}" {FLAG}'
    if len(text) > LONGEST:
        raise Problem(
            "Move Dockwatch to a folder with a shorter path to start it with Windows."
        )
    return text


def enabled():
    try:
        saved = _read(RUN)
        # An entry for a deleted or moved EXE starts nothing.
        if not isinstance(saved, str) or not os.path.isfile(
            saved.removesuffix(" " + FLAG).strip('"')
        ):
            return False
        switch = _read(APPROVED)
        # An odd first byte means the user turned it off in Windows.
        return not (isinstance(switch, bytes) and switch and switch[0] & 1)
    except OSError:
        return False


def set_enabled(on):
    try:
        if on:
            _write(command())
            _delete(APPROVED)
        else:
            _delete(RUN)
            _delete(APPROVED)
    except OSError as e:
        raise Problem(f"Windows did not allow the startup change: {e}") from e


def refresh():
    """Follow a moved or updated EXE. Never adds an entry or overrides the Windows switch."""
    try:
        saved = _read(RUN)
        if saved and saved != command():
            _write(command())
    except (Problem, OSError):
        pass
