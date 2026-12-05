"""Read music folders on another machine over ssh.

Nothing is installed on the other machine. A small Python program (AGENT, below) is sent through
`ssh host python3 ...` and answers requests on stdin/stdout: list a folder, walk a tree, hand out byte
ranges of a file. The tags are still parsed on this machine, by mutagen reading a RemoteFile that
fetches only the parts of the file it asks for, so a scan moves the tag blocks and covers, not the audio.

Needs `ssh` here and `python3` (3.6+) there, and a login that works without a password prompt (keys,
an agent, or Tailscale SSH). `ssh <host>` must already work from this machine, host key included.

    Agent(host).request("walk", path="~/Music", ...)    # a connection of your own, as a scan uses
    call(host, "ls", path="/mnt/music", exts=[...])     # a shared long-lived connection, for the UI
"""
import base64
import collections
import json
import re
import shlex
import subprocess
import threading

HOST = re.compile(r"(?:[\w.+-]+@)?[\w.-]+")            # user@name, name or an address; never starts with "-"
REMOTE = re.compile(r"((?:[\w.+-]+@)?[\w.-]+):(.+)")   # host:/path, as scp writes it
BLOCK = 64 * 1024
READ_AHEAD = 256 * 1024
TAIL = 64 * 1024                                       # ID3v1 / APE tags and mp4 atoms sit at the end

AGENT = r'''
import json, os, re, sys
inp, out = sys.stdin.buffer, sys.stdout.buffer
MAX_READ = 64 << 20

def reply(head, *chunks):
    out.write(json.dumps(head).encode() + b"\n")
    for c in chunks:
        out.write(c)
    out.flush()

def folder(a):
    p = os.path.realpath(os.path.expanduser(a["path"] or "~"))
    if not os.path.isdir(p):
        raise OSError(p + " is not a folder that exists.")
    return p

def realpath(a):
    return {"path": folder(a)}

def ls(a):
    p, exts = folder(a), set(a["exts"])
    dirs, audio, note = [], 0, None
    try:
        for name in sorted(os.listdir(p), key=str.lower):
            if name.startswith("."):
                continue
            full = os.path.join(p, name)
            if os.path.isdir(full):
                dirs.append({"name": name, "path": full})
            elif os.path.splitext(name)[1].lower() in exts:
                audio += 1
    except PermissionError:
        note = "This folder cannot be read."
    parent = os.path.dirname(p)
    return {"path": p, "parent": parent if parent != p else None, "dirs": dirs[:2000], "audio": audio,
            "note": note, "home": os.path.expanduser("~")}

def walk(a):
    root, hidden = folder(a), re.compile(a["hidden"])
    keep_ext, keep_names = set(a["keep_ext"]), set(a["keep_names"])
    found, seen = [], set()
    for d, dirs, files in os.walk(root, followlinks=True):
        st = os.stat(d)
        if (st.st_dev, st.st_ino) in seen:
            dirs[:] = []
            continue
        seen.add((st.st_dev, st.st_ino))
        dirs[:] = sorted(x for x in dirs if not hidden.match(x))
        for f in files:
            if hidden.match(f) or not (os.path.splitext(f)[1].lower() in keep_ext or f.lower() in keep_names):
                continue
            try:
                s = os.stat(os.path.join(d, f))
            except OSError:
                continue
            found.append([os.path.relpath(os.path.join(d, f), root), s.st_size, s.st_mtime])
    return {"root": root, "files": found}

def read(a):
    # not through reply(): the reply carries the bytes themselves
    with open(a["path"], "rb") as f:
        size = os.fstat(f.fileno()).st_size
        chunks = []
        for off, n in a["ranges"]:
            if n > MAX_READ:
                raise OSError("read too large")
            f.seek(off)
            chunks.append(f.read(n))
    reply({"size": size, "sizes": [len(c) for c in chunks]}, *chunks)

OPS = {"realpath": realpath, "ls": ls, "walk": walk}
reply({"hello": 1})
for line in inp:
    try:
        req = json.loads(line)
        if req["op"] == "read":
            read(req)
        else:
            reply(OPS[req["op"]](req))
    except Exception as e:
        if getattr(e, "strerror", None):
            reply({"error": (e.filename + ": " if e.filename else "") + e.strerror})
        else:
            reply({"error": str(e) or repr(e)})
'''


class RemoteError(Exception):
    """The connection itself failed (or a host name was refused). Fatal for whatever was using it."""


def check_host(host):
    if not isinstance(host, str) or not HOST.fullmatch(host) or host.startswith("-"):
        raise ValueError(f"{host!r} is not a host name that ssh can reach.")
    return host


def split(spec):
    """'host:/path' -> ('host', '/path'); anything else -> (None, spec)."""
    m = REMOTE.fullmatch(spec.strip())
    return (m[1], m[2]) if m else (None, spec)


def _argv(host):
    boot = 'exec(__import__("base64").b64decode("%s"))' % base64.b64encode(AGENT.encode()).decode()   # no quoting trouble in any shell
    return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
            "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4",
            "--", host, "python3 -c " + shlex.quote(boot)]


class Agent:
    """One ssh connection running the agent. Requests are answered one at a time."""

    def __init__(self, host):
        self.host = check_host(host)
        self.lock = threading.Lock()
        self.stderr = collections.deque(maxlen=20)
        try:
            self.proc = subprocess.Popen(_argv(self.host), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=subprocess.PIPE)
        except OSError as e:
            raise RemoteError(f"Could not run ssh: {e}")
        self.drainer = threading.Thread(target=self._drain, daemon=True)
        self.drainer.start()
        for line in iter(self.proc.stdout.readline, b""):      # skip a login banner if there is one
            if line.startswith(b'{"hello"'):
                return
        raise RemoteError(self._why("Could not start on"))

    def _drain(self):
        for line in self.proc.stderr:
            self.stderr.append(line.decode("utf-8", "replace").rstrip())

    def _why(self, what):
        self.close()
        try:
            self.proc.wait(5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        self.drainer.join(2)
        text = " ".join(l for l in self.stderr if l).strip().rstrip(".")
        hint = " Is python3 installed there?" if "python3" in text and "not found" in text else ""
        return f"{what} {self.host}: {text or 'the connection closed'}.{hint}"

    def request(self, op, **args):
        """Send one request; returns (reply dict, payload bytes). A failure on the remote side is an OSError."""
        with self.lock:
            try:
                self.proc.stdin.write(json.dumps({"op": op, **args}).encode() + b"\n")
                self.proc.stdin.flush()
                line = self.proc.stdout.readline()
                head = json.loads(line) if line else None
                payload = self.proc.stdout.read(sum(head["sizes"])) if head and "sizes" in head else b""
            except (BrokenPipeError, ValueError):
                head = None
            if head is None:
                raise RemoteError(self._why("Lost the connection to"))
        if "error" in head:
            raise OSError(head["error"])
        return head, payload

    def close(self):
        for f in (self.proc.stdin, self.proc.stdout):
            try:
                f.close()
            except OSError:
                pass
        if self.proc.poll() is None:
            self.proc.terminate()


_shared, _shared_lock = {}, threading.Lock()


def call(host, op, **args):
    """One request on a long-lived connection to host, reconnecting once if it went away. For the UI."""
    for attempt in (0, 1):
        with _shared_lock:
            agent = _shared.get(host)
            if agent is None or agent.proc.poll() is not None:
                agent = _shared[host] = Agent(host)
        try:
            return agent.request(op, **args)
        except RemoteError:
            with _shared_lock:
                _shared.pop(host, None)
            if attempt:
                raise


class RemoteFile:
    """Just enough of a binary file object for mutagen, backed by byte-range requests.

    The start and the end of the file arrive together up front; anything else mutagen seeks to is
    fetched in 64 KiB blocks, reading ahead, so most files cost one or two round trips."""

    def __init__(self, agent, path, size):
        self.agent, self.path, self.size, self.name = agent, path, size, path
        self.pos, self.blocks = 0, {}
        self._fetch([(0, min(size, READ_AHEAD)), (max(0, size - TAIL), min(size, TAIL))])

    def _fetch(self, spans):
        """Load the blocks covering the given (offset, length) spans, one request for all of them."""
        ranges, planned = [], set()
        for off, n in spans:
            missing = [b for b in range(off // BLOCK, (off + n - 1) // BLOCK + 1)
                       if b not in self.blocks and b not in planned]
            if missing:                                   # first to last of the gap; blocks in between are cheap
                planned.update(missing)
                ranges.append((missing[0] * BLOCK, (missing[-1] + 1) * BLOCK - missing[0] * BLOCK))
        if not ranges:
            return
        head, data = self.agent.request("read", path=self.path, ranges=ranges)
        at = 0
        for (off, _), n in zip(ranges, head["sizes"]):
            for i in range(0, n, BLOCK):
                self.blocks[off // BLOCK + i // BLOCK] = data[at + i:at + min(i + BLOCK, n)]
            at += n

    def read(self, n=-1):
        end = self.size if n is None or n < 0 else min(self.size, self.pos + n)
        if end <= self.pos:
            return b""
        want = end - self.pos
        if self.pos // BLOCK not in self.blocks:          # a jump: read ahead, the next read is probably close by
            want = min(max(want, READ_AHEAD), self.size - self.pos)
        self._fetch([(self.pos, want)])
        first, last = self.pos // BLOCK, (end - 1) // BLOCK
        data = b"".join(self.blocks[b] for b in range(first, last + 1))
        out = data[self.pos - first * BLOCK:end - first * BLOCK]
        self.pos += len(out)
        return out

    def seek(self, offset, whence=0):
        self.pos = offset if whence == 0 else self.pos + offset if whence == 1 else self.size + offset
        self.pos = max(0, self.pos)
        return self.pos

    def tell(self):
        return self.pos

    def readable(self):
        return True

    def seekable(self):
        return True

    def close(self):
        self.blocks.clear()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
