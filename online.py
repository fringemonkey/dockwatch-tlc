"""Optional daily copy of a few saves to a private server. Nothing here runs without a code."""

from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import HTTPRedirectHandler, Request, build_opener
import base64
import json
import os
import re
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
TIMEOUT = 60
HOST = re.compile(r"[a-z0-9-]+(\.[a-z0-9-]+)+")
LOCAL = re.compile(r"127\.0\.0\.1:\d+")


class Unreachable(Problem):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None  # Never carry the code to another address.


def today():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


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


class Broken:
    """Unusable saved settings. Warn, and let local backups carry on."""

    status = ""

    def __init__(self, error):
        self.failure = f"Online copy is not running. Check Online copy. {error}"

    def sync(self, data, force=False):
        return self.failure


class Online:
    def __init__(self, archive, code, files=(), state=None):
        self.archive = archive
        self.server, self.client, self.secret = decode(code)
        if (
            not isinstance(files, (list, tuple))
            or len(files) > FILES
            or not all(isinstance(f, str) and slot(f) for f in files)
        ):
            raise Problem(f"Choose up to {FILES} saves for the online copy.")
        self.files = list(dict.fromkeys(files))
        self.state = Path(state or HERE / "online.json")
        self.owner = sha256(f"{self.server} {self.client}".encode()).hexdigest()
        self.next_check = 0
        self.failure = self.status = ""

    def _open(self, request):
        request.add_header("CF-Access-Client-Id", self.client)
        request.add_header("CF-Access-Client-Secret", self.secret)
        request.add_header("User-Agent", "Dockwatch-TLC")
        try:
            return build_opener(NoRedirect).open(request, timeout=TIMEOUT)
        except HTTPError as e:
            with e:
                try:
                    text = json.loads(e.read(2000))["error"]
                except (OSError, ValueError, KeyError, TypeError):
                    # Cloudflare Access turns unknown codes away with its own page.
                    text = (
                        "This code is not active. Ask for a new one."
                        if e.code in (302, 401, 403)
                        else f"The online server answered with error {e.code}."
                    )
            raise Problem(str(text)[:200]) from None
        except (URLError, OSError) as e:
            raise Unreachable("Cannot reach the online server.") from e

    def _sent(self):
        try:
            data = json.loads(self.state.read_text(encoding="utf8"))
            if data["owner"] == self.owner and isinstance(data["files"], dict):
                return data["files"]
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return {}

    def sync(self, data, force=False):
        """Send chosen saves that changed, each at most once per UTC day."""
        if not force and self.failure and time.monotonic() < self.next_check:
            return self.failure
        try:
            self._sync(data)
            self.failure = ""
        except GameActive:
            return self.failure  # The rest goes after TLC closes.
        except (OSError, Problem) as e:
            detail = e.strerror if isinstance(e, OSError) and e.strerror else e
            self.failure = f"Online copy failed. Local backups were not changed. {detail}"
            self.next_check = time.monotonic() + RETRY
        return self.failure

    def _sync(self, data):
        rows = {f["path"]: f for f in data["files"]}
        sent, day, problems = self._sent(), today(), []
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
            require_idle()
            try:
                self._send(f)
            except Unreachable:
                raise
            except Problem as e:
                problems.append(f"{slot(path)}: {e}")
                continue
            sent[path] = dict(sha256=f["sha256"], day=day)
            atomic_json(self.state, dict(owner=self.owner, files=sent))
            self.status = "Online copy sent " + time.strftime("%H:%M")
        if problems:
            raise Problem(" ".join(problems))

    def _send(self, f):
        if f["bytes"] > MAX_FILE:
            raise Problem("This save is too large for online copies.")
        self.archive._check(f)
        with self.archive._blob(f).open("rb") as body:
            request = Request(self.server, data=body, method="PUT")
            for key, value in {
                "Content-Length": f["bytes"],
                "Content-Type": "application/octet-stream",
                "X-Save-Path": quote(f["path"]),
                "X-Save-Sha256": f["sha256"],
                "X-Save-Modified": f["modified_ns"],
            }.items():
                request.add_header(key, str(value))
            self._open(request).close()

    def list(self):
        """Online copies, newest first. Server text is checked before any use."""
        try:
            with self._open(Request(self.server)) as reply:
                rows = json.loads(reply.read(4 * 1024**2))["saves"]
            good = []
            for r in rows:
                if (
                    re.fullmatch(r"[a-f0-9]{16}", r["id"])
                    and re.fullmatch(r"\d{4}-\d{2}-\d{2}", r["day"])
                    and HEX.fullmatch(r["sha256"])
                    and re.fullmatch(r"\d{1,19}", r["modified"])
                    and type(r["bytes"]) is int
                    and 0 < r["bytes"] <= MAX_FILE
                    and slot(r["path"])
                ):
                    check_child(self.archive.recovery, r["path"])
                    good.append(r)
        except OSError as e:
            raise Unreachable("Cannot reach the online server.") from e
        except (ValueError, KeyError, TypeError, AttributeError) as e:
            raise Problem("The online server sent an unreadable list.") from e
        return sorted(good, key=lambda r: (r["day"], r["path"]), reverse=True)

    def download(self, row):
        """Fetch one save into a fresh Recovery folder. Never touches live saves."""
        a = self.archive
        a.recovery.mkdir(parents=True, exist_ok=True)
        a._space(row["bytes"])
        dest = a.recovery / f"online-{row['day']}-{uuid.uuid4().hex[:8]}"
        with workspace(a.recovery) as tmp:
            target = check_child(tmp, "SaveGames/" + row["path"])
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                reply = self._open(Request(f"{self.server}/{row['id']}/{row['day']}"))
                with reply, target.open("xb") as out:
                    left = row["bytes"] + 1
                    while left and (chunk := reply.read(min(left, 1024 * 1024))):
                        out.write(chunk)
                        left -= len(chunk)
                    out.flush()
                    os.fsync(out.fileno())
            except OSError as e:
                raise Unreachable("The download was interrupted. Try again.") from e
            if target.stat().st_size != row["bytes"] or digest(target) != row["sha256"]:
                raise Problem("The download failed verification. Try again.")
            modified = int(row["modified"])
            try:
                os.utime(target, ns=(modified, modified))
            except (OSError, OverflowError):
                pass
            tmp.rename(dest)
        return dest
