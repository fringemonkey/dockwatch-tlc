import tempfile
import unittest
import os
from pathlib import Path
from unittest.mock import patch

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
    def test_wait_for_delayed_tray_and_timeout(self):
        ui = Manager.__new__(Manager)
        ui.tray_ready = Event()
        with self.assertRaisesRegex(TimeoutError, "Tray icon"):
            ui.wait_for_tray(0)
        with patch("app.pystray.Icon") as icon:
            callbacks = []
            started = Event()

            def run(setup):
                callbacks.append(setup)
                started.set()

            icon.return_value.run.side_effect = run
            ui.start_tray()
            self.assertTrue(started.wait(5))
            self.assertFalse(ui.tray_ready.is_set())
            callbacks[0](icon.return_value)
            self.assertTrue(icon.return_value.visible)
            ui.wait_for_tray(0)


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
        mock = SimpleNamespace(pair=(self.a, self.rot))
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
