"""Windows desktop client. Backups run one at a time on a worker thread."""

import ctypes
import json
import os
import queue
import sys
import tempfile
import threading
import time
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import ttk, messagebox, filedialog, simpledialog

from PIL import Image, ImageDraw
import appearance
import mirror
import online
import pystray
import startup
from pystray._util import win32 as tray_api
from safekeep import (
    GameActive,
    require_idle,
    Archive,
    HERE,
    LIVE,
    INTERVAL,
    Problem,
    atomic_json,
    entry_id,
    slot,
    normalize_slots,
)

CONFIG = HERE / "settings.json"
TITLE = "Dockwatch  /  TLC Save Manager"
NAVY = "#102937"


def logo():
    im = Image.new("RGBA", (128, 128))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle((1, 1, 126, 126), 28, fill=NAVY)
    d.polygon(
        [
            (26, 36),
            (64, 19),
            (102, 36),
            (102, 70),
            (90, 91),
            (64, 110),
            (38, 91),
            (26, 70),
        ],
        fill="#59e1bb",
    )
    d.line([(41, 61), (57, 77), (87, 44)], fill=NAVY, width=10)
    return im


def archives(settings, strict=True):
    src, root = (Path(settings[k]) for k in ("source", "archive"))
    if not all(p.is_absolute() and p.drive.endswith(":") for p in (src, root)):
        raise Problem("Choose absolute local drive paths.")
    rotation = src.parent / "SaveGameBackups"
    if src.name.lower() != "savegames" or root.name != "Dockwatch Backups":
        raise Problem("Choose the game's SaveGames folder and a backup location.")
    for folder in (src, rotation, LIVE, LIVE.parent / "SaveGameBackups", HERE):
        x, y = folder.resolve(), root.resolve()
        if x.is_relative_to(y) or y.is_relative_to(x):
            raise Problem(
                "Use a separate backup location outside the game and settings."
            )
    if not str(settings["limit"]).isascii() or not str(settings["limit"]).isdigit():
        raise Problem("Enter a whole number of GiB, or 0 for unlimited.")
    pair = Archive(src, root), Archive(rotation, root, history=True)
    for a in pair:
        a.slots = normalize_slots(settings.get("slots"))
        a.limit = int(settings["limit"]) * 1024**3
        if a.limit < 0:
            raise Problem("Choose a nonnegative archive limit.")
    if settings.get("cloud"):
        try:
            pair[0].mirror = mirror.Mirror(
                pair[0],
                settings["cloud"],
                settings.get("keep", mirror.KEEP),
                avoid=(src, rotation, LIVE, LIVE.parent / "SaveGameBackups", HERE),
            )
        except (Problem, OSError, TypeError, ValueError) as e:
            if strict:
                raise
            pair[0].mirror = mirror.Broken(e)
    if settings.get("online"):
        try:
            pair[0].online = online.Online(
                pair[0], settings["online"]["code"], settings["online"]["files"]
            )
        except (Problem, KeyError, TypeError, ValueError) as e:
            if strict:
                raise
            pair[0].online = online.Broken(e)
    return pair


def stamp(t):
    return datetime.fromtimestamp(t / 1e9).strftime("%Y-%m-%d  %H:%M:%S")


class Manager:
    def __init__(self, window, smoke=False, hidden=False):
        self.w = window
        self.jobs = queue.Queue()
        self.busy = False
        self.paused = False
        self.pair = None
        self.due = 0
        self.tray = None
        self.tray_ready = threading.Event()
        self.tray_missing = time.monotonic()
        self.tray_warned = False
        self.rows = {}
        self.listed = {}
        self.bad_records = []
        self.config = None
        self.current = None
        self.next_refresh = 0
        self.last_alert = None
        w = window
        w.title(TITLE + "    •    0.1.0 Beta 10")
        w.geometry("1020x650")
        w.minsize(850, 550)
        w.option_add("*Font", "{Segoe UI} 10")
        ttk.Style(w).theme_use("clam")
        self.notice_error = False
        self.next_theme_check = 0
        self.theme = "System"
        self.dark = appearance.is_dark(self.theme)
        self.notice_colors = appearance.apply(w, self.dark)
        top = tk.Frame(w, bg=NAVY, padx=20, pady=14)
        top.pack(fill="x")
        tk.Label(
            top, text="Dockwatch", font=("Segoe UI", 20, "bold"), fg="white", bg=NAVY
        ).pack(side="left")
        tk.Label(
            top, text="  /  TLC SAVE MANAGER     BETA 10", fg="#86e4cf", bg=NAVY
        ).pack(side="left")
        for name, fn in [
            ("Exit", self.quit),
            ("Hide to tray", self.hide),
            ("Settings", self.settings),
        ]:
            ttk.Button(top, text=name, command=fn).pack(side="right", padx=3)
        self.coverage = tk.StringVar()
        tk.Label(top, textvariable=self.coverage, bg=NAVY, fg="#86e4cf").pack(
            side="left", padx=10
        )
        self.state = tk.StringVar(value="Choose Settings to begin.")
        self.notice = tk.Label(
            w,
            textvariable=self.state,
            anchor="w",
            justify="left",
            wraplength=810,
            padx=20,
            pady=9,
            bg=self.notice_colors[0][0],
            fg=self.notice_colors[0][1],
        )
        self.notice.pack(fill="x")
        bar = ttk.Frame(w)
        bar.pack(fill="x", padx=16, pady=12)
        self.controls = []
        for name, fn in [
            ("Back up now", self.backup),
            ("New milestone", self.milestone),
            ("Pause", self.pause),
            ("Open archive", self.open_archive),
            ("Online copy", self.online_copy),
        ]:
            b = ttk.Button(
                bar,
                text=name,
                command=fn,
                style="Go.TButton" if not self.controls else "TButton",
            )
            b.pack(side="left", padx=3)
            self.controls.append(b)
        self.usage = tk.StringVar()
        ttk.Label(bar, textvariable=self.usage).pack(side="right")
        self.message = tk.StringVar(value="Select a snapshot to inspect its files.")
        bottom = ttk.Frame(w)
        bottom.pack(side="bottom", fill="x", padx=18, pady=12)
        ttk.Label(
            bottom,
            textvariable=self.message,
            wraplength=790,
            anchor="w",
            justify="left",
        ).pack(fill="x", pady=6)
        for name, fn in [
            ("Verify snapshot", self.verify),
            ("Stage snapshot", self.stage),
            ("Stage selected slot", lambda: self.stage(True)),
        ]:
            b = ttk.Button(bottom, text=name, command=fn)
            b.pack(side="left", padx=(0, 7))
            self.controls.append(b)
        ttk.Label(
            bottom,
            text="Recovery copies only • Live saves stay untouched",
            style="Accent.TLabel",
        ).pack(side="right")
        self.panes = panes = tk.PanedWindow(
            w, orient="horizontal", sashwidth=7, bg=w["bg"], bd=0
        )
        panes.pack(fill="both", expand=True, padx=18)
        self.history = self.table(
            panes, "SNAPSHOTS", [("Captured", 148), ("Milestone / source", 178)]
        )
        self.file_header = tk.StringVar(value="FILES IN SNAPSHOT")
        self.files = self.table(
            panes,
            self.file_header,
            [("Slot", 82), ("Modified", 144), ("MiB", 60), ("Profile / file", 228)],
        )
        self.history.bind("<<TreeviewSelect>>", self.details)
        w.protocol("WM_DELETE_WINDOW", self.quit)
        self.enable(False)
        if not smoke:
            self.start_tray()
            if CONFIG.exists():
                self.load()
            else:
                w.after(200, self.settings)
            if hidden and self.pair:
                # The first backup reads every save. Let sign-in finish first.
                self.due = time.monotonic() + 60
                self.status("First check starts about a minute after sign-in.")
            elif hidden:
                # Setup or a settings problem needs the user. Never hide it.
                self.show()
            w.after(150, self.tick)

    def load(self):
        try:
            self.config = json.loads(CONFIG.read_text(encoding="utf8"))
            self.activate(self.config, strict=False)
        except Exception as e:
            # A drive may still be starting up after sign-in. Try again shortly.
            self.status(str(e) or type(e).__name__, True)
            self.due = time.monotonic() + INTERVAL

    def check_tray(self):
        # Without a tray icon, a hidden window could not be reopened.
        if (
            not self.tray_ready.is_set()
            and time.monotonic() - self.tray_missing > 30
            and self.w.state() == "withdrawn"
        ):
            self.w.iconify()
            self.tray_warned = True
            self.message.set(
                "Windows is not showing the tray icon, so this window is open instead. "
                "Backups continue."
            )

    def enable(self, enabled):
        for b in self.controls:
            b.state(["!disabled" if enabled else "disabled"])

    def table(self, parent, title, cols):
        frame = ttk.Frame(parent, style="Panel.TFrame")
        parent.add(frame, minsize=250, stretch="always")
        ttk.Label(
            frame,
            **(
                {"textvariable": title}
                if isinstance(title, tk.StringVar)
                else {"text": title}
            ),
            style="Panel.TLabel",
            anchor="w",
            padding=(10, 8),
            font=("Segoe UI", 9, "bold"),
        ).pack(fill="x")
        tree = ttk.Treeview(
            frame, show="headings", columns=[c for c, _ in cols], selectmode="browse"
        )
        for c, size in cols:
            tree.heading(c, text=c, anchor="w")
            tree.column(c, width=size, minwidth=45)
        for axis, side, fill in [("x", "bottom", "x"), ("y", "right", "y")]:
            scroll = ttk.Scrollbar(
                frame,
                orient="horizontal" if axis == "x" else "vertical",
                command=getattr(tree, axis + "view"),
            )
            scroll.pack(side=side, fill=fill)
            tree.configure(**{axis + "scrollcommand": scroll.set})
        tree.pack(expand=True, fill="both")
        return tree

    def status(self, text, error=False):
        self.state.set(text)
        self.notice_error = error
        bg, fg = self.notice_colors[error]
        self.notice.configure(bg=bg, fg=fg)

    def apply_theme(self, mode):
        self.theme = mode if mode in appearance.THEMES else "System"
        self.dark = appearance.is_dark(self.theme)
        self.notice_colors = appearance.apply(self.w, self.dark)
        self.panes.configure(bg=self.w["bg"])
        self.status(self.state.get(), self.notice_error)

    def start_tray(self):
        def launch(icon, item):
            self.jobs.put(self.show)

        self.tray = pystray.Icon(
            "DockwatchTLC",
            logo(),
            TITLE,
            pystray.Menu(
                pystray.MenuItem("Open Dockwatch", launch, default=True),
                pystray.MenuItem("Exit", lambda icon, item: self.jobs.put(self.quit)),
            ),
        )

        # pystray answers 0 to unknown messages, which would refuse a sign-out.
        WM_QUERYENDSESSION = 0x11
        self.tray._message_handlers[WM_QUERYENDSESSION] = lambda w, l: 1

        def setup(icon):
            threading.Thread(target=self.keep_tray, daemon=True).start()

        threading.Thread(target=self.tray.run, args=(setup,), daemon=True).start()

    def tray_present(self):
        # Windows refuses to modify an icon that it is not showing.
        t = self.tray
        return bool(
            tray_api.Shell_NotifyIcon(
                tray_api.NIM_MODIFY,
                tray_api.NOTIFYICONDATAW(
                    cbSize=ctypes.sizeof(tray_api.NOTIFYICONDATAW),
                    hWnd=t._hwnd,
                    hID=id(t),
                    uFlags=0,
                ),
            )
        )

    def keep_tray(self):
        """Add the icon, and put it back whenever Windows loses it."""
        shown = False
        while not getattr(self, "closing", False):
            present = self.tray_present()
            if not present:
                if self.tray_ready.is_set():
                    self.tray_missing = time.monotonic()
                    self.tray_ready.clear()
                try:
                    self.tray.visible = False
                    self.tray.visible = True
                    present = self.tray_present()
                except OSError:
                    pass
            if present and not self.tray_ready.is_set():
                self.tray_ready.set()
                if shown or self.tray_warned:
                    self.jobs.put(
                        lambda: self.message.set(
                            "Windows lost the tray icon. Dockwatch put it back."
                        )
                    )
                shown = True
                self.tray_warned = False
            # Retry quickly at first, then stay light on slower PCs.
            quick = not present and time.monotonic() - self.tray_missing < 30
            time.sleep(2 if quick else 30)

    def wait_for_tray(self, timeout=30):
        # Explorer may still be initializing during the first Windows login.
        if not self.tray_ready.wait(timeout):
            raise TimeoutError(f"Tray icon was not ready after {timeout} seconds")

    def show(self):
        self.w.deiconify()
        self.w.lift()
        # A window that started hidden has no title bar to color until now.
        self.w.update_idletasks()
        appearance.title_bar(self.w, self.dark)
        if self.pair and not self.rows and not getattr(self, "editing", False):
            # After a hidden start, list snapshots without waiting for a check.
            self.run(lambda: None, auto=True)

    def hide(self):
        if self.tray_ready.is_set():
            self.w.withdraw()
        else:
            self.w.iconify()

    def quit(self):
        if self.busy:
            self.message.set("Wait for the current operation to finish before exiting.")
            self.show()
            return
        self.closing = True
        if self.tray and self.tray_ready.is_set():
            self.tray.stop()
        online.stop_all()
        self.w.destroy()

    def settings(self):
        if self.busy:
            return
        self.editing = True
        try:
            self.edit_settings()
        finally:
            # A failed dialog must never leave automatic checks suspended.
            self.editing = False
            self.due = 0

    def edit_settings(self):
        self.status("Automatic checks suspended while this dialog is open.", True)
        t = tk.Toplevel(self.w)
        t.title("Backup settings")
        t.transient(self.w)
        t.resizable(False, False)
        t.grab_set()
        initial = (
            self.config
            if isinstance(self.config, dict)
            and all(k in self.config for k in ("source", "archive", "limit"))
            else dict(
                source=str(LIVE),
                archive=str(Path.home() / "Dockwatch Backups"),
                limit=20,
            )
        )
        values = {}
        for i, (key, label) in enumerate(
            [
                ("source", "Voyage SaveGames folder"),
                ("archive", "Backup folder • choose its parent to change it"),
                ("limit", "Archive data limit in GiB • 0 for unlimited"),
            ]
        ):
            v = values[key] = tk.StringVar(value=initial[key])
            ttk.Label(t, text=label).grid(
                row=i * 2, column=0, sticky="w", padx=16, pady=(12, 2)
            )
            ttk.Entry(
                t,
                textvariable=v,
                width=64,
                state="readonly" if key == "archive" else "normal",
            ).grid(row=i * 2 + 1, column=0, padx=16)
            if key != "limit":

                def browse(k=key):
                    path = filedialog.askdirectory(parent=t, mustexist=True)
                    if path:
                        values[k].set(
                            str(
                                Path(path) / "Dockwatch Backups"
                                if k == "archive"
                                else Path(path)
                            )
                        )

                ttk.Button(t, text="Browse", command=browse).grid(
                    row=i * 2 + 1, column=1, padx=(0, 16)
                )
        original = self.theme
        before = self.config
        theme = tk.StringVar(value=original)

        def preview():
            self.apply_theme(theme.get())
            t.configure(bg=self.w["bg"])
            appearance.title_bar(t, self.dark)

        t.configure(bg=self.w["bg"])
        appearance.title_bar(t, self.dark)
        appearance_row = ttk.Frame(t)
        appearance_row.grid(row=6, columnspan=2, sticky="ew", padx=16, pady=(10, 4))
        ttk.Label(appearance_row, text="Appearance").pack(side="left", padx=(0, 12))
        for mode in appearance.THEMES:
            ttk.Radiobutton(
                appearance_row, text=mode, variable=theme, value=mode, command=preview
            ).pack(side="left", padx=3)
        starts = startup.enabled()
        start = tk.BooleanVar(value=starts)
        ttk.Checkbutton(
            appearance_row, text="Start with Windows, in the tray", variable=start
        ).pack(side="right")

        chosen = initial.get("slots")
        if not isinstance(chosen, list):
            chosen = None
        all_slots = tk.BooleanVar(value=chosen is None)
        checks = {}
        section = ttk.Frame(t)
        section.grid(row=7, columnspan=2, sticky="ew", padx=16)

        def toggle_all():
            for v in checks.values():
                v.set(all_slots.get())

        def toggle_one():
            all_slots.set(False)

        ttk.Checkbutton(
            section, text="Protect all slots", variable=all_slots, command=toggle_all
        ).grid(row=0, columnspan=4, sticky="w")
        for i in range(8):
            section.columnconfigure(i % 4, weight=1)
            checks[i] = tk.BooleanVar(value=chosen is None or i in chosen)
            ttk.Checkbutton(
                section,
                text=f"File {i} / Slot {i + 1}",
                variable=checks[i],
                command=toggle_one,
            ).grid(row=1 + i // 4, column=i % 4, sticky="w")
        ttk.Label(
            t,
            justify="left",
            wraplength=max(552, int(5.6 * t.winfo_fpixels("1i"))),
            text="Protect matching file numbers across profiles, including autosaves and rotations. "
            "Choose File 0 for AutoSave_0 even if you use a different manual slot. "
            "Account files stay included. Existing snapshots stay intact.",
        ).grid(row=8, columnspan=2, sticky="w", padx=16, pady=(5, 8))
        ttk.Label(
            t,
            justify="left",
            wraplength=max(552, int(5.6 * t.winfo_fpixels("1i"))),
            text="The second copy is off unless you choose a folder. Your sync app does the uploading. "
            "Checks every 20 seconds after TLC closes. At the limit, backups pause. "
            "Changing folders leaves old archives in place.",
        ).grid(row=10, columnspan=2, sticky="w", padx=16, pady=(0, 12))

        OFF = "Off"
        cloud = tk.StringVar(value=initial.get("cloud") or OFF)
        keep = tk.StringVar(value=initial.get("keep", mirror.KEEP))
        second = ttk.Frame(t)
        second.grid(row=9, columnspan=2, sticky="ew", padx=16, pady=(0, 8))
        second.columnconfigure(0, weight=1)
        ttk.Label(second, text="Also keep a copy in OneDrive, Google Drive, Box...").grid(
            row=0, column=0, sticky="w", pady=(0, 2)
        )
        folders = [OFF] + [str(p) for p in mirror.candidates()]
        if cloud.get() not in folders:
            folders.append(cloud.get())
        ttk.Combobox(
            second, textvariable=cloud, values=folders, state="readonly"
        ).grid(row=1, column=0, sticky="ew", padx=(0, 16))

        def browse_cloud():
            path = filedialog.askdirectory(parent=t, mustexist=True)
            if path:
                cloud.set(str(Path(path)))

        ttk.Button(second, text="Browse", command=browse_cloud).grid(row=1, column=1)
        amount = ttk.Frame(second)
        amount.grid(row=2, columnspan=2, sticky="w", pady=(6, 0))
        ttk.Label(amount, text="Copy the newest").pack(side="left")
        ttk.Entry(amount, textvariable=keep, width=5).pack(side="left", padx=6)
        ttk.Label(amount, text="snapshots plus every milestone • 0 for all").pack(
            side="left"
        )

        def cancel():
            # The saved theme, if Save got that far before a problem.
            self.apply_theme(
                original if self.config is before else self.config.get("theme", original)
            )
            t.destroy()

        t.protocol("WM_DELETE_WINDOW", cancel)
        t.bind("<Escape>", lambda _: cancel())

        def save():
            try:
                cfg = {k: v.get().strip() for k, v in values.items()}
                cfg["theme"] = theme.get()
                cfg["slots"] = (
                    None
                    if all_slots.get()
                    else [i for i, v in checks.items() if v.get()]
                )
                if cfg["slots"] == []:
                    raise Problem("Choose at least one slot or protect all slots.")
                cfg["cloud"] = "" if cloud.get() == OFF else cloud.get()
                amount_text = keep.get().strip()
                cfg["keep"] = (
                    mirror.parse_keep(amount_text)
                    if amount_text or cfg["cloud"]
                    else mirror.KEEP
                )
                a, _ = archives(cfg)
                if initial.get("online"):
                    cfg["online"] = initial["online"]
                if a.mirror and cfg["cloud"] != initial.get("cloud"):
                    a.mirror.guard()
                if not a.live.is_dir() and not a.snapshots.is_dir():
                    raise Problem(
                        "Select the existing SaveGames folder or an existing archive."
                    )
                a.root.mkdir(parents=True, exist_ok=True)
                atomic_json(CONFIG, cfg)
                self.activate(cfg, strict=False)
                # Off also clears an entry that Windows has switched off.
                if start.get() != starts or not start.get():
                    try:
                        startup.set_enabled(start.get())
                    except Problem as e:
                        raise Problem(f"Your other settings were saved. {e}") from e
                t.destroy()
            except Exception as e:
                messagebox.showerror(TITLE, str(e), parent=t)

        actions = ttk.Frame(t)
        actions.grid(row=11, columnspan=2, pady=(0, 16))
        ttk.Button(actions, text="Cancel", command=cancel).pack(side="left", padx=4)
        ttk.Button(
            actions, text="Save settings", command=save, style="Go.TButton"
        ).pack(side="left", padx=4)
        t.update_idletasks()
        for row in (10, 8):
            # Preserve space for Save on compact high-DPI desktops.
            if t.winfo_reqheight() > t.winfo_screenheight() - 80:
                for note in t.grid_slaves(row=row):
                    note.grid_remove()
                t.update_idletasks()
        x = max(0, (t.winfo_screenwidth() - t.winfo_reqwidth()) // 2)
        y = max(0, (t.winfo_screenheight() - t.winfo_reqheight() - 60) // 2)
        t.geometry(f"+{x}+{y}")
        self.w.wait_window(t)
        if self.paused:
            self.status("Automatic checks paused", True)
        elif not self.pair:
            self.status("Choose Settings to begin.", True)

    def activate(self, cfg, strict=True):
        pair = archives(cfg, strict)
        if self.pair and self.pair[0].online:
            self.pair[0].online.stop()
        self.pair = pair
        self.config = cfg
        self.apply_theme(cfg.get("theme", "System"))
        slots = self.pair[0].slots
        self.coverage.set(
            "All slots" if slots is None else "Files " + ", ".join(map(str, slots))
        )
        self.file_header.set("FILES IN SNAPSHOT")
        self.rows.clear()
        self.history.delete(*self.history.get_children())
        self.files.delete(*self.files.get_children())
        self.current = None
        self.paused = False
        self.enable(True)
        self.controls[2].configure(text="Pause")
        self.due = 0
        self.message.set(cfg["archive"])
        self.status("Checking game status...")

    def pause(self):
        self.paused = not self.paused
        self.controls[2].configure(text="Resume" if self.paused else "Pause")
        self.due = 0
        self.status("Automatic checks paused" if self.paused else "Resuming…")

    def tick(self):
        if self.theme == "System" and time.monotonic() >= self.next_theme_check:
            self.next_theme_check = time.monotonic() + 5
            if self.dark != appearance.is_dark("System") and not getattr(
                self, "editing", False
            ):
                self.apply_theme("System")
        self.check_tray()
        while not self.jobs.empty():
            self.jobs.get()()
            if getattr(self, "closing", False):
                return
        if (
            self.pair
            and not self.busy
            and not self.paused
            and not getattr(self, "editing", False)
            and time.monotonic() >= self.due
        ):
            self.backup(auto=True)
        elif (
            not self.pair
            and not getattr(self, "editing", False)
            and time.monotonic() >= self.due
            and CONFIG.exists()
        ):
            self.load()
        self.w.after(180, self.tick)

    def catalog(self):
        a = self.pair[0]
        rows = {}
        listed = {}
        self.bad_records = []
        for key in a.keys():
            try:
                # Records never change once written, so read each one only once.
                st = (a.snapshots / (key + ".json")).stat()
                seen = (a.root, key, st.st_mtime_ns, st.st_size)
                if seen in self.listed:
                    rows[key] = listed[seen] = self.listed[seen]
                    continue
                data = a.read(key)
                label = data.get("title") or data["mode"]
                if data.get("slots"):
                    label = "Filtered / " + label
                if data.get("skipped"):
                    label = "INCOMPLETE / " + label
                rows[key] = listed[seen] = (data["at"][:19].replace("T", "  "), label)
            except (Problem, OSError, ValueError, KeyError, AttributeError, TypeError):
                self.bad_records.append(f"Unreadable record {key}.json")
        self.listed = listed
        used = (
            sum(x.stat().st_size for x in a.objects.iterdir())
            if a.objects.exists()
            else 0
        )
        return rows, used

    def display(self, info):
        rows, used = info
        cap = self.pair[0].limit
        self.usage.set(
            f"{len(rows)} snapshots   •   {used / 1024**3:.2f} GiB"
            + (f" / {cap // 1024**3} GiB" if cap else "")
        )
        if rows == self.rows:
            return
        old = self.current
        self.rows = rows
        self.history.delete(*self.history.get_children())
        for key, values in rows.items():
            self.history.insert("", "end", iid=key, values=values)
        if rows:
            key = old if old in rows else next(iter(rows))
            self.history.selection_set(key)
            self.history.see(key)
            self.details()

    def details(self, event=None):
        selected = self.history.selection()
        if not selected:
            return
        self.current = None
        self.files.delete(*self.files.get_children())
        try:
            data = self.pair[0].read(selected[0])
            scope = data.get("slots")
            self.file_header.set(
                "FILES IN SNAPSHOT"
                + (
                    "    •    File numbers " + ", ".join(map(str, scope))
                    if scope
                    else ""
                )
            )
            for f in data["files"]:
                self.files.insert(
                    "",
                    "end",
                    iid=entry_id(f),
                    values=(
                        slot(f["path"]) or "Other",
                        stamp(f["modified_ns"]),
                        f"{f['bytes'] / 1048576:.2f}",
                        f["path"],
                    ),
                )
            self.current = selected[0]
            if data.get("skipped"):
                self.message.set("Incomplete. Skipped " + ", ".join(data["skipped"]))
        except Exception as e:
            self.message.set(str(e))

    def run(self, fn, auto=False):
        if self.busy or not self.pair:
            return
        self.busy = True
        self.enable(False)
        if not auto:
            self.message.set("Working…")

        def worker():
            result = error = info = None
            try:
                result = fn()
            except Exception as e:
                error = str(e) or type(e).__name__
            try:
                if (
                    time.monotonic() >= self.next_refresh
                    or not self.rows
                    or not auto
                    or any(
                        a.checked_id and a.checked_id not in self.rows
                        for a in self.pair
                    )
                ):
                    info = self.catalog()
            except Exception as e:
                error = error or str(e)

            def finish():
                self.busy = False
                self.enable(True)
                if info is not None:
                    self.display(info)
                    self.next_refresh = time.monotonic() + 300
                if error:
                    self.status(error, True)
                    self.message.set(
                        "Operation incomplete. Check folders and free space."
                    )
                    if self.tray_ready.is_set():
                        self.tray.title = "Dockwatch • Backup needs attention"
                        if self.last_alert != error:
                            try:
                                self.tray.notify(error[:180], "Backup needs attention")
                            except Exception:
                                pass
                        self.last_alert = error
                elif result:
                    if auto:
                        self.status(result)
                        if self.tray_ready.is_set():
                            self.tray.title = TITLE
                    else:
                        msg, path, key = result
                        self.message.set(msg)
                        if key and self.history.exists(key):
                            self.history.selection_set(key)
                            self.history.see(key)
                        if path:
                            self.open_folder(path)
                warnings = list(
                    dict.fromkeys(
                        self.bad_records
                        + [line for ar in self.pair for line in ar.warnings]
                    )
                )
                # Only a real check can show that a problem is over.
                if result and not warnings and not error:
                    self.last_alert = None
                if warnings and not error:
                    self.status("  |  ".join(warnings), True)
                    if self.tray_ready.is_set():
                        self.tray.title = "Dockwatch - check archive warnings"
                        if self.last_alert != warnings[0]:
                            try:
                                self.tray.notify(
                                    warnings[0][:180], "Check backup warnings"
                                )
                            except Exception:
                                pass
                            self.last_alert = warnings[0]
                if auto:
                    self.due = max(self.due, time.monotonic() + INTERVAL)

            self.jobs.put(finish)

        threading.Thread(target=worker, daemon=True).start()

    def backup(self, auto=False, title=""):
        def capture():
            live, rot = self.pair
            try:
                require_idle()
                return capture_idle()
            except GameActive as e:
                # TLC is open, or started partway. Nothing was published.
                live.observed = rot.observed = None
                live.wait_start = rot.wait_start = None
                if auto:
                    return str(e)
                return (
                    "TLC is running. No snapshot was made. Try again after you exit.",
                    None,
                    None,
                )

        def capture_idle():
            live, rot = self.pair
            try:
                data = live.capture(automatic=auto, title=title)
            except (OSError, Problem) as e:
                if isinstance(e, GameActive):
                    raise
                live_error = e
                data = None
            else:
                live_error = None
            rot.warnings = []
            started = False
            if rot.live.exists():
                try:
                    rot.capture(automatic=auto)
                except GameActive:
                    # The live snapshot is already safe. The rest follows after exit.
                    rot.observed = rot.wait_start = None
                    started = True
                except (OSError, Problem) as exc:
                    rot.warnings.append("Rotation backup failed: " + str(exc))
            if live_error:
                raise live_error
            copied = "   •   TLC started. The rest follows after exit." if started else ""
            if live.mirror and data and not started:
                failure = live.mirror.sync(force=not auto)
                if failure:
                    live.warnings.append(failure)
                else:
                    copied = "   •   Second copy checked " + live.mirror.checked
            if live.online and data and not started:
                status = live.online.status  # Before this check starts and hides it.
                live.online.start(data, force=not auto)
                if live.online.failure:
                    live.warnings.append(live.online.failure)
                if status:
                    copied += "   •   " + status
            if auto:
                return (
                    live.state
                    + copied
                    + "   •   "
                    + datetime.now().strftime("%H:%M:%S")
                    + "   •   "
                    + str(live.live)
                )

            return (
                (
                    "Incomplete snapshot"
                    if data.get("skipped")
                    else "Verified selected files"
                    if data.get("slots")
                    else "Verified current save set"
                )
                + " • "
                + data["id"]
                + copied,
                None,
                data["id"],
            )

        self.run(capture, auto)

    def milestone(self):
        if self.busy or not self.pair:
            return
        self.editing = True
        self.status("Automatic checks suspended while this dialog is open.", True)
        try:
            title = simpledialog.askstring(
                TITLE, "Name a new snapshot of the current saves", parent=self.w
            )
        finally:
            self.editing = False
            self.due = 0
        if self.paused:
            self.status("Automatic checks paused", True)
        elif not self.pair:
            self.status("Choose Settings to begin.", True)
        if title and title.strip():
            self.backup(title=title.strip()[:100])

    def verify(self):
        key = self.current
        if key:

            def check():
                data = self.pair[0].verify(key)
                return (
                    ("Incomplete snapshot. " if data.get("skipped") else "")
                    + f"Verified {len(data['files'])} files • {key}",
                    None,
                    None,
                )

            self.run(check)

    def stage(self, single=False):
        key = self.current
        if not key:
            return
        only = ""
        if single:
            selected = self.files.selection()
            if not selected or self.files.item(selected[0], "values")[0] == "Other":
                self.message.set("Choose a world slot in the file list first.")
                return
            only = selected[0]

        def copy():
            data = self.pair[0].read(key)
            dest = self.pair[0].stage(key, only)
            return (
                (
                    "Partial copy. "
                    if single or data.get("skipped") or data.get("slots")
                    else ""
                )
                + "Verified recovery folder opened. Live files unchanged.",
                dest,
                None,
            )

        self.run(copy)

    def online_copy(self):
        if self.busy or not self.pair:
            return
        self.editing = True
        try:
            self.edit_online()
        finally:
            self.editing = False
            self.due = 0

    def edit_online(self):
        archive = self.pair[0]
        saved = self.config.get("online")
        saved = saved if isinstance(saved, dict) else {}
        chosen = saved.get("files")
        chosen = [f for f in chosen if isinstance(f, str)] if isinstance(chosen, list) else []
        t = tk.Toplevel(self.w)
        t.title("Online copy")
        t.transient(self.w)
        t.resizable(False, False)
        t.configure(bg=self.w["bg"])
        appearance.title_bar(t, self.dark)
        t.grab_set()
        width = max(552, int(5.6 * t.winfo_fpixels("1i")))

        def label(text, **grid):
            ttk.Label(t, text=text, justify="left", wraplength=width).grid(
                sticky="w", padx=16, pady=(12, 2), columnspan=2, **grid
            )

        label(
            "Keep up to three saves on a server run by someone you know. Off unless they "
            "gave you a code. Each changed save is sent at most once a day, after TLC closes. "
            "The person running the server can open these saves, and they include your Steam ID."
        )
        label("Paste your code")
        code = tk.StringVar(value=saved.get("code") or "")
        ttk.Entry(t, textvariable=code, width=64, show="•").grid(
            columnspan=2, sticky="ew", padx=16
        )
        label("Saves to keep online")
        NONE = "None"
        current = archive.current()
        worlds = online.suggest(current["files"]) if current else []
        chosen = [p for p in chosen if online.sendable(p)] or worlds[: online.FILES]
        names = {f"{slot(p)}  •  {p}": p for p in dict.fromkeys(chosen + worlds) if slot(p)}
        labels = {p: n for n, p in names.items()}
        picks = []
        for i in range(online.FILES):
            v = tk.StringVar(value=labels.get(chosen[i], NONE) if i < len(chosen) else NONE)
            picks.append(v)
            ttk.Combobox(
                t, textvariable=v, values=[NONE, *names], state="readonly"
            ).grid(columnspan=2, sticky="ew", padx=16, pady=2)
        note = tk.StringVar(value="The server keeps each day's copy for a while. Ask the person running it how long.")
        ttk.Label(t, textvariable=note, wraplength=width, justify="left").grid(
            columnspan=2, sticky="w", padx=16, pady=(12, 4)
        )
        listed = ttk.Treeview(
            t, show="headings", columns=("Day", "Slot", "MiB", "File"), height=5, selectmode="browse"
        )
        for c, size in (("Day", 90), ("Slot", 80), ("MiB", 60), ("File", 300)):
            listed.heading(c, text=c, anchor="w")
            listed.column(c, width=size)
        listed.grid(columnspan=2, sticky="ew", padx=16)
        rows = {}
        asking = []

        def ask(working, fn, done):
            """Work in the background, then report inside this window."""
            if asking:
                note.set("Wait for the current request to finish.")
                return
            asking.append(True)
            note.set(working)

            def report(call):
                asking.clear()
                if t.winfo_exists():
                    call()

            def task():
                try:
                    result = fn()
                except Exception as e:
                    text = str(e) or type(e).__name__
                    self.jobs.put(lambda: report(lambda: note.set(text)))
                else:
                    self.jobs.put(lambda: report(lambda: done(result)))

            threading.Thread(target=task, daemon=True).start()

        def client():
            return online.Online(archive, code.get())

        def show():
            def done(result):
                rows.clear()
                listed.delete(*listed.get_children())
                for n, r in enumerate(result):
                    rows[str(n)] = r
                    size = f"{r['bytes'] / 1048576:.2f}"
                    listed.insert(
                        "", "end", iid=str(n), values=(r["day"], slot(r["path"]), size, r["path"])
                    )
                note.set("Select a copy to download." if result else "No online copies yet.")

            try:
                ask("Connecting...", client().list, done)
            except Problem as e:
                note.set(str(e))

        def fetch():
            picked = listed.selection()
            if not picked:
                note.set("Show online copies, then select one.")
                return
            row = rows[picked[0]]

            def done(path):
                note.set("Downloaded intact into Recovery. Live saves were not changed.")
                self.open_folder(path)

            try:
                c = client()
                ask("Downloading...", lambda: c.download(row), done)
            except Problem as e:
                note.set(str(e))

        def save():
            if self.busy:
                note.set("Wait for the current operation to finish.")
                return
            try:
                cfg = dict(self.config)
                cfg.pop("online", None)
                if code.get().strip():
                    files = [names[v.get()] for v in picks if v.get() != NONE]
                    if not files:
                        raise Problem(
                            "Choose a save, or clear the code to turn this off."
                            if names
                            else "Close this, click Back up now, then come back to choose a save."
                        )
                    cfg["online"] = dict(
                        code=code.get().strip(), files=list(dict.fromkeys(files))
                    )
                    online.Online(archive, **cfg["online"])
                atomic_json(CONFIG, cfg)
                self.activate(cfg, strict=False)
                t.destroy()
            except Exception as e:
                note.set(str(e))

        actions = ttk.Frame(t)
        actions.grid(columnspan=2, pady=(12, 16))
        for name, fn, style in (
            ("Show online copies", show, "TButton"),
            ("Download selected", fetch, "TButton"),
            ("Cancel", t.destroy, "TButton"),
            ("Save", save, "Go.TButton"),
        ):
            ttk.Button(actions, text=name, command=fn, style=style).pack(side="left", padx=4)
        t.bind("<Escape>", lambda _: t.destroy())
        self.w.wait_window(t)

    def open_folder(self, path):
        try:
            os.startfile(str(path))
        except OSError as e:
            self.message.set(str(e))

    def open_archive(self):
        if self.pair:
            self.open_folder(self.pair[0].root)


def fixture(folder):
    src = folder / "Example" / "SaveGames"
    for user in ("11111111111111111", "22222222222222222"):
        f = src / user / (user + "_0.sav")
        f.parent.mkdir(parents=True)
        f.write_bytes(user.encode())
    return dict(source=str(src), archive=str(folder / "Dockwatch Backups"), limit="1")


def smoke_test():
    with tempfile.TemporaryDirectory() as path:
        w = tk.Tk()
        w.withdraw()
        ui = Manager(w, True)
        ui.activate(fixture(Path(path)))
        a = ui.pair[0]
        import safekeep

        # Test only this disposable fixture, including when TLC is running.
        gamecheck_original = safekeep.game_running
        active = safekeep.game_running()
        if active:
            try:
                a.capture()
            except GameActive:
                pass
            else:
                raise AssertionError("Game guard failed")
        safekeep.game_running = lambda: False
        data = a.capture(title="First trip")
        ui.display(ui.catalog())
        w.update()
        assert ui.current == data["id"] and len(ui.files.get_children()) == 2
        a.verify(ui.current)
        for f in data["files"]:
            out = a.stage(ui.current, entry_id(f)) / "SaveGames"
            assert list(out.rglob("*.sav")) == [out / f["path"]]
            assert (out / f["path"]).read_bytes() == (a.live / f["path"]).read_bytes()
        safekeep.game_running = gamecheck_original
        import ssl

        # Online copies need the bundled TLS library and the Windows root store.
        assert ssl.create_default_context().cert_store_stats()["x509_ca"]
        ui.start_tray()
        ui.wait_for_tray()
        ui.quit()


if __name__ == "__main__":
    if sys.argv[1:] == ["--self-test"]:
        smoke_test()
    else:
        hidden = startup.FLAG in sys.argv[1:]
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateMutexW.restype = ctypes.c_void_p
        lock = kernel.CreateMutexW(None, False, "Local\\DockwatchTLCManagerBeta")
        if not lock or ctypes.get_last_error() == 183:
            if not hidden:
                messagebox.showinfo(
                    TITLE,
                    "Dockwatch is already running. Open it from the shield in the "
                    "system tray.\n\nTo switch to a different version, choose Exit in "
                    "the running copy, then open the new one.",
                )
        else:
            startup.refresh()
            ctypes.windll.user32.SetProcessDPIAware()
            root = tk.Tk()
            if hidden:
                root.withdraw()
            from PIL import ImageTk

            icon = ImageTk.PhotoImage(logo())
            root.iconphoto(True, icon)
            app = Manager(root, hidden=hidden)
            root.mainloop()
