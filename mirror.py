"""Second copy for a folder another program syncs. No cloud APIs, accounts or uploads here."""

from hashlib import sha256
from pathlib import Path
import ctypes
import json
import os
import shutil
import time
import uuid
import winreg

from safekeep import HEX, STAMP, Problem, atomic_json, check_child, digest

KEEP = 10
OTHER_DRIVE_RESERVE = 1024**3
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
    return [p for p in dict.fromkeys(found) if p.is_dir()]


def parse_keep(value):
    if not str(value).isascii() or not str(value).isdigit():
        raise Problem("Enter how many snapshots to copy, or 0 for all.")
    return int(value)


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
        y = self.root.resolve()
        for folder in (archive.root, *avoid):
            x = Path(folder).resolve()
            if x.is_relative_to(y) or y.is_relative_to(x):
                raise Problem("Use a separate folder for the second copy.")
        self.done = None
        self.next_check = 0
        self.failure = ""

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

    def sync(self):
        """Return a warning, or an empty string when the folder is current."""
        keys = self.archive.keys()
        if time.monotonic() < self.next_check and (self.failure or self.done == keys):
            return self.failure
        try:
            self._sync(keys)
            self.done, self.failure = keys, ""
        except (OSError, Problem) as e:
            self.failure = f"Second copy failed. Local backups are unaffected. {e}"
        self.next_check = time.monotonic() + (RETRY if self.failure else RECHECK)
        return self.failure

    def _sync(self, keys):
        if not self.base.is_dir():
            raise Problem(f"{self.base} is unavailable. Is the sync app running?")
        check_child(self.base, self.parts)
        rows = {}
        for key in keys:
            try:
                rows[key] = self.archive.read(key)
            except (Problem, OSError, ValueError, KeyError, AttributeError, TypeError):
                continue  # The catalog already reports unreadable records.
        for name in ("objects", "snapshots"):
            check_child(self.root, name).mkdir(parents=True, exist_ok=True)
        wanted = self.wanted(rows)
        damaged = []
        for key in wanted:
            record = self.root / "snapshots" / (key + ".json")
            try:
                for f in rows[key]["files"]:
                    self._copy(f)
            except Full:
                raise
            except Problem as e:
                damaged.append(f"{key}: {e}")
                continue
            # The record goes last, so an interrupted copy is never listed.
            if not record.is_file():
                atomic_json(record, rows[key])
        if damaged:
            raise Problem("; ".join(damaged))
        self._prune(rows, set(wanted))

    def _copy(self, f):
        target = self.root / "objects" / f["sha256"]
        # Size only. Hashing would download files the sync app keeps online.
        if target.is_file() and target.stat().st_size == f["bytes"]:
            return
        same = self.root.drive.casefold() == self.archive.root.drive.casefold()
        reserve = self.archive.reserve if same else OTHER_DRIVE_RESERVE
        if shutil.disk_usage(self.base).free - f["bytes"] < reserve:
            raise Full(f"Not enough free space in {self.base}.")
        tmp = target.with_name("." + uuid.uuid4().hex + ".tmp")
        h = sha256()
        try:
            with self.archive._blob(f).open("rb") as source, tmp.open("xb") as out:
                while chunk := source.read(1024 * 1024):
                    h.update(chunk)
                    out.write(chunk)
                out.flush()
                os.fsync(out.fileno())
            if h.hexdigest() != f["sha256"] or digest(tmp) != f["sha256"]:
                raise Problem("Copy verification failed for " + f["path"])
            tmp.replace(target)
        finally:
            tmp.unlink(missing_ok=True)

    def _prune(self, rows, wanted):
        """Remove only what the local archive still holds. Anything else stays."""
        records = {
            p.stem: p
            for p in (self.root / "snapshots").glob("*.json")
            if STAMP.fullmatch(p.stem)
        }
        old = [k for k in records if k in rows and k not in wanted]
        if not old:
            return
        for key in old:
            records.pop(key).unlink()
        used = set()
        try:
            for path in records.values():
                data = json.loads(path.read_text(encoding="utf8"))
                used.update(f["sha256"] for f in data["files"])
        except (OSError, ValueError, KeyError, TypeError):
            return  # Unknown references. Keep every object.
        for p in (self.root / "objects").iterdir():
            if (
                HEX.fullmatch(p.name)
                and p.name not in used
                and (self.archive.objects / p.name).is_file()
            ):
                p.unlink()
