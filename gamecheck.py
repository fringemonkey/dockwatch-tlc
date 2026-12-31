"""Check executable names without opening the game or any save files."""

import ctypes as c
from ctypes import wintypes as w


class Entry(c.Structure):
    _fields_ = [
        ("size", w.DWORD),
        ("usage", w.DWORD),
        ("pid", w.DWORD),
        ("heap", c.c_size_t),
        ("module", w.DWORD),
        ("threads", w.DWORD),
        ("parent", w.DWORD),
        ("priority", w.LONG),
        ("flags", w.DWORD),
        ("exe", w.WCHAR * 260),
    ]


def game_running():
    k = c.WinDLL("kernel32", use_last_error=True)
    k.CreateToolhelp32Snapshot.restype = w.HANDLE
    handle = k.CreateToolhelp32Snapshot(2, 0)
    if handle == w.HANDLE(-1).value:
        raise c.WinError(c.get_last_error())
    h = w.HANDLE(handle)
    try:
        row = Entry()
        row.size = c.sizeof(row)
        more = k.Process32FirstW(h, c.byref(row))
        if not more:
            raise c.WinError(c.get_last_error())
        while more:
            if row.exe.casefold().startswith(
                ("voyage", "thelastcaretaker", "the last caretaker")
            ):
                return True
            more = k.Process32NextW(h, c.byref(row))
        if c.get_last_error() != 18:  # ERROR_NO_MORE_FILES
            raise c.WinError(c.get_last_error())
        return False
    finally:
        k.CloseHandle(h)
