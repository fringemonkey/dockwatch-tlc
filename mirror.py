"""Second copy for a folder another program syncs. No cloud APIs, accounts or uploads here."""

from hashlib import sha256
from pathlib import Path
import ctypes
import json
import os
import re
import shutil
import time
import uuid
import winreg

from safekeep import HEX, STAMP, Problem, atomic_json, check_child, digest

KEEP = 10
OTHER_DRIVE_RESERVE = 1024**3
# On the archive's own drive, stop early so local backups keep room to work.
SAME_DRIVE_EXTRA = 2 * 1024**3
LEFTOVER = re.compile(r"\.[a-f0-9]{32}\.tmp")
RECHECK, RETRY = 1800, 300


class Full(Problem):
    pass


def candidates():
    """Existing sync folders in their usual places. The user picks. Never automatic."""
    found = []
    try:
        accounts = r"Software\Microsoft\OneDrive\Accounts"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, accounts) as top:
            for i in range(winreg.QueryInfoKey(top)[0]):
                try:
                    with winreg.OpenKey(top, winreg.EnumKey(top, i)) as account:
                        found.append(Path(winreg.QueryValueEx(account, "UserFolder")[0]))
                except OSError:
                    continue
    except OSError:
        pass
    for letter in "DEFGHIJKLMNOPQRSTUVWXYZ":
        # Fixed drives only. Probing a disconnected network drive can hang the window.
        if ctypes.windll.kernel32.GetDriveTypeW(letter + ":\\") == 3:
            found.append(Path(letter + ":\\My Drive"))
    found += [Path.home() / "My Drive", Path.home() / "Box"]
    return [p for p in dict.fromkeys(found) if os.path.isdir(p)]


def parse_keep(value):
    if not str(value).isascii() or not str(value).isdigit():
        raise Problem("Enter how many snapshots to copy, or 0 for all.")
    return int(value)


class Broken:
    """Unusable saved settings. Warn, and let local backups carry on."""

    def __init__(self, error):
        self.failure = f"Second copy is not running. Check Settings. {error}"

    def sync(self, force=False):
        return self.failure


class Mirror:
    def __init__(self, archive, base, keep=KEEP, avoid=()):
        self.archive, self.base = archive, Path(base)
        self.keep = parse_keep(keep)
        if not self.base.is_absolute():
            raise Problem("Choose a full path for the second copy.")
        # One folder per PC. The last part lets Settings open it as an archive.
        pc = os.environ.get("COMPUTERNAME") or "PC"
        self.parts = f"Dockwatch/{pc}/{archive.root.name}"
        self.root = self.base / self.parts
        self.avoid = [archive.root, *map(Path, avoid)]
        # No disk access here. An offline network path would freeze the window.
        self._separate(lambda p: Path(os.path.abspath(p)))
        self.done = None
        self.next_check = 0
        self.failure = self.checked = ""

    def _separate(self, real):
        y = real(self.root)
        for folder in self.avoid:
            x = real(folder)
            if x.is_relative_to(y) or y.is_relative_to(x):
                raise Problem("Use a separate folder for the second copy.")

    def guard(self):
        if not os.path.isdir(self.base):
            raise Problem(f"{self.base} is unavailable. Is the sync app running?")
        check_child(self.base, self.parts)
        self._separate(Path.resolve)

    def wanted(self, rows):
        """Newest snapshots, every milestone and always one of the current saves."""
        if not self.keep:
            return list(rows)
        live = next((k for k, r in rows.items() if r["mode"] != "History"), None)
        return [
            k
            for i, (k, r) in enumerate(rows.items())
            if i < self.keep or r.get("title") or k == live
        ]

    def sync(self, force=False):
        """Return a warning, or an empty string if the last check found no problem."""
        keys = self.archive.keys()
        if not force and time.monotonic() < self.next_check:
            if self.failure or (self.done == keys and os.path.isdir(self.root)):
                return self.failure
        try:
            self._sync(keys)
            self.done, self.failure = keys, ""
            self.checked = time.strftime("%H:%M")
        except (OSError, Problem) as e:
            # OSError text can hold a random temp name. Keep repeats identical.
            detail = e.strerror if isinstance(e, OSError) and e.strerror else e
            self.failure = (
                f"Second copy incomplete. The local archive was not changed. {detail}"
            )
        self.next_check = time.monotonic() + (RETRY if self.failure else RECHECK)
        return self.failure

    def _sync(self, keys):
        self.guard()
        rows = {}
        for key in keys:
            try:
                rows[key] = self.archive.read(key)
            except (Problem, OSError, ValueError, KeyError, AttributeError, TypeError):
                continue  # The catalog already reports unreadable records.
        for name in ("objects", "snapshots"):
            folder = check_child(self.root, name)
            folder.mkdir(parents=True, exist_ok=True)
            for p in folder.glob(".*.tmp"):
                # Left by a crash or power cut.
                try:
                    age = time.time() - p.stat().st_mtime
                    if LEFTOVER.fullmatch(p.name) and age > 3600:
                        p.unlink()
                except OSError:
                    continue
        wanted = self.wanted(rows)
        try:
            damaged = self._copy_all(rows, wanted)
        except Full:
            # Trimming may make room, such as after choosing a smaller number.
            # Count only what is already there, so a full drive never empties it.
            have = {
                k: r
                for k, r in rows.items()
                if (self.root / "snapshots" / (k + ".json")).is_file()
                and all(map(self._present, r["files"]))
            }
            self._prune(rows, list(dict.fromkeys(wanted + self.wanted(have))))
            damaged = self._copy_all(rows, wanted)
        if not damaged:
            damaged = self._prune(rows, wanted)
        if damaged:
            raise Problem(
                "Could not finish these snapshots. Verify them in the local archive: "
                + "; ".join(damaged)
            )

    def _copy_all(self, rows, wanted):
        damaged = []
        for key in wanted:
            try:
                for f in rows[key]["files"]:
                    self._copy(f)
            except Full:
                raise
            except Problem as e:
                damaged.append(f"{key} {e}")
                continue
            # The record goes last, so an interrupted copy is never listed.
            record = self.root / "snapshots" / (key + ".json")
            try:
                current = json.loads(record.read_text(encoding="utf8")) == rows[key]
            except (FileNotFoundError, ValueError):
                current = False
            except OSError:
                damaged.append(key + " cannot read its second copy")
                continue
            if not current:
                atomic_json(record, rows[key])
        return damaged

    def _present(self, f):
        # Size only. Hashing would download files the sync app keeps online.
        target = self.root / "objects" / f["sha256"]
        return target.is_file() and target.stat().st_size == f["bytes"]

    def _copy(self, f):
        if self._present(f):
            return
        target = self.root / "objects" / f["sha256"]
        same = self.root.drive.casefold() == self.archive.root.drive.casefold()
        reserve = (
            self.archive.reserve + SAME_DRIVE_EXTRA if same else OTHER_DRIVE_RESERVE
        )
        if shutil.disk_usage(self.base).free - f["bytes"] < reserve:
            raise Full(f"Not enough free space in {self.base}.")
        try:
            source = self.archive._blob(f).open("rb")
        except OSError as e:
            raise Problem("cannot read " + f["path"]) from e
        tmp = target.with_name("." + uuid.uuid4().hex + ".tmp")
        h = sha256()
        try:
            with source, tmp.open("xb") as out:
                while chunk := source.read(1024 * 1024):
                    h.update(chunk)
                    out.write(chunk)
                out.flush()
                os.fsync(out.fileno())
            if h.hexdigest() != f["sha256"] or digest(tmp) != f["sha256"]:
                raise Problem("failed verification for " + f["path"])
            tmp.replace(target)
        finally:
            tmp.unlink(missing_ok=True)

    def _prune(self, rows, wanted):
        """Remove a copy only after the local one passes its hash check."""
        records = {
            p.stem: p
            for p in (self.root / "snapshots").glob("*.json")
            if STAMP.fullmatch(p.stem)
        }
        sound, damaged = set(), []
        for key in [k for k in records if k in rows and k not in wanted]:
            try:
                for f in rows[key]["files"]:
                    if f["sha256"] not in sound:
                        self.archive._check(f)
                        sound.add(f["sha256"])
            except (Problem, OSError):
                damaged.append(key + " (its second copy was kept)")
                continue
            records.pop(key).unlink()
        used = {f["sha256"] for key in wanted for f in rows[key]["files"]}
        try:
            for path in records.values():
                data = json.loads(path.read_text(encoding="utf8"))
                used.update(f["sha256"] for f in data["files"])
        except (OSError, ValueError, KeyError, TypeError):
            return damaged  # Unknown references. Keep every object.
        for p in (self.root / "objects").iterdir():
            if not HEX.fullmatch(p.name) or p.name in used:
                continue
            try:
                redundant = (
                    p.name in sound or digest(self.archive.objects / p.name) == p.name
                )
            except OSError:
                redundant = False
            if redundant:
                p.unlink()
        return damaged
