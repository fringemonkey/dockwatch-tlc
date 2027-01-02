"""Local TLC snapshots. Live files are opened for reading only. No game format parsing."""

from datetime import datetime, timezone, timedelta
from pathlib import Path, PurePosixPath
from hashlib import sha256, file_digest
import json
import os
import re
import shutil
import tempfile
from contextlib import contextmanager
import threading
import time
import uuid
from gamecheck import game_running

HERE = Path(os.environ["LOCALAPPDATA"]) / "DockwatchTLC"
LIVE = Path.home() / "AppData/Local/Voyage/Saved/SaveGames"
STORE = HERE / "SaveBackups"
RESERVE = 5 * 1024**3
INTERVAL = 20
HEX = re.compile(r"[a-f0-9]{64}")
STAMP = re.compile(r"\d{8}-\d{6}-[a-f0-9]{12}")


class Problem(Exception):
    """Short, safe for display in the manager."""


def now():
    return datetime.now().astimezone().isoformat(timespec="seconds")


class GameActive(Problem):
    pass


def require_idle():
    try:
        active = game_running()
    except OSError as e:
        raise Problem("Unable to check game status. Capture paused.") from e
    if active:
        raise GameActive("Waiting for TLC to close. Backups resume after exit.")


def open_live(path):
    """Read a game file without denying Windows delete/rename or write access."""
    require_idle()
    if os.name != "nt":
        return path.open("rb")
    import ctypes
    from ctypes import wintypes
    import msvcrt

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = (
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    )
    create.restype = wintypes.HANDLE
    share_read_write_delete = 1 | 2 | 4
    # GENERIC_READ, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL. Never retry via open().
    handle = create(str(path), 0x80000000, share_read_write_delete, None, 3, 0x80, None)
    if handle == wintypes.HANDLE(-1).value:
        error = ctypes.get_last_error()
        if error in (32, 33):
            raise Problem("A save is busy. Waiting for the next backup check.")
        raise ctypes.WinError(error)
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        kernel.CloseHandle(wintypes.HANDLE(handle))
        raise
    try:
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


class SkipFile(Problem):
    pass


@contextmanager
def workspace(folder):
    temp = Path(tempfile.mkdtemp(prefix=".partial-", dir=folder))
    try:
        yield temp
    finally:
        if temp.exists():
            shutil.rmtree(temp)


def next_key(keys):
    stamp = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
    for key in keys:
        try:
            previous = datetime.strptime(key[:15], "%Y%m%d-%H%M%S")
            stamp = max(stamp, previous + timedelta(seconds=1))
            break
        except (ValueError, OverflowError):
            continue
    return stamp.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:12]


def digest(path):
    with path.open("rb") as f:
        return file_digest(f, "sha256").hexdigest()


def atomic_json(path, data):
    path.parent.mkdir(exist_ok=True, parents=True)
    tmp = path.with_name("." + uuid.uuid4().hex + ".tmp")
    try:
        with tmp.open("x", encoding="utf-8") as out:
            json.dump(data, out, ensure_ascii=False, indent=2, allow_nan=False)
            out.flush()
            os.fsync(out.fileno())
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def check_child(base, rel):
    if not isinstance(rel, str) or not rel or any(c in rel for c in "\\:\0"):
        raise Problem("Invalid path in archive.")
    path = base
    for part in rel.split("/"):
        if (
            not part
            or part in (".", "..")
            or part.endswith((" ", "."))
            or Path(part).is_reserved()
        ):
            raise Problem("Invalid path in archive.")
        path = path / part
        if path.is_symlink() or path.is_junction():
            raise Problem("Linked paths are excluded from backups.")
    if not path.resolve().is_relative_to(base.resolve()):
        raise Problem("Invalid path in archive.")
    return path


def normalize_slots(value):
    """None means every slot, including numbers introduced by future game builds."""
    if value is None:
        return None
    if not isinstance(value, list) or not value or any(
        type(n) is not int or n not in range(8) for n in value
    ):
        raise Problem("Choose all slots or select at least one file from 0 to 7.")
    return sorted(set(value))


def _slot_match(rel):
    name = PurePosixPath(rel).name
    name = re.sub(
        r"(?:_\d{4}-\d{2}-\d{2}_\d\d_\d\d_\d\d|__\d{8}-\d{4})\.sav$", ".sav", name, flags=re.I
    )
    return re.fullmatch(r"(\d+|VoyageSaveGame)_(AutoSave_)?(\d+)\.sav", name, re.I)


def slot_index(rel):
    match = _slot_match(rel)
    return int(match[3]) if match else None


def slot(rel):
    m = _slot_match(rel)
    if not m:
        return None
    which = "Auto " if m[2] else "Slot "
    return (
        ("Local " if m[1].lower() == "voyagesavegame" else "")
        + which
        + str(int(m[3]) + 1)
    )


def entry_id(item):
    # Multiple Steam profiles can have the same slot number.
    return sha256(item["path"].encode()).hexdigest()[:20]


class Archive:
    def __init__(self, live=LIVE, root=STORE, reserve=RESERVE, history=False):
        self.live, self.root = Path(live).absolute(), Path(root).absolute()
        self.reserve = reserve
        self.objects = self.root / "objects"
        self.snapshots = self.root / "snapshots"
        self.recovery = self.root / "Recovery"
        self.lock = threading.Lock()
        self.observed = self.verified_scan = None
        self.checked = self.error = ""
        self.state = "Waiting for first check"
        self.checked_id = ""
        self.history = history
        self.slots = None
        self.mirror = None
        self.online = None
        self.limit = 0
        self.last_full_check = 0
        self.wait_start = None
        self.skipped = {}
        self.warnings = []
        self.pending = {}
        self._guard()

    def _guard(self):
        a, b = self.live.resolve(), self.root.resolve()
        if a != self.live or b != self.root:
            raise Problem("Choose local folders without junctions or symbolic links.")
        if (
            a.is_relative_to(b)
            or b.is_relative_to(a)
            or a != self.live
            or b != self.root
        ):
            raise Problem("Backup and live folders must be separate local folders.")
        for name in ("snapshots", "objects", "Recovery"):
            check_child(self.root, name)

    def scan(self):
        require_idle()
        self._guard()
        if not self.live.is_dir():
            raise Problem("SaveGames folder unavailable. No backup written.")
        files = {}
        self.skipped = {}

        def descend(folder):
            for p in sorted(folder.iterdir()):
                rel = p.relative_to(self.live).as_posix()
                try:
                    p = check_child(self.live, rel)
                    if p.is_dir():
                        descend(p)
                    elif p.is_file():
                        # Preserve account data and unknown formats. Exclusions are
                        # intentional, so never treat an unchecked slot as damaged.
                        if self.slots is not None:
                            number = slot_index(rel)
                            if number is not None and number not in self.slots:
                                continue
                        st = p.stat()
                        if not st.st_size and p.suffix.lower() == ".sav":
                            self.skipped[rel] = "empty save"
                        else:
                            files[rel] = (st.st_size, st.st_mtime_ns, st.st_ino)
                    else:
                        self.skipped[rel] = "unsupported file"
                except (OSError, Problem) as e:
                    self.skipped[rel] = str(e)

        descend(self.live)
        if not any(slot(k) for k in files) and not (self.history and not self.skipped):
            raise Problem(
                ("No usable selected saves. " if self.slots else "No usable world saves. ")
                + "Existing copies were not changed. "
                + " ".join(self.skipped)
            )
        return files

    def _space(self, needed):
        if shutil.disk_usage(self.root).free - needed < self.reserve:
            raise Problem(
                "Low disk space. Backups paused to keep 5 GiB free. Existing copies were not changed."
            )

    def read(self, key):
        self._guard()
        if not isinstance(key, str) or not STAMP.fullmatch(key):
            raise Problem("Unknown backup.")
        path = check_child(self.snapshots, key + ".json")
        if not path.is_file():
            raise Problem("Backup record unavailable.")
        data = json.loads(path.read_text(encoding="utf8"))
        if (
            not isinstance(data.get("mode"), str)
            or not isinstance(data.get("at"), str)
            or not isinstance(data.get("skipped", {}), dict)
            or not isinstance(data.get("title", ""), str)
        ):
            raise Problem("Invalid backup record.")
        normalize_slots(data.get("slots"))
        files = data["files"]
        if (
            data["id"] != key
            or not files
            or len({f["path"].casefold() for f in files}) != len(files)
        ):
            raise Problem("Invalid backup record.")
        for f in files:
            # Even historical manifests must have safe relative paths. No dependency on the live folder.
            check_child(self.recovery, f["path"])
            if (
                type(f["modified_ns"]) is not int
                or not HEX.fullmatch(f["sha256"])
                or type(f["bytes"]) is not int
                or f["bytes"] < 0
            ):
                raise Problem("Invalid backup record.")
        return data

    def keys(self):
        return sorted(
            (p.stem for p in self.snapshots.glob("*.json") if STAMP.fullmatch(p.stem)),
            reverse=True,
        )

    def current(self):
        for key in self.keys():
            try:
                row = self.read(key)
            except (Problem, OSError, ValueError, KeyError, AttributeError, TypeError):
                self.warnings.append(f"Unreadable record {key}.json")
                continue
            if row["mode"] in (("History",) if self.history else ("Auto", "Manual")):
                return row
        return None

    def _blob(self, f):
        return check_child(self.objects, f["sha256"])

    def _check(self, f):
        obj = self._blob(f)
        if (
            not obj.is_file()
            or obj.stat().st_size != f["bytes"]
            or digest(obj) != f["sha256"]
        ):
            raise Problem(
                "Integrity check failed. Keep the original files and inspect the archive on the PC."
            )

    def _live_chunks(self, src):
        try:
            reader = open_live(src)
        except GameActive:
            raise
        except (OSError, Problem) as e:
            raise SkipFile(str(e)) from e
        with reader as stream:
            while True:
                try:
                    chunk = stream.read(1024 * 1024)
                except OSError as e:
                    raise SkipFile(str(e)) from e
                if not chunk:
                    return
                yield chunk

    def _copy(self, rel, st):
        src = check_child(self.live, rel)
        previous = self.previous.get(rel)
        if previous and self.cached.get(rel) == st:
            try:
                self._check(previous)
                return previous
            except (Problem, OSError):
                pass
        known = self.recorded.get(rel)
        if known and (known["bytes"], known["modified_ns"]) == st[:2]:
            # Probably unchanged since an earlier run. Read the save itself to be
            # sure, and only write a copy if it or the stored copy differs.
            h = sha256()
            for chunk in self._live_chunks(src):
                h.update(chunk)
            if h.hexdigest() == known["sha256"]:
                try:
                    self._check(known)
                    return known
                except (Problem, OSError):
                    pass
        self._space(st[0])
        tmp = self.scratch / uuid.uuid4().hex
        h = sha256()
        with tmp.open("xb") as out:
            for chunk in self._live_chunks(src):
                h.update(chunk)
                out.write(chunk)
            out.flush()
            os.fsync(out.fileno())
        f = dict(path=rel, bytes=st[0], modified_ns=st[1], sha256=h.hexdigest())
        if tmp.stat().st_size != st[0] or digest(tmp) != f["sha256"]:
            raise Problem("Copy verification failed for " + rel)
        obj = self._blob(f)
        if obj in self.pending:
            tmp.unlink()
            return f
        if obj.exists():
            try:
                self._check(f)
            except Problem:
                pass
            else:
                tmp.unlink()
                return f
        if not obj.exists():
            if self.limit and self.used + st[0] > self.limit:
                raise Problem(
                    "Archive limit reached. Raise the limit or choose another folder."
                )
            self.used += st[0]
        self.pending[obj] = tmp
        return f

    def capture(self, automatic=False, title=""):
        with self.lock:
            self.warnings = []
            start = self.scan()
            skipped = self.skipped.copy()
            if self.history and not any(slot(k) for k in start):
                self.state = "No rotations yet"
                return None
            clock = time.time()
            recent = [k for k, v in start.items() if 0 <= clock - v[1] / 1e9 < INTERVAL]
            if automatic and (start != self.observed or recent):
                changed = recent or [
                    k for k in start if start[k] != (self.observed or {}).get(k)
                ]
                self.observed = start
                if self.wait_start is None:
                    self.wait_start = time.monotonic()
                self.state = "Waiting for writes to settle"
                if time.monotonic() - self.wait_start >= 300:
                    raise Problem(
                        "Still changing after five minutes: "
                        + ", ".join(changed or start)
                    )
                return None
            self.wait_start = None
            if not automatic:
                time.sleep(0.6)
                if start != self.scan() or skipped != self.skipped:
                    raise Problem("Save in progress. Try again after writing finishes.")
            last = self.current()
            same = (
                automatic
                and last
                and last.get("slots") == self.slots
                and last["id"] == self.checked_id
                and not last.get("skipped")
                and not skipped
            )
            if (
                same
                and self.verified_scan == start
                and time.monotonic() - self.last_full_check < 1800
            ):
                self.state = "Watching for changes"
                self.checked = now()
                return last
            self.objects.mkdir(parents=True, exist_ok=True)
            self._space(0)
            self.used = (
                sum(
                    x.stat().st_size
                    for x in self.objects.iterdir()
                    if HEX.fullmatch(x.name)
                )
                if self.limit
                else 0
            )
            self.previous = {f["path"]: f for f in last["files"]} if same else {}
            self.cached = self.verified_scan or {}
            self.recorded = {f["path"]: f for f in last["files"]} if last else {}
            self.pending = {}
            with workspace(self.root) as self.scratch:
                files = []
                omitted = skipped.copy()
                for rel, st in start.items():
                    try:
                        files.append(self._copy(rel, st))
                    except SkipFile as e:
                        omitted[rel] = str(e)
                if not any(slot(f["path"]) for f in files):
                    raise Problem("No readable worlds. Skipped " + ", ".join(omitted))
                if start != self.scan() or skipped != self.skipped:
                    raise Problem(
                        "Files changed during capture. No snapshot published."
                    )
                if omitted:
                    self.warnings.append(
                        "Incomplete snapshot. Skipped " + ", ".join(omitted)
                    )
                added = []
                try:
                    for obj, tmp in self.pending.items():
                        if obj.exists():
                            quarantine = check_child(self.root, "Quarantine")
                            quarantine.mkdir(exist_ok=True)
                            obj.rename(quarantine / (obj.name + "-" + uuid.uuid4().hex))
                            self.warnings.append(
                                "Replaced damaged stored copy "
                                + obj.name[:12]
                                + " from live data."
                            )
                        else:
                            tmp.rename(obj)
                            added.append(obj)
                            continue
                        tmp.rename(obj)
                    for f in files:
                        if self._blob(f) in self.pending:
                            self._check(f)
                    if (
                        last
                        and last.get("slots") == self.slots
                        and last["files"] == files
                        and last.get("skipped", {}) == omitted
                        and not title
                    ):
                        data = last
                    else:
                        key = next_key(self.keys())
                        data = dict(
                            id=key,
                            at=now(),
                            mode=(
                                "History"
                                if self.history
                                else "Auto" if automatic else "Manual"
                            ),
                            files=files,
                        )
                        if self.slots is not None:
                            data["slots"] = self.slots.copy()
                        if omitted:
                            data["skipped"] = omitted
                        if title:
                            data["title"] = title
                        atomic_json(self.snapshots / (key + ".json"), data)
                except Exception:
                    # Never remove a repair used by an older manifest.
                    refs = set()
                    for existing in self.keys():
                        try:
                            refs.update(
                                f["sha256"] for f in self.read(existing)["files"]
                            )
                        except Exception:
                            break
                    else:
                        for obj in added:
                            if obj.name not in refs:
                                obj.unlink(missing_ok=True)
                    raise
            self.checked_id = data["id"]
            self.verified_scan = self.observed = start
            self.last_full_check = time.monotonic()
            self.checked, self.state = now(), "Watching for changes"
            return data

    def verify(self, key):
        with self.lock:
            data = self.read(key)
            for f in data["files"]:
                self._check(f)
            return data

    def stage(self, key, only=""):
        """Materialize verified, independent copies. Select by file ID."""
        with self.lock:
            data = self.read(key)
            files = [
                f
                for f in data["files"]
                if not only or (slot(f["path"]) and entry_id(f) == only)
            ]
            if not files:
                raise Problem("Choose a world in this backup.")
            for f in files:
                self._check(f)
            self._space(sum(f["bytes"] for f in files))
            self.recovery.mkdir(parents=True, exist_ok=True)
            label = key + "-" + uuid.uuid4().hex[:8]
            dest = self.recovery / label
            with workspace(self.recovery) as tmp:
                folder = (
                    "SaveGames"
                    if data["mode"] in ("Auto", "Manual", "Archive", "Partial")
                    else "Archived files"
                )
                for f in files:
                    target = check_child(tmp, folder + "/" + f["path"])
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with self._blob(f).open("rb") as source, target.open("xb") as out:
                        shutil.copyfileobj(source, out)
                        out.flush()
                        os.fsync(out.fileno())
                    if digest(target) != f["sha256"]:
                        raise Problem("Recovery copy failed verification.")
                    os.utime(target, ns=(f["modified_ns"], f["modified_ns"]))
                atomic_json(
                    tmp / "manifest.json", {**data, "files": files, "staged": now()}
                )
                tmp.rename(dest)
                return dest
