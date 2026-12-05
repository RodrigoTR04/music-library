"""Which folders the library is built from, and where the app keeps its files.

The folder list lives in <data dir>/config.json:
    {"roots": [{"label": "Music", "path": "/home/me/Music"},
               {"label": "Desktop", "path": "/mnt/music", "host": "rodri-desktop"}, ...]}
Each folder is one "library" in the UI; the label is what the app calls it. A folder with a "host" is
on another machine and is read over ssh (see remote.py); on the command line it is written host:/path.
"""
import json
import os
from pathlib import Path, PurePosixPath

import remote

HERE = Path(__file__).resolve().parent


def data_dir(arg=None):
    return Path(arg or os.environ.get("MUSIC_LIBRARY_DATA") or HERE / "data").expanduser().resolve()


def db_path(data):
    return Path(data) / "music.db"


def where(root):
    """How a folder is written for people (and for the command line): /path, or host:/path."""
    return f"{root['host']}:{root['path']}" if root.get("host") else root["path"]


def from_where(text):
    """The inverse of where(): '/path' -> {'path'}, 'host:/path' -> {'host', 'path'}."""
    host, path = remote.split(text)
    return {"host": host, "path": path} if host else {"path": text}


def normalise(entries):
    """[str | {"path", "label"?, "host"?}] -> validated [{"label", "path", "host"?}].
    Raises ValueError with a readable message. Folders on another machine are checked over ssh."""
    roots, labels, seen = [], set(), set()
    for e in entries:
        label, path, host = (e.get("label"), e.get("path"), e.get("host")) if isinstance(e, dict) else (None, e, None)
        if isinstance(path, str) and "=" in path and not Path(path).exists() and not label:
            label, path = path.split("=", 1)          # LABEL=PATH on the command line
        path = str(path or "").strip()
        if not path:
            raise ValueError("A folder path is empty.")
        if not host and not Path(path).expanduser().exists():
            host, path = remote.split(path)           # host:/path
        if host:
            host = remote.check_host(host.strip())
            try:
                path = remote.call(host, "realpath", path=path)[0]["path"]
            except OSError as err:                    # the folder, not the connection
                raise ValueError(f"On {host}, {err}")
            except remote.RemoteError as err:
                raise ValueError(str(err))
            name = PurePosixPath(path).name
            default = f"{name or path} on {host.rpartition('@')[2]}"
        else:
            path = Path(path).expanduser()
            if not path.is_dir():
                raise ValueError(f"{path} is not a folder that exists.")
            path = path.resolve()
            default = path.name or str(path)
        key = (host, str(path))
        if key in seen:
            continue
        seen.add(key)
        label = (label or "").strip() or default
        base, n = label, 2
        while label.lower() in labels:                # two folders both called "Music"
            label, n = f"{base} {n}", n + 1
        labels.add(label.lower())
        roots.append({"label": label, "path": str(path), **({"host": host} if host else {})})
    if not roots:
        raise ValueError("Add at least one folder.")
    return roots


def load(data):
    try:
        return json.loads((Path(data) / "config.json").read_text())
    except (OSError, ValueError):
        return {"roots": []}


def save(data, roots):
    Path(data).mkdir(parents=True, exist_ok=True)
    (Path(data) / "config.json").write_text(json.dumps({"roots": roots}, indent=2, ensure_ascii=False) + "\n")
