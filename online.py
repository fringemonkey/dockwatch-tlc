"""Optional daily copy of a few saves to a private server. Nothing here runs without a code."""

from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from contextlib import contextmanager
from urllib.parse import quote
import base64
import io
import json
import os
import re
import shutil
import socket
import ssl
import threading
import time
import uuid

from safekeep import (
    HERE,
    HEX,
    GameActive,
    Problem,
    atomic_json,
    check_child,
    digest,
    require_idle,
    slot,
    workspace,
)

FILES = 3
MAX_FILE = 48 * 1024**2
RETRY = 3600
TIMEOUT = 20  # One wait on the network. Whole transfers have their own limits.
QUICK, LONG = 60, 900
# What the server accepts. Dated rotations stay local.
SAVE = re.compile(
    r"(?:[^/\\:]{1,64}/){0,4}(?:[0-9]{1,20}|VoyageSaveGame)_(?:AutoSave_)?[0-9]{1,2}\.sav", re.I
)
HOST = re.compile(r"[a-z0-9-]+(\.[a-z0-9-]+)+")
LOCAL = re.compile(r"127\.0\.0\.1:\d+")


class Unreachable(Problem):
    pass


class Stopped(Problem):
    pass


def today():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def sendable(path):
    return isinstance(path, str) and len(path) <= 300 and bool(SAVE.fullmatch(path))


def suggest(files):
    """The most recently changed saves the server would accept."""
    worlds = [f for f in files if sendable(f["path"]) and f["bytes"] <= MAX_FILE]
    worlds.sort(key=lambda f: f["modified_ns"], reverse=True)
    return [f["path"] for f in worlds]


def decode(code):
    """One pasted code holds the server, a Cloudflare Access ID and its secret."""
    try:
        text = re.sub(r"[\s-]", "", code).upper()
        raw = base64.b32decode(text + "=" * (-len(text) % 8))
        if sha256(raw[4:]).digest()[:4] != raw[:4]:
            raise ValueError
        host, client, secret = raw[4:].decode("ascii").split(" ")
    except (AttributeError, TypeError, ValueError):
        raise Problem("This code is incomplete. Copy and paste all of it.") from None
    if not (HOST.fullmatch(host) or LOCAL.fullmatch(host)) or not all(
        re.fullmatch(r"[!-~]+", v) for v in (client, secret)
    ):
        raise Problem("This code is not valid.")
    scheme = "http" if LOCAL.fullmatch(host) else "https"
    return f"{scheme}://{host}/v1/saves", client, secret


class Transfer:
    """One connection with a hard stop. A slow server can hold up only itself."""

    active = set()

    def __init__(self, owner, seconds, uploading):
        self.owner, self.uploading = owner, uploading
        self.end = time.monotonic() + seconds
        self.done, self.cut = threading.Event(), threading.Event()
        self.conn = self.sock = self.why = None

    def __enter__(self):
        Transfer.active.add(self)
        threading.Thread(target=self._watch, daemon=True).start()
        return self

    def __exit__(self, *args):
        self.done.set()
        if self.conn:
            self.conn.close()
        Transfer.active.discard(self)

    def _watch(self):
        ticks = 0
        while not self.done.wait(0.25):
            ticks += 1
            if self.cut.is_set():
                self.why = self.why or Stopped("Stopped.")
            elif time.monotonic() > self.end:
                self.why = self.why or Unreachable("The online server is too slow.")
            elif self.uploading and ticks % 8 == 0:
                try:
                    require_idle()
                except GameActive as e:
                    self.why = self.why or e
                except Problem:
                    pass
            sock = self.sock or (self.conn and self.conn.sock)
            if self.why and sock:
                # Shutdown alone does not wake a wait on Windows. Closing the handle does.
                try:
                    socket.socket.shutdown(sock, socket.SHUT_RDWR)
                except OSError:
                    pass
                try:
                    handle = sock.detach()
                    if handle != -1:
                        socket.close(handle)
                except OSError:
                    pass


def stop_all(wait=3):
    """For exit. Unfinished downloads clean up after themselves."""
    for t in list(Transfer.active):
        t.cut.set()
    end = time.monotonic() + wait
    while Transfer.active and time.monotonic() < end:
        time.sleep(0.05)


class Broken:
    """Unusable saved settings. Warn, and let local backups carry on."""

    status = ""

    def __init__(self, error):
        self.failure = f"Online copy is not running. Check Online copy. {error}"

    def start(self, data, force=False):
        pass

    def stop(self):
        pass


class Online:
    def __init__(self, archive, code, files=(), state=None):
        self.archive = archive
        self.server, self.client, self.secret = decode(code)
        if (
            not isinstance(files, (list, tuple))
            or len(files) > FILES
            or not all(map(sendable, files))
        ):
            raise Problem(f"Choose up to {FILES} saves for the online copy.")
        self.files = list(dict.fromkeys(files))
        self.state = Path(state or HERE / "online.json")
        self.owner = sha256(f"{self.server} {self.client}".encode()).hexdigest()
        self.waiting = {}
        self.recent = {}
        self.stopping = False
        self.thread = None
        self.failure = self.sent_at = ""

    @property
    def status(self):
        if self.thread and self.thread.is_alive():
            return "Online copy checking..."
        return self.sent_at and "Last online copy sent " + self.sent_at

    def start(self, data, force=False):
        """Send in the background. Local backups never wait for the network."""
        if self.stopping or (self.thread and self.thread.is_alive()):
            return
        if force:
            self.failure = ""  # Trying again. An old error would be misleading.
        self.thread = threading.Thread(target=self.sync, args=(data, force), daemon=True)
        self.thread.start()

    def stop(self):
        self.stopping = True
        for t in list(Transfer.active):
            if t.owner is self:
                t.cut.set()

    @contextmanager
    def _call(self, method, suffix="", body=None, headers=(), seconds=None):
        scheme, _, host, root = self.server.split("/", 3)
        with Transfer(self, seconds or QUICK, uploading=body is not None) as t:
            try:
                if self.stopping:
                    raise Stopped("Stopped.")
                if scheme == "https:":
                    t.conn = HTTPSConnection(
                        host, timeout=TIMEOUT, context=ssl.create_default_context()
                    )
                else:
                    t.conn = HTTPConnection(host, timeout=TIMEOUT)
                try:
                    t.conn.request(
                        method,
                        f"/{root}{suffix}",
                        body=body,
                        headers={
                            "CF-Access-Client-Id": self.client,
                            "CF-Access-Client-Secret": self.secret,
                            "User-Agent": "Dockwatch-TLC",
                            **dict(headers),
                        },
                    )
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass  # A refusal can arrive before the whole save is sent.
                # http.client never follows redirects, so the code stays with this host.
                # It also forgets its socket on "Connection: close", so keep our own.
                t.sock = t.conn.sock
                reply = t.conn.getresponse()
                if reply.status not in (200, 201):
                    raise Problem(self._refusal(reply))
                yield reply
                if t.why:
                    raise t.why
            except (OSError, HTTPException, ValueError, AttributeError) as e:
                raise (t.why or Unreachable("Cannot reach the online server.")) from e

    @staticmethod
    def _refusal(reply):
        try:
            return str(json.loads(reply.read(2000))["error"])[:200]
        except (ValueError, KeyError, TypeError, RecursionError):
            # Cloudflare Access turns unknown codes away with its own page.
            if reply.status in (302, 401, 403):
                return "This code is not active. Ask for a new one."
            return f"The online server answered with error {reply.status}."

    def _sent(self):
        try:
            data = json.loads(self.state.read_text(encoding="utf8"))
            if data["owner"] == self.owner and isinstance(data["files"], dict):
                return data["files"]
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            pass
        return {}

    def sync(self, data, force=False):
        """Send chosen saves that changed, each at most once per UTC day."""
        try:
            problems = self._sync(data, force)
        except Exception as e:  # Nothing here may disturb a local backup.
            problems = [str(e) or type(e).__name__]
        self.failure = problems and (
            "Online copy incomplete. Local backups were not changed. " + " ".join(problems)
        )
        return self.failure or ""

    def _sync(self, data, force):
        rows = {f["path"]: f for f in data["files"]}
        sent, day, problems = {**self._sent(), **self.recent}, today(), []
        for path in self.files:
            f = rows.get(path)
            if not f:
                problems.append(f"{path} is not in the latest snapshot.")
                continue
            last = sent.get(path)
            if isinstance(last, dict) and (
                last.get("sha256") == f["sha256"] or last.get("day") == day
            ):
                continue
            until, text = self.waiting.get(path, (0, ""))
            if not force and time.monotonic() < until:
                problems.append(text)
                continue
            try:
                if self.stopping:
                    break
                require_idle()
                self._send(f)
            except (GameActive, Stopped):
                break  # The rest goes after TLC closes.
            except Exception as e:
                text = f"{slot(path)}: {e}"
                problems.append(text)
                later = (time.monotonic() + RETRY, text)
                if isinstance(e, Unreachable):
                    self.waiting.update(dict.fromkeys(self.files, later))
                    break
                self.waiting[path] = later
                continue
            self.waiting.pop(path, None)
            # Remembered here too, so a full disk cannot cause the same upload again.
            sent[path] = self.recent[path] = dict(sha256=f["sha256"], day=day)
            self.sent_at = time.strftime("%b %d %H:%M")
            try:
                atomic_json(self.state, dict(owner=self.owner, files=sent))
            except OSError as e:
                problems.append(f"{slot(path)} was sent but not recorded. {e.strerror}")
        return list(dict.fromkeys(problems))

    def _send(self, f):
        if f["bytes"] > MAX_FILE:
            raise Problem("This save is too large for online copies.")
        with self.archive.lock:  # Short. The slow part works from memory.
            self.archive._check(f)
            body = self.archive._blob(f).read_bytes()
        headers = {
            "Content-Type": "application/octet-stream",
            "X-Save-Path": quote(f["path"]),
            "X-Save-Sha256": f["sha256"],
            "X-Save-Modified": str(f["modified_ns"]),
        }
        # A stream goes out in pieces, so TIMEOUT covers each piece and not the whole save.
        headers["Content-Length"] = str(len(body))
        with self._call("PUT", body=io.BytesIO(body), headers=headers, seconds=LONG) as reply:
            status, text = reply.status, reply.read(2000)
        try:
            receipt = json.loads(text)
            good = status == 201 and receipt["id"] and receipt["day"]
        except (ValueError, KeyError, TypeError, RecursionError):
            good = False
        if not good:
            raise Problem("The online server did not confirm this save.")

    def list(self):
        """Online copies, newest first. Each row is checked before any use."""
        with self._call("GET") as reply:
            text = reply.read(4 * 1024**2)
        try:
            rows = list(json.loads(text)["saves"])
        except (ValueError, KeyError, TypeError, RecursionError) as e:
            raise Problem("The online server sent an unreadable list.") from e
        return sorted(
            filter(self._usable, rows), key=lambda r: (r["day"], r["path"]), reverse=True
        )

    def _usable(self, r):
        try:
            check_child(self.archive.recovery, r["path"])
            return bool(
                sendable(r["path"])
                and re.fullmatch(r"[a-f0-9]{16}", r["id"])
                and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", r["day"])
                and HEX.fullmatch(r["sha256"])
                and re.fullmatch(r"[0-9]{1,19}", r["modified"])
                and type(r["bytes"]) is int
                and 0 < r["bytes"] <= MAX_FILE
            )
        except (Problem, OSError, ValueError, KeyError, TypeError, AttributeError):
            return False

    def download(self, row):
        """Fetch one save into a fresh Recovery folder. Never touches live saves."""
        a = self.archive
        a.recovery.mkdir(parents=True, exist_ok=True)
        for p in a.recovery.glob(".partial-*"):  # Left by a crash or power cut.
            if time.time() - p.stat().st_mtime > 86400:
                shutil.rmtree(p, ignore_errors=True)
        a._space(row["bytes"])
        dest = a.recovery / f"online-{row['day']}-{uuid.uuid4().hex[:8]}"
        with workspace(a.recovery) as tmp:
            target = check_child(tmp, "SaveGames/" + row["path"])
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as out:
                with self._call("GET", f"/{row['id']}/{row['day']}", seconds=LONG) as reply:
                    left = row["bytes"] + 1
                    while left and (chunk := reply.read(min(left, 256 * 1024))):
                        out.write(chunk)
                        left -= len(chunk)
                out.flush()
                os.fsync(out.fileno())
            if target.stat().st_size != row["bytes"] or digest(target) != row["sha256"]:
                raise Problem("The download did not arrive intact. Try again.")
            modified = int(row["modified"])
            try:
                os.utime(target, ns=(modified, modified))
            except (OSError, OverflowError):
                pass
            tmp.rename(dest)
        return dest
