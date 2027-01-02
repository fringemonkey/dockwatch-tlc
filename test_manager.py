import tempfile
import unittest
import os
import time
from pathlib import Path
from queue import Queue
from unittest.mock import Mock, patch

import mirror
import online
from app import Manager, archives, fixture
from threading import Event
from safekeep import Archive, Problem, atomic_json, slot, entry_id


class TestAppearance(unittest.TestCase):
    def test_system_and_overrides(self):
        import appearance

        with patch("appearance.winreg.OpenKey"), patch(
            "appearance.winreg.QueryValueEx", return_value=(0, 4)
        ) as read:
            self.assertTrue(appearance.is_dark("System"))
            read.return_value = (1, 4)
            self.assertFalse(appearance.is_dark("System"))
            read.side_effect = OSError()
            self.assertFalse(appearance.is_dark("System"))
            self.assertTrue(appearance.is_dark("Dark"))
            self.assertFalse(appearance.is_dark("Light"))
            self.assertEqual(read.call_count, 3)


class TestTray(unittest.TestCase):
    def keep(self, answers, age=0):
        """Run the icon keeper against scripted Windows answers, then stop it."""
        ui = Manager.__new__(Manager)
        ui.tray_ready = Event()
        ui.tray = Mock()
        ui.tray_warned = False
        ui.tray_missing = time.monotonic() - age
        ui.message = Mock()
        ui.jobs = Queue()
        ready = []
        self.waits = []

        def present():
            answer = answers.pop(0)
            if not answers:
                ui.closing = True
            return answer

        with patch.object(Manager, "tray_present", side_effect=present), patch(
            "app.time.sleep",
            side_effect=lambda s: (
                ready.append(ui.tray_ready.is_set()),
                self.waits.append(s),
            ),
        ):
            ui.keep_tray()
        return ui, ready

    def test_timeout(self):
        ui = Manager.__new__(Manager)
        ui.tray_ready = Event()
        with self.assertRaisesRegex(TimeoutError, "Tray icon"):
            ui.wait_for_tray(0)

    def test_refused_icon_is_retried(self):
        ui, ready = self.keep([False, False, False, True])
        self.assertEqual(ready, [False, True])
        self.assertEqual(self.waits, [2, 30])
        self.assertTrue(ui.jobs.empty())

    def test_long_missing_icon_is_checked_rarely(self):
        self.keep([False] * 4, age=31)
        self.assertEqual(self.waits, [30, 30])

    def test_lost_icon_is_put_back_and_reported(self):
        ui, ready = self.keep([True, False, False, False, True])
        self.assertEqual(ready, [True, False, True])
        self.assertEqual(self.waits, [30, 2, 30])
        ui.jobs.get_nowait()()
        self.assertIn("put it back", ui.message.set.call_args[0][0])

    def test_sign_out_is_allowed(self):
        ui = Manager.__new__(Manager)
        with patch("app.pystray.Icon") as icon:
            icon.return_value._message_handlers = {}
            ui.start_tray()
            self.assertEqual(ui.tray._message_handlers[0x11](0, 0), 1)


class TestStartup(unittest.TestCase):
    def setUp(self):
        import uuid
        import winreg

        base = "Software\\DockwatchTLC-test-" + uuid.uuid4().hex
        self.keys = [base + "\\Run", base + "\\Approved"]
        for key in [base] + self.keys:
            winreg.CreateKey(winreg.HKEY_CURRENT_USER, key).Close()
            self.addCleanup(winreg.DeleteKey, winreg.HKEY_CURRENT_USER, key)
        tmp = tempfile.TemporaryDirectory(prefix="Some Folder ")
        self.addCleanup(tmp.cleanup)
        self.exe = str(Path(tmp.name) / "Dockwatch-TLC.exe")
        Path(self.exe).touch()
        for p in (
            patch("startup.RUN", self.keys[0]),
            patch("startup.APPROVED", self.keys[1]),
            patch("startup.sys.frozen", True, create=True),
            patch("startup.sys.executable", self.exe),
            patch("startup.tempfile.gettempdir", return_value="C:\\Elsewhere\\Temp"),
        ):
            p.start()
            self.addCleanup(p.stop)

    def windows_switch(self, first):
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, self.keys[1], 0, winreg.KEY_SET_VALUE
        ) as k:
            winreg.SetValueEx(
                k, "DockwatchTLC", 0, winreg.REG_BINARY, bytes([first]) + bytes(11)
            )

    def test_on_and_off(self):
        import startup

        self.assertFalse(startup.enabled())
        startup.set_enabled(False)
        startup.set_enabled(True)
        self.assertTrue(startup.enabled())
        self.assertEqual(startup._read(startup.RUN), f'"{self.exe}" --tray')
        startup.set_enabled(False)
        self.assertFalse(startup.enabled())
        self.assertIsNone(startup._read(startup.RUN))

    def test_respects_windows_switch(self):
        import startup

        startup.set_enabled(True)
        self.windows_switch(2)
        self.assertTrue(startup.enabled())
        self.windows_switch(3)
        self.assertFalse(startup.enabled())
        startup.refresh()
        self.assertFalse(startup.enabled())
        startup.set_enabled(True)
        self.assertTrue(startup.enabled())

    def test_refresh_follows_a_new_version_only_when_on(self):
        import startup

        startup.refresh()
        self.assertIsNone(startup._read(startup.RUN))
        startup.set_enabled(True)
        with patch("startup.sys.executable", "D:\\New\\Dockwatch-TLC.exe"):
            startup.refresh()
            self.assertIn("D:\\New", startup._read(startup.RUN))

    def test_refuses_places_windows_cannot_start(self):
        import startup

        startup.set_enabled(True)
        saved = startup._read(startup.RUN)
        inside_zip = "C:\\Elsewhere\\Temp\\Temp1_x.zip\\D.exe"
        for exe in (inside_zip, "C:\\" + "x" * 250 + "\\D.exe"):
            with self.subTest(exe=exe), patch("startup.sys.executable", exe):
                with self.assertRaises(Problem):
                    startup.set_enabled(True)
                startup.refresh()
                self.assertEqual(startup._read(startup.RUN), saved)
        with patch("startup.sys.frozen", False), self.assertRaises(Problem):
            startup.set_enabled(True)

    def test_entry_for_a_deleted_program_is_not_on(self):
        import startup

        startup.set_enabled(True)
        Path(self.exe).unlink()
        self.assertFalse(startup.enabled())

    def save_settings(self, tick):
        """Open the real dialog, set the startup box and choose Save settings."""
        import tkinter as tk

        folder = Path(tempfile.mkdtemp(dir=Path(self.exe).parent))
        w = tk.Tk()
        w.withdraw()
        ui = Manager(w, True)
        ui.config = fixture(folder)

        def find(kind, text, parent):
            for child in parent.winfo_children():
                if child.winfo_class() == kind and text in child["text"]:
                    return child
                if found := find(kind, text, child):
                    return found

        def act(dialog):
            box = find("TCheckbutton", "Start with Windows", dialog)
            if box.instate(["selected"]) != tick:
                box.invoke()
            find("TButton", "Save settings", dialog).invoke()
            self.assertFalse(dialog.winfo_exists())

        with patch("app.CONFIG", folder / "settings.json"), patch.object(
            w, "wait_window", act
        ):
            ui.settings()
        # Tk variables attach to the first open root, so leave none behind.
        w.destroy()

    def test_settings_dialog_turns_it_on_and_off(self):
        import startup

        self.save_settings(True)
        self.assertTrue(startup.enabled())
        self.save_settings(False)
        self.assertIsNone(startup._read(startup.RUN))

    def test_saving_clears_an_entry_windows_switched_off(self):
        import startup

        startup.set_enabled(True)
        self.windows_switch(3)
        self.save_settings(False)
        self.assertIsNone(startup._read(startup.RUN))
        self.assertIsNone(startup._read(startup.APPROVED))

    def test_windows_refusal_is_explained(self):
        import startup

        with patch("startup._write", side_effect=PermissionError("denied")):
            with self.assertRaisesRegex(Problem, "did not allow"):
                startup.set_enabled(True)


class TestHiddenStart(unittest.TestCase):
    def start(self, config=None):
        import json
        import tkinter as tk

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config = Path(tmp.name) / "settings.json"
        if config == "good":
            config = json.dumps(fixture(Path(tmp.name)))
        if config is not None:
            self.config.write_text(config, encoding="utf8")
        for p in (
            patch("app.CONFIG", self.config),
            patch("app.Manager.start_tray"),
            patch("app.Manager.settings"),
            patch("app.Manager.backup"),
        ):
            p.start()
            self.addCleanup(p.stop)
        w = tk.Tk()
        w.withdraw()
        w.attributes("-alpha", 0)
        self.addCleanup(w.destroy)
        return Manager(w, hidden=True)

    def test_hidden_only_when_it_can_back_up(self):
        for config, state in (
            ("good", "withdrawn"),
            (None, "normal"),
            ("{broken", "normal"),
        ):
            with self.subTest(config=config):
                self.assertEqual(self.start(config).w.state(), state)

    def test_missing_tray_never_strands_the_window(self):
        ui = self.start("good")
        ui.tray_ready.set()
        ui.check_tray()
        self.assertEqual(ui.w.state(), "withdrawn")
        ui.tray_ready.clear()
        ui.check_tray()
        self.assertEqual(ui.w.state(), "withdrawn")
        ui.tray_missing -= 31
        ui.tick()
        self.assertEqual(ui.w.state(), "iconic")
        self.assertIn("Backups continue", ui.message.get())
        # The warning clears even if this is the first time the icon appears.
        ui.tray = Mock()

        def appear():
            ui.closing = True
            return True

        with patch.object(Manager, "tray_present", side_effect=appear), patch(
            "app.time.sleep"
        ):
            ui.keep_tray()
        ui.jobs.get_nowait()()
        self.assertIn("put it back", ui.message.get())

    def test_first_check_waits_for_sign_in_to_finish(self):
        ui = self.start("good")
        ui.tick()
        ui.backup.assert_not_called()
        ui.due -= 61
        ui.tick()
        ui.backup.assert_called_once_with(auto=True)

    def test_opening_the_window_lists_snapshots_during_the_wait(self):
        ui = self.start("good")
        with patch("safekeep.game_running", return_value=False), patch(
            "safekeep.time.sleep"
        ):
            made = ui.pair[0].capture()
        due = ui.due
        ui.show()
        ui.jobs.get(timeout=10)()
        self.assertEqual(list(ui.history.get_children()), [made["id"]])
        self.assertEqual(ui.current, made["id"])
        self.assertEqual(ui.due, due)
        self.assertIn("First check", ui.state.get())
        ui.backup.assert_not_called()

    def test_opening_the_window_never_repeats_an_alert(self):
        ui = self.start("good")
        ui.tray = Mock()
        ui.tray_ready.set()

        def full():
            raise Problem("Low disk space.")

        for _ in range(3):
            ui.run(full, auto=True)
            ui.jobs.get(timeout=10)()
            ui.show()
            ui.jobs.get(timeout=10)()
        ui.tray.notify.assert_called_once()
        ui.run(lambda: "Watching for changes", auto=True)
        ui.jobs.get(timeout=10)()
        ui.run(full, auto=True)
        ui.jobs.get(timeout=10)()
        self.assertEqual(ui.tray.notify.call_count, 2)

    def test_failed_milestone_dialog_resumes_checks(self):
        ui = self.start("good")
        with patch("app.simpledialog.askstring", side_effect=OSError("x")):
            with self.assertRaises(OSError):
                ui.milestone()
        self.assertFalse(ui.editing)
        self.assertEqual(ui.due, 0)

    def test_drive_that_appears_late_is_picked_up(self):
        with patch("app.archives", side_effect=OSError("not ready")):
            ui = self.start("good")
            self.assertIsNone(ui.pair)
        ui.tick()
        self.assertIsNone(ui.pair)
        ui.due = 0
        ui.tick()
        self.assertTrue(ui.pair)


class TestBackups(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.settings = fixture(Path(tmp.name))
        self.a, self.rot = archives(self.settings)
        self.f = sorted(self.a.live.rglob("*.sav"))[0]
        self.patch = patch("safekeep.INTERVAL", 0)
        game = patch("safekeep.game_running", return_value=False)
        self.active = game.start()
        self.addCleanup(game.stop)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def stable(self, a):
        self.assertIsNone(a.capture(True))
        return a.capture(True)

    def test_history(self):
        x = self.stable(self.a)
        self.assertEqual(x, self.a.capture(True))
        self.f.write_bytes(b"next")
        y = self.stable(self.a)
        self.assertNotEqual(x["id"], y["id"])
        self.assertEqual(len(list(self.a.objects.iterdir())), 3)
        d = self.a.stage(x["id"]) / "SaveGames"
        self.assertEqual(len(list(d.rglob("*.sav"))), 2)
        out = d / self.f.relative_to(self.a.live)
        self.assertEqual(out.read_bytes(), self.f.stem.split("_")[0].encode())
        out.write_bytes(b"independent")
        self.a.verify(x["id"])
        self.assertEqual(self.f.read_bytes(), b"next")
        self.assertEqual(self.a.capture(title="Crossing")["title"], "Crossing")
        self.assertEqual(len(self.a.keys()), 3)

    def test_integrity(self):
        x = self.stable(self.a)
        self.a._blob(x["files"][0]).write_bytes(b"broken")
        for method in (self.a.verify, self.a.stage):
            with self.assertRaises(Problem):
                method(x["id"])
        with self.assertRaises(Problem):
            self.a.stage(x["id"], "invalid")
        self.assertFalse(self.a.recovery.exists())

    def test_rotation(self):
        self.rot.live.mkdir()
        f = self.rot.live / "123_2_2026-01-02_03_04_05.sav"
        f.write_bytes(b"prior")
        x = self.stable(self.rot)
        self.assertEqual(slot(f.name), "Slot 3")
        d = self.a.stage(x["id"])
        self.assertEqual((d / "Archived files" / f.name).read_bytes(), b"prior")
        self.assertIsNone(self.a.current())

    def test_paths(self):
        with self.assertRaises(Problem):
            Archive(self.a.live, self.a.live / "nested")
        with self.assertRaises(Problem):
            archives(
                dict(self.settings, archive=str(self.rot.live / "Dockwatch Backups"))
            )
        x = self.stable(self.a)
        x["files"][0]["path"] = "../escape.sav"
        atomic_json(self.a.snapshots / (x["id"] + ".json"), x)
        with self.assertRaises(Problem):
            self.a.stage(x["id"])

    def test_limit_and_empty(self):
        self.a.limit = 1
        self.a.capture(True)
        with self.assertRaises(Problem):
            self.a.capture(True)
        self.assertFalse(self.a.keys())
        self.a.limit = 0
        self.f.write_bytes(b"")
        x = self.stable(self.a)
        self.assertEqual(len(x["files"]), 1)
        self.assertIn(self.f.relative_to(self.a.live).as_posix(), x["skipped"])

    def test_changes_mid_copy(self):
        self.a.capture(True)
        original = self.a._copy

        def change(rel, st):
            result = original(rel, st)
            self.f.write_bytes(b"newer")
            return result

        with patch.object(self.a, "_copy", change), self.assertRaises(Problem):
            self.a.capture(True)
        self.assertFalse(self.a.keys())

    def test_windows_sharing(self):
        from safekeep import open_live

        for op in ("rename", "unlink", "write"):
            with self.subTest(op=op):
                path = self.f
                path.write_bytes(b"original")
                other = path.with_suffix(".tmp")
                other.write_bytes(b"next")
                with open_live(path) as reader:
                    self.assertFalse(reader.writable())
                    if op == "rename":
                        path.rename(path.with_suffix(".old"))
                    elif op == "unlink":
                        path.unlink()
                    else:
                        path.write_bytes(b"next")
                        self.assertEqual(path.read_bytes(), b"next")

    def test_swap_during_each_live_read(self):
        from contextlib import contextmanager
        from safekeep import open_live

        self.f.write_bytes(b"prior")
        replacement = self.f.parent.parent.parent / "incoming.tmp"
        replacement.write_bytes(b"later")

        @contextmanager
        def swap(path):
            with open_live(path) as reader:
                if path == self.f:
                    path.rename(path.with_suffix(".old"))
                    replacement.rename(path)
                yield reader

        self.assertIsNone(self.a.capture(True))
        with patch("safekeep.open_live", swap), self.assertRaises(Problem):
            self.a.capture(True)
        self.assertEqual(self.f.read_bytes(), b"later")
        self.assertFalse(self.a.keys())
        self.a.observed = None
        self.assertTrue(self.stable(self.a))

    def test_busy_writer(self):
        import ctypes
        from ctypes import wintypes
        from safekeep import open_live

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateFileW.restype = wintypes.HANDLE
        handle = kernel.CreateFileW(str(self.f), 0x40000000, 0, None, 3, 128, None)
        self.assertNotEqual(handle, wintypes.HANDLE(-1).value)
        try:
            with self.assertRaises(Problem):
                open_live(self.f)
        finally:
            kernel.CloseHandle(wintypes.HANDLE(handle))
        self.assertTrue(self.stable(self.a))

    def test_wait_for_exit(self):
        from safekeep import GameActive

        self.active.return_value = True
        for a in (self.a, self.rot):
            with patch("safekeep.open_live") as reader:
                for auto in (True, False):
                    with self.assertRaises(GameActive):
                        a.capture(auto)
                    # Windows must allow the actual replace operation.
                    new = self.f.with_suffix(".tmp")
                    new.write_bytes(b"next")
                    new.replace(self.f)
                reader.assert_not_called()
            self.assertFalse(a.keys())
        self.active.return_value = False
        self.assertTrue(self.stable(self.a))

    def test_game_launch_and_detection_error(self):
        from safekeep import GameActive

        self.a.capture(True)
        self.active.side_effect = [False, True]
        with self.assertRaises(GameActive):
            self.a.capture(True)
        self.active.side_effect = OSError()
        with self.assertRaises(Problem):
            self.a.capture(True)
        self.assertFalse(self.a.keys())

    def test_future_and_settle(self):
        import time

        future = time.time() + 86400
        os.utime(self.f, (future, future))
        with patch("safekeep.INTERVAL", 20):
            for f in self.a.live.rglob("*.sav"):
                if f != self.f:
                    os.utime(f, (future, future))
            x = self.stable(self.a)
            self.assertEqual(len(x["files"]), 2)
            os.utime(self.f, None)
            self.assertIsNone(self.a.capture(True))
            self.assertIsNone(self.a.capture(True))
            self.a.wait_start -= 301
            with self.assertRaisesRegex(Problem, self.f.name):
                self.a.capture(True)

    def test_blank_record(self):
        from app import Manager
        from types import SimpleNamespace

        x = self.stable(self.a)
        blank = self.a.snapshots / "20400101-000000-111111111111.json"
        blank.write_bytes(b"")
        self.f.write_bytes(b"newer")
        y = self.stable(self.a)
        mock = SimpleNamespace(pair=(self.a, self.rot), listed={})
        rows, _ = Manager.catalog(mock)
        self.assertEqual(set(rows), {x["id"], y["id"]})
        self.assertIn(blank.name, mock.bad_records[0])
        self.assertGreater(y["id"], blank.stem)
        self.assertEqual(self.a.capture(True)["id"], y["id"])

    def test_repair_last_blob(self):
        x = self.stable(self.a)
        obj = self.a._blob(x["files"][-1])
        obj.write_bytes(b"X" * obj.stat().st_size)
        with self.assertRaises(Problem):
            self.a.verify(x["id"])
        self.a.last_full_check -= 2000
        self.a.capture(True)
        self.a.verify(x["id"])
        self.assertEqual(len(list((self.a.root / "Quarantine").iterdir())), 1)

    def test_corrupt_stream(self):
        from safekeep import digest

        self.a.capture(True)
        with patch(
            "safekeep.digest",
            side_effect=lambda p: (
                "0" * 64 if p.parent.name.startswith(".partial-") else digest(p)
            ),
        ):
            with self.assertRaises(Problem):
                self.a.capture(True)
        self.assertFalse(self.a.keys())
        self.assertFalse(list(self.a.root.glob(".partial-*")))

    def test_verify_staged_bytes(self):
        import shutil

        x = self.stable(self.a)
        with patch(
            "safekeep.shutil.copyfileobj",
            side_effect=lambda src, out: out.write(b"bad"),
        ):
            with self.assertRaises(Problem):
                self.a.stage(x["id"])
        self.assertFalse(list(self.a.recovery.iterdir()))

    def test_free_space(self):
        from types import SimpleNamespace

        self.a.capture(True)
        with patch(
            "safekeep.shutil.disk_usage",
            return_value=SimpleNamespace(free=5 * 1024**3 + 1),
        ):
            with self.assertRaisesRegex(Problem, "disk space"):
                self.a.capture(True)
        self.assertFalse(self.a.keys())

    def test_rotation_empty(self):
        self.rot.live.mkdir()
        self.assertIsNone(self.rot.capture())
        self.assertFalse(self.rot.keys())

    def test_one_read_per_changed_file(self):
        from safekeep import open_live

        with patch("safekeep.open_live", wraps=open_live) as read:
            self.stable(self.a)
            self.assertEqual(read.call_count, 2)
            read.reset_mock()
            self.f.write_bytes(b"updated")
            self.stable(self.a)
            read.assert_called_once_with(self.f)

    def test_restart_with_unchanged_saves_writes_nothing(self):
        from safekeep import open_live

        x = self.stable(self.a)
        for automatic in (True, False):
            with self.subTest(automatic=automatic):
                again = Archive(self.a.live, self.a.root)
                with patch("safekeep.open_live", wraps=open_live) as read, patch.object(
                    again, "_space", wraps=again._space
                ) as space:
                    if automatic:
                        self.assertIsNone(again.capture(True))
                    self.assertEqual(again.capture(automatic)["files"], x["files"])
                # Every save was really read, and no room was asked for a copy.
                self.assertEqual(read.call_count, 2)
                space.assert_called_once_with(0)

    def test_restart_never_trusts_size_and_date_alone(self):
        x = self.stable(self.a)
        st = self.f.stat()
        self.f.write_bytes(b"Z" * st.st_size)
        os.utime(self.f, ns=(st.st_atime_ns, st.st_mtime_ns))
        y = self.stable(Archive(self.a.live, self.a.root))
        self.assertNotEqual(x["id"], y["id"])
        out = self.a.stage(y["id"]) / "SaveGames" / self.f.relative_to(self.a.live)
        self.assertEqual(out.read_bytes(), b"Z" * st.st_size)

    def test_restart_repairs_a_damaged_stored_copy(self):
        x = self.stable(self.a)
        obj = self.a._blob(x["files"][0])
        for damage in (lambda: obj.write_bytes(b"X" * obj.stat().st_size), obj.unlink):
            damage()
            with self.assertRaises(Problem):
                self.a.verify(x["id"])
            self.stable(Archive(self.a.live, self.a.root))
            self.a.verify(x["id"])

    def test_list_reads_each_record_once_and_notices_changes(self):
        self.stable(self.a)
        ui = Manager.__new__(Manager)
        ui.pair = (self.a, self.rot)
        ui.listed = {}
        first = ui.catalog()
        with patch.object(self.a, "read", wraps=self.a.read) as read:
            self.assertEqual(ui.catalog(), first)
            read.assert_not_called()
            self.a.capture(title="Crossing")
            read.reset_mock()
            self.assertEqual(len(ui.catalog()[0]), 2)
            read.assert_called_once()
            (self.a.snapshots / (self.a.keys()[0] + ".json")).write_text("")
            self.assertEqual(len(ui.catalog()[0]), 1)
            self.assertEqual(len(ui.bad_records), 1)

    def test_junction_skipped(self):
        import subprocess

        link = self.a.live / "link"
        outside = self.a.live.parent / "outside"
        outside.mkdir()
        (outside / "999_0.sav").write_bytes(b"secret")
        subprocess.run(
            ["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(outside)],
            check=True,
            capture_output=True,
        )
        try:
            x = self.stable(self.a)
            self.assertIn("link", x["skipped"])
            self.assertEqual(len(x["files"]), 2)
        finally:
            link.rmdir()

    def test_publish_failure_leaves_no_unused_data(self):
        self.a.capture(True)
        with patch(
            "safekeep.atomic_json", side_effect=OSError("disk unavailable")
        ), self.assertRaises(OSError):
            self.a.capture(True)
        self.assertFalse(list(self.a.objects.iterdir()))
        self.assertFalse(list(self.a.root.glob(".partial-*")))

    def test_manual_includes_rotations(self):
        from app import Manager
        from types import SimpleNamespace

        self.rot.live.mkdir()
        (self.rot.live / "123_2_2026-01-02_03_04_05.sav").write_bytes(b"history")
        ui = SimpleNamespace(pair=(self.a, self.rot), run=lambda task, auto: task())
        with patch("safekeep.time.sleep"):
            Manager.backup(ui, title="trip")
        self.assertEqual(self.rot.current()["mode"], "History")
        self.assertEqual(self.a.current()["title"], "trip")

    def test_game_start_at_any_point_is_not_an_error(self):
        from types import SimpleNamespace

        self.rot.live.mkdir()
        (self.rot.live / "123_2_2026-01-02_03_04_05.sav").write_bytes(b"history")
        ui = SimpleNamespace(pair=(self.a, self.rot), run=None)
        outcomes = set()
        for auto in (False, True):
            for checks in range(1, 40):
                before = self.a.keys()
                self.f.write_bytes(f"{auto}{checks}".encode())
                seen = []

                def active():
                    seen.append(1)
                    return len(seen) > checks

                results = []
                ui.run = lambda task, auto: results.append(task())
                with patch("safekeep.time.sleep"):
                    if auto:  # The first check only records what is there.
                        Manager.backup(ui, auto=True)
                    self.active.side_effect = active
                    Manager.backup(ui, auto=auto)
                self.active.side_effect = None
                self.assertEqual(self.a.warnings + self.rot.warnings, [])
                self.assertFalse(list(self.a.root.glob(".partial-*")))
                new = [k for k in self.a.keys() if k not in before]
                live = [k for k in new if self.a.read(k)["mode"] != "History"]
                text = results[-1] if auto else results[-1][0]
                if len(seen) <= checks:
                    outcomes.add("finished")
                    self.assertEqual(len(live), 1)
                elif live:
                    outcomes.add("partway")
                    self.assertIn("TLC started", text)
                    self.assertTrue(auto or results[-1][2] == live[0])
                else:
                    outcomes.add("stopped")
                    self.assertRegex(text, "No snapshot was made|Waiting for TLC")
                for k in new:
                    self.a.verify(k)
        self.assertEqual(outcomes, {"finished", "partway", "stopped"})

    def test_second_copy_waits_when_game_starts(self):
        from safekeep import GameActive
        from types import SimpleNamespace

        self.rot.live.mkdir()
        self.a.mirror = SimpleNamespace(sync=lambda force: self.fail("copied"))
        ui = SimpleNamespace(pair=(self.a, self.rot), run=lambda task, auto: task())
        with patch("safekeep.time.sleep"), patch.object(
            self.rot, "capture", side_effect=GameActive("busy")
        ):
            Manager.backup(ui)
        self.assertEqual(len(self.a.keys()), 1)
        self.assertEqual(self.rot.warnings, [])

    def test_file_zero_and_shared_data(self):
        for name in ("123_AutoSave_0.sav", "VoyageSaveGame_0.sav", "Account.sav",
                     "SongsMeta.sav", "steam_autocloud.vdf", "123_1.sav",
                     "123_AutoSave_1.sav", "VoyageSaveGame_7.sav"):
            (self.a.live / name).write_bytes(name.encode())
        old = self.stable(self.a)
        self.a.slots = [0]
        excluded = self.a.live / "123_1.sav"
        excluded.write_bytes(b"")
        with patch("safekeep.time.sleep"):
            new = self.a.capture(title="First file")
        self.assertEqual(new["slots"], [0])
        self.assertNotIn("skipped", new)
        self.assertEqual(len(new["files"]), 7)
        paths = {f["path"] for f in new["files"]}
        self.assertTrue({"123_AutoSave_0.sav", "VoyageSaveGame_0.sav", "Account.sav",
                         "SongsMeta.sav", "steam_autocloud.vdf"} <= paths)
        self.assertFalse({"123_1.sav", "123_AutoSave_1.sav", "VoyageSaveGame_7.sav"} & paths)
        excluded.write_bytes(b"changed")
        self.assertEqual(self.a.capture(True)["id"], new["id"])
        self.assertFalse((self.a.stage(new["id"]) / "SaveGames" / excluded.name).exists())
        prior = self.a.stage(old["id"]) / "SaveGames" / excluded.name
        self.assertEqual(prior.read_bytes(), excluded.name.encode())
        self.assertEqual(excluded.read_bytes(), b"changed")

    def test_selection_changes_with_identical_contents(self):
        original = self.stable(self.a)
        self.assertNotIn("slots", original)
        self.a.slots = [0, 7]
        filtered = self.a.capture(True)
        self.assertNotEqual(original["id"], filtered["id"])
        self.assertEqual(filtered["slots"], [0, 7])
        self.a.slots = None
        self.assertNotIn("slots", self.a.capture(True))

    def test_unavailable_selection_never_falls_back_to_all(self):
        self.a.slots = [4]
        (self.a.live / "Account.sav").write_bytes(b"account")
        with self.assertRaisesRegex(Problem, "No usable selected"):
            self.a.capture(True)
        self.assertEqual(self.a.keys(), [])

    def test_selected_rotations(self):
        self.rot.live.mkdir()
        self.rot.slots = [0, 7]
        keep = {"123_7__20260102-0304.sav", "123_AutoSave_0_2026-01-02_03_04_05.SAV",
                "VoyageSaveGame_AutoSave_7.sav", "Account_2026-01-02_03_04_05.sav"}
        for name in keep | {"123_4__20260102-0304.sav", "123_AutoSave_6.sav"}:
            (self.rot.live / name).write_bytes(b"rotation")
        data = self.stable(self.rot)
        self.assertEqual({f["path"] for f in data["files"]}, keep)
        self.rot.slots = [5]
        self.assertIsNone(self.rot.capture(True))
        self.assertEqual(len(self.rot.keys()), 1)

    def test_slot_settings(self):
        self.assertIsNone(self.a.slots)
        for a in archives(dict(self.settings, slots=[7, 0, 7])):
            self.assertEqual(a.slots, [0, 7])
        for invalid in ([], False, 0, [True], [-1], [8], "0", [0.0]):
            with self.subTest(invalid=invalid), self.assertRaises(Problem):
                archives(dict(self.settings, slots=invalid))


class TestSecondCopy(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name) / "OneDrive"
        self.base.mkdir()
        self.settings = dict(
            fixture(Path(tmp.name)), cloud=str(self.base), keep=2
        )
        self.a, self.rot = archives(self.settings)
        self.m = self.a.mirror
        self.f = sorted(self.a.live.rglob("*.sav"))[0]
        for p in (
            patch("safekeep.game_running", return_value=False),
            patch("safekeep.time.sleep"),
        ):
            p.start()
            self.addCleanup(p.stop)

    def snap(self, content, title=""):
        self.f.write_bytes(content)
        return self.a.capture(title=title)["id"]

    def copied(self):
        return sorted(p.stem for p in (self.m.root / "snapshots").glob("*.json"))

    def objects(self):
        return {p.name for p in (self.m.root / "objects").iterdir()}

    def reopened(self):
        return Archive(self.a.live, self.m.root)

    def test_off_by_default_and_old_settings(self):
        old = {k: v for k, v in self.settings.items() if k not in ("cloud", "keep")}
        self.assertIsNone(archives(old)[0].mirror)
        self.assertIsNone(archives(dict(old, cloud=""))[0].mirror)
        self.assertEqual(archives(dict(old, cloud=str(self.base)))[0].mirror.keep, 10)
        self.assertEqual(list(self.base.iterdir()), [])

    def test_newest_plus_milestones_and_recovery(self):
        first = self.snap(b"one", "First trip")
        dropped = self.snap(b"two")
        self.assertEqual(self.m.sync(), "")
        self.assertEqual(self.copied(), [first, dropped])
        gone = {f["sha256"] for f in self.a.read(dropped)["files"]}
        third, fourth = self.snap(b"three"), self.snap(b"four")
        self.assertEqual(self.m.sync(), "")
        self.assertEqual(self.copied(), [first, third, fourth])
        refs = {
            f["sha256"] for k in self.copied() for f in self.a.read(k)["files"]
        }
        self.assertEqual(self.objects(), refs)
        self.assertTrue(gone - refs)
        self.assertEqual(len(self.a.keys()), 4)
        self.a.verify(dropped)
        self.assertFalse(list(self.m.root.rglob("*.tmp")))
        copy = self.reopened()
        for key in self.copied():
            copy.verify(key)
        out = copy.stage(first) / "SaveGames" / self.f.relative_to(self.a.live)
        self.assertEqual(out.read_bytes(), b"one")

    def test_zero_copies_everything(self):
        self.m.keep = 0
        keys = [self.snap(bytes([n])) for n in range(4)]
        self.assertEqual(self.m.sync(), "")
        self.assertEqual(self.copied(), keys)

    def test_rotations_never_crowd_out_current_saves(self):
        live = self.snap(b"live")
        self.rot.live.mkdir()
        f = self.rot.live / "123_2_2026-01-02_03_04_05.sav"
        for n in range(3):
            f.write_bytes(bytes([n]))
            self.rot.capture()
        self.assertEqual(self.m.sync(), "")
        self.assertEqual(len(self.copied()), 3)
        self.assertIn(live, self.copied())

    def test_lost_local_archive_never_empties_the_copy(self):
        import shutil

        old = [self.snap(b"one"), self.snap(b"two")]
        self.assertEqual(self.m.sync(), "")
        shutil.rmtree(self.a.root)
        for n in range(3):
            self.snap(bytes([n]))
        self.assertEqual(self.m.sync(), "")
        self.assertTrue(set(old) <= set(self.copied()))
        for key in self.copied():
            self.reopened().verify(key)

    def test_unavailable_folder_warns_without_creating_it(self):
        self.base.rmdir()
        a = archives(self.settings)[0]
        self.assertTrue(a.capture()["id"])
        self.assertIn("unavailable", a.mirror.sync())
        self.assertFalse(self.base.exists())
        self.base.mkdir()
        self.assertIn("unavailable", a.mirror.sync())  # Waits before retrying.
        a.mirror.next_check = 0
        self.assertEqual(a.mirror.sync(), "")

    def test_damaged_object_not_copied_and_nothing_removed(self):
        first, second = self.snap(b"one"), self.snap(b"two")
        self.assertEqual(self.m.sync(), "")
        bad = self.snap(b"sixth")
        name = next(
            f["sha256"] for f in self.a.read(bad)["files"] if f["bytes"] == 5
        )
        (self.a.objects / name).write_bytes(b"xxxxx")
        self.assertIn("failed verification", self.m.sync())
        self.assertEqual(self.copied(), [first, second])
        self.assertNotIn(name, self.objects())

    def test_full_folder_and_missing_object_repair(self):
        key = self.snap(b"one")
        with patch("mirror.shutil.disk_usage") as usage:
            usage.return_value.free = 0
            self.assertIn("Not enough free space", self.m.sync())
        self.assertEqual(self.copied(), [])
        self.m.next_check = 0
        self.assertEqual(self.m.sync(), "")
        next((self.m.root / "objects").iterdir()).unlink()
        self.m.next_check = 0
        self.assertEqual(self.m.sync(), "")
        self.reopened().verify(key)

    def test_unreadable_cloud_record_keeps_objects(self):
        self.snap(b"one")
        self.assertEqual(self.m.sync(), "")
        before = self.objects()
        (self.m.root / "snapshots" / "20200101-000000-abcdefabcdef.json").write_text("{")
        self.snap(b"two"), self.snap(b"three")
        self.assertEqual(self.m.sync(), "")
        self.assertTrue(before <= self.objects())

    def test_backup_reports_failure_but_keeps_local(self):
        from types import SimpleNamespace

        ui = SimpleNamespace(pair=(self.a, self.rot), run=lambda task, auto: task())
        with patch.object(self.m, "_sync", side_effect=OSError("offline")):
            Manager.backup(ui)
        self.assertIn("Second copy incomplete", self.a.warnings[-1])
        self.assertEqual(len(self.a.keys()), 1)

    def local_object(self, key, size):
        return next(
            self.a.objects / f["sha256"]
            for f in self.a.read(key)["files"]
            if f["bytes"] == size
        )

    def test_trimming_keeps_the_last_good_copy(self):
        for damage in ("rot", "empty", "missing"):
            with self.subTest(damage=damage):
                key = self.snap(("precious " + damage).encode())
                self.m.sync(force=True)  # Still warns about earlier damage.
                self.assertIn(key, self.copied())
                obj = self.local_object(key, len("precious " + damage))
                if damage == "missing":
                    obj.unlink()
                else:
                    obj.write_bytes(b"X" * obj.stat().st_size if damage == "rot" else b"")
                self.snap(b"1" + damage.encode())
                self.snap(b"2" + damage.encode())
                self.assertIn(key, self.m.sync(force=True))
                self.assertIn(key, self.copied())
                self.reopened().verify(key)
                with self.assertRaises(Problem):
                    self.a.verify(key)

    def test_missing_local_object_never_blocks_other_snapshots(self):
        self.m.keep = 0
        first = self.snap(b"first", "Trip")
        bad, last = self.snap(b"broken"), self.snap(b"last")
        self.local_object(bad, 6).unlink()
        self.assertIn(bad, self.m.sync())
        self.assertEqual(self.copied(), [first, last])

    def test_deleted_folder_and_blank_record_are_repaired(self):
        import shutil

        key = self.snap(b"one")
        self.assertEqual(self.m.sync(), "")
        shutil.rmtree(self.base / "Dockwatch")
        self.assertEqual(self.m.sync(), "")
        self.reopened().verify(key)
        (self.m.root / "snapshots" / (key + ".json")).write_bytes(b"")
        self.assertEqual(self.m.sync(force=True), "")
        self.reopened().verify(key)

    def test_smaller_number_frees_a_full_folder(self):
        self.m.keep = 0
        keys = [self.snap(bytes([n]) * 9) for n in range(4)]
        self.assertEqual(self.m.sync(), "")
        self.m.keep = 1
        new = self.snap(b"new")
        real, calls = self.m._copy_all, []

        def full_once(*args):
            calls.append(1)
            if len(calls) == 1:
                raise mirror.Full("full")
            return real(*args)

        with patch.object(self.m, "_copy_all", side_effect=full_once):
            self.assertEqual(self.m.sync(), "")
        self.assertEqual(self.copied(), [new])
        self.assertEqual(len(self.a.keys()), len(keys) + 1)

    def test_full_drive_never_empties_the_copy(self):
        for keep in (1, 2):
            with self.subTest(keep=keep):
                self.m.keep = keep
                for n in range(keep):
                    self.snap(bytes([keep, n]))
                self.assertEqual(self.m.sync(force=True), "")
                before = self.copied()
                self.assertEqual(len(before), keep)
                for n in range(3):
                    self.snap(bytes([keep, n, 9]))
                    with patch("mirror.shutil.disk_usage") as usage:
                        usage.return_value.free = 0
                        self.assertIn("Not enough free", self.m.sync(force=True))
                    self.assertEqual(self.copied(), before)
                for key in before:
                    self.reopened().verify(key)

    def test_full_drive_still_honors_a_smaller_number(self):
        self.m.keep = 0
        keys = [self.snap(bytes([n]) * 9) for n in range(4)]
        self.assertEqual(self.m.sync(), "")
        self.m.keep = 2
        self.snap(b"new")
        with patch("mirror.shutil.disk_usage") as usage:
            usage.return_value.free = 0
            self.assertIn("Not enough free", self.m.sync())
        self.assertEqual(self.copied(), keys[-2:])

    def test_incomplete_copy_never_replaces_a_complete_one(self):
        for damage in ("missing", "short"):
            with self.subTest(damage=damage):
                self.m.keep = 2
                good = self.snap(b"good " + damage.encode())
                broken = self.snap(b"broken " + damage.encode())
                self.assertEqual(self.m.sync(force=True), "")
                name = self.local_object(broken, len("broken " + damage)).name
                target = self.m.root / "objects" / name
                target.unlink() if damage == "missing" else target.write_bytes(b"x")
                self.m.keep = 1
                with patch("mirror.shutil.disk_usage") as usage:
                    usage.return_value.free = 0
                    self.assertIn("Not enough free", self.m.sync(force=True))
                self.assertIn(good, self.copied())
                self.reopened().verify(good)
                self.assertEqual(self.m.sync(force=True), "")
                self.assertEqual(self.copied(), [broken])
                self.reopened().verify(broken)

    def test_unreadable_second_copy_never_blocks_others(self):
        old, locked = self.snap(b"old"), self.snap(b"locked")
        self.m.keep = 1
        self.assertEqual(self.m.sync(), "")
        self.m.keep = 0
        original = Path.read_text

        def read(path, *args, **kw):
            if path == self.m.root / "snapshots" / (locked + ".json"):
                raise PermissionError(13, "denied")
            return original(path, *args, **kw)

        with patch.object(Path, "read_text", read):
            self.assertIn(locked, self.m.sync(force=True))
        self.assertEqual(self.copied(), [old, locked])

    def test_leaves_room_for_local_backups(self):
        self.snap(b"one")
        with patch("mirror.shutil.disk_usage") as usage:
            usage.return_value.free = self.a.reserve + 1024**3
            self.assertIn("Not enough free space", self.m.sync())

    def test_old_temp_files_removed(self):
        self.snap(b"one")
        self.assertEqual(self.m.sync(), "")
        old, fresh = (
            self.m.root / "objects" / f".{c * 32}.tmp" for c in "ab"
        )
        old.write_bytes(b"x"), fresh.write_bytes(b"x")
        os.utime(old, (1, 1))
        self.assertEqual(self.m.sync(force=True), "")
        self.assertFalse(old.exists())
        self.assertTrue(fresh.exists())

    def test_bad_saved_settings_never_stop_local_backups(self):
        for change in (dict(keep=None), dict(cloud="relative"), dict(cloud=5)):
            with self.subTest(change=change):
                a = archives(dict(self.settings, **change), strict=False)[0]
                self.assertTrue(a.capture()["id"])
                self.assertIn("Check Settings", a.mirror.sync())

    def test_locked_drive_never_breaks_folder_detection(self):
        # Path.is_dir raises for a BitLocker-locked drive. Detection must not use it.
        locked = OSError(22, "locked", None, -2144272384)
        with patch("pathlib.Path.is_dir", side_effect=locked), patch(
            "pathlib.Path.stat", side_effect=locked
        ):
            self.assertIsInstance(mirror.candidates(), list)

    def test_failed_settings_dialog_resumes_checks(self):
        ui = Manager.__new__(Manager)
        ui.busy = False
        with patch.object(
            Manager, "edit_settings", side_effect=OSError("x")
        ), self.assertRaises(OSError):
            ui.settings()
        self.assertFalse(ui.editing)

    def test_invalid_settings(self):
        for change in (
            dict(keep="many"),
            dict(keep=-1),
            dict(cloud="relative"),
            dict(cloud=str(self.a.live)),
            dict(cloud=str(self.a.root)),
        ):
            with self.subTest(change=change), self.assertRaises(Problem):
                archives(dict(self.settings, **change))


def online_code(host, client="a" * 32 + ".access", secret="s3cret"):
    import base64
    import hashlib

    text = f"{host} {client} {secret}".encode()
    return base64.b32encode(hashlib.sha256(text).digest()[:4] + text).decode().rstrip("=")


class TestOnlineCopy(unittest.TestCase):

    def setUp(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from threading import Thread
        import hashlib
        import json

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.settings = fixture(Path(tmp.name))
        self.a, _ = archives(self.settings)
        self.saves = [p.relative_to(self.a.live).as_posix() for p in sorted(self.a.live.rglob("*.sav"))]
        self.calls, self.stored, self.reply, self.extra = [], {}, None, {}
        test = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def answer(self, code, body, headers=()):
                self.send_response(code)
                for k, v in headers:
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_PUT(self):
                from urllib.parse import unquote

                body = self.rfile.read(int(self.headers["Content-Length"]))
                path = unquote(self.headers["X-Save-Path"])
                test.calls.append((path, self.headers["CF-Access-Client-Secret"]))
                if test.reply:
                    return self.answer(*test.reply)
                key = hashlib.sha256(path.encode()).hexdigest()[:16]
                test.stored[key] = (body, dict(
                    id=key, day="2026-12-31", path=path, bytes=len(body),
                    sha256=self.headers["X-Save-Sha256"], modified=self.headers["X-Save-Modified"]))
                self.answer(201, json.dumps(dict(id=key, day="2026-12-31")).encode())

            def do_GET(self):
                test.calls.append((self.path, self.headers["CF-Access-Client-Secret"]))
                if test.reply:
                    return self.answer(*test.reply)
                parts = self.path.split("/")
                if len(parts) == 3:
                    rows = [dict(r, **test.extra) for _, r in test.stored.values()]
                    return self.answer(200, json.dumps(dict(saves=rows)).encode())
                self.answer(200, test.stored[parts[3]][0])

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.address = f"127.0.0.1:{server.server_port}"
        self.code = online_code(self.address)
        self.state = Path(tmp.name) / "online.json"
        self.o = online.Online(self.a, self.code, self.saves[:1], self.state)
        for p in (
            patch("safekeep.game_running", return_value=False),
            patch("safekeep.time.sleep"),
        ):
            p.start()
            self.addCleanup(p.stop)

    def snap(self, content):
        (self.a.live / self.saves[0]).write_bytes(content)
        return self.a.capture()

    def test_off_without_code(self):
        self.assertIsNone(self.a.online)
        for bad in ("x", 5, dict(code="ABC", files=[]), dict(code=None, files=None)):
            with self.subTest(bad=bad):
                a = archives(dict(self.settings, online=bad), strict=False)[0]
                self.assertIn("not running", a.online.failure)

    def test_codes_and_choices(self):
        good = online_code("example.com")
        self.assertEqual(online.Online(self.a, good).server, "https://example.com/v1/saves")
        for bad in (
            good[:-3],
            good[3:],
            good[:20] + ("A" if good[20] != "A" else "B") + good[21:],
            online_code("example.com/path"),
            online_code("u@example.com"),
            online_code("example.com:80"),
            online_code("example.com", secret="a\r\nX:y"),
            "hello",
            "",
            None,
        ):
            with self.subTest(bad=bad), self.assertRaises(Problem):
                online.Online(self.a, bad)
        messy = " " + good[:30].lower() + "\n" + good[30:60] + "-" + good[60:] + " "
        self.assertEqual(online.Online(self.a, messy).secret, "s3cret")
        for files in (["Account.sav"], [f"1_{n}.sav" for n in range(4)], "1_0.sav", [5]):
            with self.subTest(files=files), self.assertRaises(Problem):
                online.Online(self.a, good, files)

    def test_sends_only_chosen_changes_once_a_day(self):
        with patch("online.today", return_value="2026-12-30") as day:
            first = self.snap(b"one")
            self.assertEqual(self.o.sync(first), "")
            self.assertEqual(self.o.sync(self.snap(b"two"), force=True), "")
            self.assertEqual(self.calls, [(self.saves[0], "s3cret")])
            day.return_value = "2026-12-31"
            again = online.Online(self.a, self.code, self.saves[:1], self.state)
            two = self.a.current()
            self.assertEqual(again.sync(two), "")
            day.return_value = "2027-01-01"
            self.assertEqual(again.sync(two), "")
        self.assertEqual(len(self.calls), 2)
        self.assertEqual([b for b, _ in self.stored.values()], [b"two"])

    def test_failures_warn_wait_and_keep_local(self):
        data = self.snap(b"one")
        self.reply = (507, b'{"error": "Your online space is full."}')
        self.assertIn("space is full", self.o.sync(data))
        self.reply = None
        self.assertIn("space is full", self.o.sync(data))
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.o.sync(data, force=True), "")
        self.a.verify(data["id"])
        gone = online.Online(self.a, online_code("127.0.0.1:9"), self.saves[:1], self.state)
        with patch("online.TIMEOUT", 3):
            text = gone.sync(data)
        self.assertIn("Cannot reach", text)
        self.assertNotIn("s3cret", text)

    def test_code_never_follows_a_redirect(self):
        self.reply = (302, b"", [("Location", f"http://{self.address}/elsewhere")])
        with self.assertRaises(Problem):
            self.o.list()
        self.assertEqual([p for p, _ in self.calls], ["/v1/saves"])

    def test_access_refusal_is_explained(self):
        data = self.snap(b"one")
        self.reply = (403, b"<html>Forbidden</html>")
        self.assertIn("Ask for a new one", self.o.sync(data))

    def test_game_start_stops_sending_quietly(self):
        from safekeep import GameActive

        data = self.snap(b"one")
        with patch("online.require_idle", side_effect=GameActive("busy")):
            self.assertEqual(self.o.sync(data), "")
        self.assertEqual(self.calls, [])

    def test_damaged_local_save_is_not_sent(self):
        data = self.snap(b"one")
        f = next(f for f in data["files"] if f["path"] == self.saves[0])
        self.a._blob(f).write_bytes(b"two")
        self.assertIn("Integrity", self.o.sync(data))
        self.assertEqual(self.calls, [])

    def test_download_is_verified_and_separate(self):
        self.assertEqual(self.o.sync(self.snap(b"one")), "")
        row = self.o.list()[0]
        out = self.o.download(row) / "SaveGames" / self.saves[0]
        self.assertEqual(out.read_bytes(), b"one")
        before = list(self.a.recovery.iterdir())
        for body in (b"two", b"", b"one and more"):
            self.stored[row["id"]] = (body, row)
            with self.subTest(body=body), self.assertRaises(Problem):
                self.o.download(row)
        self.assertEqual(list(self.a.recovery.iterdir()), before)
        self.assertEqual((self.a.live / self.saves[0]).read_bytes(), b"one")

    def test_hostile_listing(self):
        self.assertEqual(self.o.sync(self.snap(b"one")), "")
        for extra in (
            dict(path="../../1_0.sav"),
            dict(path="C:/1_0.sav"),
            dict(path="Account.sav"),
            dict(path="NUL/1_0.sav"),
            dict(path=5),
            dict(id="../x"),
            dict(id=None),
            dict(bytes=10**12),
            dict(day="x"),
            dict(day="\uff12\uff10\uff12\uff16-12-31"),
        ):
            self.extra = extra
            with self.subTest(extra=extra):
                self.assertEqual(self.o.list(), [])
        for body in (b"[]", b"{", b'{"saves": 5}', b"[" * 100000):
            self.reply = (200, body)
            with self.subTest(body=body[:9]), self.assertRaises(Problem):
                self.o.list()

    def test_only_a_real_receipt_counts_as_sent(self):
        data = self.snap(b"one")
        for reply in ((200, b"<html>login</html>"), (204, b""), (201, b"{}"), (201, b"[]")):
            self.reply = reply
            with self.subTest(reply=reply):
                self.assertTrue(self.o.sync(data, force=True))
                self.assertFalse(self.state.exists())

    def test_one_problem_does_not_hold_back_the_others(self):
        o = online.Online(self.a, self.code, ["gone/1_5.sav", *self.saves], self.state)
        self.assertIn("gone/1_5.sav", o.sync(self.snap(b"one")))
        self.assertEqual(len(self.calls), 2)
        with patch("online.today", return_value="2099-01-01"):
            o.sync(self.snap(b"two"))
        self.assertEqual(len(self.calls), 3)

    def test_choices(self):
        rows = [
            dict(path=p, bytes=b, modified_ns=n)
            for n, (p, b) in enumerate(
                [("1/1_0.sav", 5), ("1/1_AutoSave_0.sav", 5), ("Account.sav", 5),
                 ("1/1_0_2026-12-31_10_00_00.sav", 5), ("1/1_1.sav", 10**9), ("1_100.sav", 5)]
            )
        ]
        self.assertEqual(online.suggest(rows), ["1/1_AutoSave_0.sav", "1/1_0.sav"])
        bad = dict(code=self.code, files=["1_" + "9" * 5000 + ".sav"])
        a = archives(dict(self.settings, online=bad), strict=False)[0]
        self.assertIn("not running", a.online.failure)

    def raw_server(self, talk):
        """A server that misbehaves below HTTP."""
        import socket
        from threading import Thread

        listener = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(listener.close)
        hits = []

        def serve():
            while True:
                try:
                    c, _ = listener.accept()
                except OSError:
                    return
                hits.append(1)
                Thread(target=self.quietly, args=(talk, c), daemon=True).start()

        Thread(target=serve, daemon=True).start()
        code = online_code(f"127.0.0.1:{listener.getsockname()[1]}")
        return online.Online(self.a, code, self.saves[:1], self.state), hits

    @staticmethod
    def quietly(talk, c):
        with c:
            try:
                talk(c)
            except OSError:
                pass

    @staticmethod
    def drip(first, each):
        def talk(c):
            c.sendall(first)
            while True:
                c.sendall(each)
                Event().wait(0.05)  # setUp patches sleep everywhere.

        return talk

    def test_slow_servers_hit_a_hard_limit(self):
        import time

        data = self.snap(b"x" * 20_000_000)
        row = dict(id="a" * 16, day="2026-12-31", path="1/1_0.sav", bytes=10**6,
                   sha256="0" * 64, modified="1")
        cases = {
            "headers": self.drip(b"HTTP/1.1 201 OK\r\nX: ", b"a"),
            "continue": self.drip(b"", b"HTTP/1.1 100 Continue\r\n\r\n"),
            "error body": self.drip(b"HTTP/1.1 500 No\r\nContent-Length: 1999\r\n\r\n", b"a"),
            "silent": lambda c: Event().wait(20),
            "closing": self.drip(
                b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: 1000000\r\n\r\n", b"a"
            ),
            "old http": self.drip(b"HTTP/1.0 200 OK\r\n\r\n", b"a"),
            "body": self.drip(b"HTTP/1.1 200 OK\r\nContent-Length: 1000000\r\n\r\n", b"a"),
        }
        for name, talk in cases.items():
            o, _ = self.raw_server(talk)
            with self.subTest(name=name), patch("online.LONG", 1), patch("online.QUICK", 1):
                start = time.monotonic()
                self.assertTrue(o.sync(data))
                with self.assertRaises(Problem):
                    o.list()
                with self.assertRaises(Problem):
                    o.download(row)
                self.assertLess(time.monotonic() - start, 8)
                self.assertFalse(online.Transfer.active)
        self.assertEqual(list(self.a.recovery.iterdir()), [])

    def test_garbage_replies_warn_once_an_hour(self):
        data = self.snap(b"one")
        for reply in (
            b"garbage\r\n\r\n",
            b"HTTP/1.1 200 OK\r\nX: " + b"a" * 70000 + b"\r\n\r\n",
            b"HTTP/1.1 502 No\r\nTransfer-Encoding: chunked\r\n\r\nff\r\nabc",
        ):
            def talk(c, reply=reply):
                c.recv(65536)
                c.sendall(reply)

            o, hits = self.raw_server(talk)
            with self.subTest(reply=reply[:30]):
                for _ in range(3):
                    self.assertIn("Local backups were not changed", o.sync(data))
                self.assertEqual(len(hits), 1)

    def test_stuck_upload_never_holds_up_backups_or_exit(self):
        import time
        from types import SimpleNamespace

        o, _ = self.raw_server(self.drip(b"HTTP/1.1 201 OK\r\nX: ", b"a"))
        self.a.online = o
        ui = SimpleNamespace(
            pair=(self.a, archives(self.settings)[1]), run=lambda task, auto: task()
        )
        start = time.monotonic()
        for n in range(3):
            (self.a.live / self.saves[0]).write_bytes(b"play %d" % n)
            Manager.backup(ui)
        self.assertEqual(len(self.a.keys()), 3)
        self.assertTrue(o.thread.is_alive())
        online.stop_all()
        self.assertFalse(online.Transfer.active)
        self.assertLess(time.monotonic() - start, 5)

    def test_game_start_cuts_an_upload_short(self):
        import time
        from safekeep import GameActive

        o, _ = self.raw_server(lambda c: Event().wait(20))
        data = self.snap(b"x" * 20_000_000)
        idle = [None, None]

        def check():
            if not idle:
                raise GameActive("open")
            idle.pop()

        start = time.monotonic()
        with patch("online.require_idle", side_effect=check):
            self.assertEqual(o.sync(data), "")
        self.assertLess(time.monotonic() - start, 8)
        self.assertFalse(self.state.exists())

    def test_unwritable_record_never_repeats_an_upload(self):
        data = self.snap(b"one")
        with patch("online.atomic_json", side_effect=OSError(28, "No space left on device")):
            self.assertIn("not recorded. No space left", self.o.sync(data))
            for _ in range(3):
                self.assertEqual(self.o.sync(data, force=True), "")
        self.assertEqual(len(self.calls), 1)

    def test_turning_it_off_stops_an_upload_about_to_start(self):
        data = self.snap(b"one")
        check = self.a._check

        def off(f):
            check(f)
            self.o.stop()

        with patch.object(self.a, "_check", side_effect=off):
            self.assertEqual(self.o.sync(data), "")
        self.assertEqual(self.calls, [])

    def test_trying_again_clears_the_old_error(self):
        from types import SimpleNamespace

        self.a.online = self.o
        results = []
        ui = SimpleNamespace(
            pair=(self.a, archives(self.settings)[1]),
            run=lambda task, auto: results.append(task()),
        )
        self.reply = (507, b'{"error": "full"}')
        Manager.backup(ui)
        self.o.thread.join(10)
        self.assertIn("full", self.o.failure)
        self.reply = None
        Manager.backup(ui)
        self.assertEqual(self.a.warnings, [])
        self.o.thread.join(10)
        Manager.backup(ui)
        self.o.thread.join(10)
        self.assertIn("Last online copy sent", results[-1][0])

    def test_backup_starts_online_copy(self):
        from types import SimpleNamespace

        self.a.online = self.o
        rot = archives(self.settings)[1]
        results = []
        ui = SimpleNamespace(pair=(self.a, rot), run=lambda task, auto: results.append(task()))
        Manager.backup(ui)
        self.o.thread.join(10)
        Manager.backup(ui)
        self.o.thread.join(10)
        self.assertIn("Last online copy sent", self.o.status)
        self.assertEqual(len(self.calls), 1)
