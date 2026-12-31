"""Windows application preference and the two Dockwatch palettes."""

import ctypes
import winreg
from tkinter import ttk

THEMES = ("System", "Light", "Dark")


def is_dark(mode):
    if mode != "System":
        return mode == "Dark"
    try:
        key = r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as settings:
            return winreg.QueryValueEx(settings, "AppsUseLightTheme")[0] == 0
    except OSError:
        return False


def title_bar(window, dark):
    # The Tk wrapper owns the non-client area. Older Windows ignores this flag.
    try:
        flag = ctypes.c_int(int(dark))
        hwnd = ctypes.c_void_p(int(window.wm_frame(), 0))
        ctypes.windll.dwmapi.DwmSetWindowAttribute(
            hwnd, 20, ctypes.byref(flag), ctypes.sizeof(flag)
        )
    except (AttributeError, OSError, ValueError):
        pass


def apply(window, dark):
    if dark:
        bg, panel, line, heading = "#0c1a23", "#132936", "#375461", "#203c4c"
        text, muted, accent = "#eef7fa", "#98b1be", "#86e4cf"
        ok, warning, warn_text = "#103f3d", "#533323", "#ffdcba"
        hover = "#305265"
    else:
        bg, panel, line, heading = "#eff4f5", "#ffffff", "#b8ced0", "#dce9ea"
        text, muted, accent = "#173746", "#546c74", "#006357"
        ok, warning, warn_text = "#d7f2e8", "#ffe3d4", "#712a0c"
        hover = "#cbe2e4"
    window.configure(bg=bg)
    # The milestone prompt uses classic Tk widgets, outside ttk's palette.
    for key, color in (
        ("background", bg),
        ("foreground", text),
        ("activeBackground", hover),
        ("activeForeground", text),
        ("insertBackground", text),
        ("selectBackground", "#007568"),
        ("selectForeground", "white"),
    ):
        window.option_add("*" + key, color)
    window.option_add("*Entry.background", panel)
    title_bar(window, dark)
    st = ttk.Style(window)
    st.configure(
        ".",
        background=bg,
        foreground=text,
        bordercolor=line,
        darkcolor=bg,
        lightcolor=bg,
        focuscolor=accent,
        font=("Segoe UI", 10),
    )
    st.configure("Accent.TLabel", foreground=accent)
    st.configure("Panel.TFrame", background=panel)
    st.configure("Panel.TLabel", background=panel)
    st.configure(
        "TButton", background=panel, padding=(11, 7), lightcolor=panel, darkcolor=panel
    )
    st.map(
        "TButton",
        background=[("disabled", heading), ("pressed", line), ("active", hover)],
        foreground=[("disabled", muted)],
        lightcolor=[("active", hover)],
        darkcolor=[("active", hover)],
        bordercolor=[("active", accent)],
    )
    st.configure(
        "Go.TButton",
        background="#007568",
        foreground="white",
        lightcolor="#007568",
        darkcolor="#007568",
        focuscolor="white",
    )
    st.map(
        "Go.TButton",
        background=[("disabled", heading), ("active", "#005a52")],
        foreground=[("disabled", muted)],
        lightcolor=[("active", "#005a52")],
        darkcolor=[("active", "#005a52")],
    )
    st.configure(
        "Treeview",
        rowheight=30,
        fieldbackground=panel,
        background=panel,
        foreground=text,
        borderwidth=0,
    )
    st.map(
        "Treeview",
        background=[("selected", "#007568")],
        foreground=[("selected", "white")],
    )
    st.configure(
        "Treeview.Heading",
        padding=6,
        background=heading,
        foreground=text,
        lightcolor=heading,
        darkcolor=heading,
    )
    st.map("Treeview.Heading", background=[("active", hover)])
    st.configure("TScrollbar", background=line, troughcolor=heading, arrowcolor=text)
    st.map(
        "TScrollbar", background=[("active", hover)], arrowcolor=[("disabled", muted)]
    )
    st.configure(
        "TEntry",
        fieldbackground=panel,
        foreground=text,
        insertcolor=text,
        padding=4,
        lightcolor=panel,
        darkcolor=panel,
    )
    st.map(
        "TEntry",
        fieldbackground=[("readonly", heading)],
        foreground=[("readonly", text)],
        bordercolor=[("focus", accent)],
    )
    st.configure(
        "TCombobox",
        fieldbackground=panel,
        background=panel,
        foreground=text,
        arrowcolor=text,
        padding=4,
        lightcolor=panel,
        darkcolor=panel,
    )
    st.map(
        "TCombobox",
        fieldbackground=[("readonly", panel)],
        foreground=[("readonly", text)],
        selectbackground=[("readonly", panel)],
        selectforeground=[("readonly", text)],
        background=[("active", hover)],
        bordercolor=[("focus", accent)],
    )
    for kind in ("TCheckbutton", "TRadiobutton"):
        st.configure(
            kind,
            background=bg,
            foreground=text,
            indicatorbackground=panel,
            indicatorforeground=text,
            padding=4,
        )
        st.map(
            kind,
            background=[("active", hover)],
            foreground=[("disabled", muted)],
            indicatorbackground=[("selected", "#86e4cf"), ("!selected", panel)],
            indicatorforeground=[("selected", "#102937")],
        )
    return (ok, accent), (warning, warn_text)
