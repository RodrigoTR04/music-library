#!/usr/bin/env python3
"""Scan one or more music folders and write every track's metadata into a SQLite database.

    python3 scan.py ~/Music
    python3 scan.py ~/Music Games=/mnt/disk/soundtracks --data ./data
    python3 scan.py Desktop=rodri-desktop:/mnt/music            # a folder on another machine, over ssh

Each folder becomes one library in the UI. Give it a name with LABEL=PATH, otherwise the
folder's own name is used. Formats: mp3, flac, ogg, opus, m4a/mp4, wav, aiff.

Layer 1 - extracted from the files (this module)
    sources   the folders that were scanned (host:/path for folders on another machine)
    tracks    one row per audio file: location, technical info, the common tags as columns,
              lyrics, ReplayGain, MusicBrainz ids
    tags_raw  every tag of every track as (track_id, tag, value)
    covers    de-duplicated cover art, stored as resized JPEG thumbnails
Layer 2 - built for the browser UI (derive.py, run automatically at the end)
"""
import argparse
import hashlib
import io
import os
import re
import sqlite3
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath

from PIL import Image

import config
import derive
import remote
import tags

VERSION = 2            # bump when the table layout changes; the server asks for a rescan on a mismatch
COVER_MAX = 512
# dot-files and NAS system folders; "...Baby One More Time" is a real folder name, ".git" is not
HIDDEN = re.compile(r"^\.[^.]|^@eaDir$|^#recycle$")
COVER_NAMES = ("cover", "folder", "front", "album", "albumart", "artwork")
COVER_EXTS = (".jpg", ".jpeg", ".png", ".webp")
REMOTE_WORKERS = 4     # ssh connections reading tags at once; each file costs a few round trips

SCHEMA = f"""
PRAGMA journal_mode = DELETE;
PRAGMA user_version = {VERSION};
CREATE TABLE sources (
    label     TEXT PRIMARY KEY,            -- what the UI calls this folder
    path      TEXT NOT NULL,
    position  INTEGER NOT NULL,            -- order the folders were given in
    n_tracks  INTEGER, n_albums INTEGER, seconds REAL, bytes INTEGER   -- filled in by derive.py
);
CREATE TABLE tracks (
    id            INTEGER PRIMARY KEY,
    source        TEXT NOT NULL REFERENCES sources(label),
    rel_path      TEXT NOT NULL UNIQUE,    -- source label + path inside that folder
    folder        TEXT NOT NULL,           -- directory inside the source folder, '' for its top level
    filename      TEXT,
    file_size     INTEGER,
    file_mtime    REAL,
    -- audio stream
    codec         TEXT,
    tag_format    TEXT,
    duration      REAL,
    bitrate       INTEGER,
    bitrate_mode  TEXT,
    sample_rate   INTEGER,
    channels      INTEGER,
    bit_depth     INTEGER,
    encoder       TEXT,
    -- main tags
    title         TEXT,
    artist        TEXT,
    album         TEXT,
    album_artist  TEXT,
    track_no      INTEGER,
    track_total   INTEGER,
    disc_no       INTEGER,
    disc_total    INTEGER,
    year          INTEGER,
    date_raw      TEXT,                    -- the date tag as written
    original_date TEXT,
    genre         TEXT,
    composer      TEXT,
    bpm           INTEGER,
    musical_key   TEXT,
    copyright     TEXT,
    publisher     TEXT,
    -- lyrics
    lyrics        TEXT,
    lyrics_synced INTEGER NOT NULL DEFAULT 0,  -- the lyrics carry timestamps
    has_sylt      INTEGER NOT NULL DEFAULT 0,
    lrc_text      TEXT,                    -- sidecar .lrc file, if any
    -- ReplayGain
    rg_track_gain TEXT, rg_track_peak REAL,
    rg_album_gain TEXT, rg_album_peak REAL,
    -- MusicBrainz
    mb_track_id TEXT, mb_album_id TEXT, mb_artist_id TEXT,
    mb_albumartist_id TEXT, mb_releasegroup_id TEXT, mb_recording_id TEXT,
    -- cover
    cover_hash    TEXT,
    cover_src     TEXT,                    -- embedded | folder
    cover_w       INTEGER,
    cover_h       INTEGER,
    cover_bytes   INTEGER,
    n_covers      INTEGER NOT NULL DEFAULT 0,   -- images embedded in the file
    n_frames      INTEGER,
    -- filled in by derive.py
    album_id      INTEGER,
    artist_id     INTEGER,
    album_pos     INTEGER,                 -- position within the album
    flags         INTEGER NOT NULL DEFAULT 0,  -- metadata-gap bitmask, see flags table
    search        TEXT                     -- lowercase text the UI search matches against
);
CREATE TABLE tags_raw (
    track_id INTEGER NOT NULL REFERENCES tracks(id),
    frame    TEXT NOT NULL,
    value    TEXT
);
CREATE INDEX tags_raw_track ON tags_raw(track_id);
CREATE TABLE covers (
    hash  TEXT PRIMARY KEY,
    mime  TEXT,
    data  BLOB,
    color TEXT,                            -- dominant colour as #rrggbb, set by derive.py
    color_key REAL                         -- sort position along the colour wheel
);
CREATE INDEX tracks_artist ON tracks(artist);
CREATE INDEX tracks_album  ON tracks(album);
CREATE INDEX tracks_genre  ON tracks(genre);
CREATE INDEX tracks_year   ON tracks(year);
CREATE INDEX tracks_album_id ON tracks(album_id, album_pos);
"""


class ScanError(Exception):
    pass


def make_thumb(data):
    """Return (jpeg_bytes, orig_w, orig_h) or None if the image is unreadable."""
    try:
        im = Image.open(io.BytesIO(data))
        w, h = im.size
        im = im.convert("RGB")
        im.thumbnail((COVER_MAX, COVER_MAX), Image.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=82, optimize=True)
        return buf.getvalue(), w, h
    except Exception:
        return None


class Tree:
    """One music folder. Paths inside it are posix strings relative to its root, '' for the root itself."""

    def __init__(self):
        self.art = {}                       # folder -> its cover image bytes, or None
        self.names = {}                     # folder -> {file name: relative path}

    def sidecars(self, folder):
        """The files in one folder, as {name: relative path}."""
        if folder not in self.names:
            self.names[folder] = self._files_in(folder)
        return self.names[folder]

    def close(self):
        pass


class LocalTree(Tree):
    def __init__(self, root):
        super().__init__()
        self.root = Path(root)

    def find_audio(self):
        """Every audio file (symlinked folders followed once), sorted for a stable id order."""
        found, seen = [], set()
        for d, dirs, files in os.walk(self.root, followlinks=True):
            st = os.stat(d)
            if (st.st_dev, st.st_ino) in seen:       # a symlink loop
                dirs[:] = []
                continue
            seen.add((st.st_dev, st.st_ino))
            dirs[:] = sorted(x for x in dirs if not HIDDEN.match(x))
            for f in files:
                if not HIDDEN.match(f) and Path(f).suffix.lower() in tags.AUDIO_EXTS:
                    found.append((Path(d) / f).relative_to(self.root).as_posix())
        return sorted(found, key=str.lower)

    def stat(self, rel):
        st = (self.root / rel).stat()
        return st.st_size, st.st_mtime

    def read_tags(self, rel):
        p = self.root / rel
        return tags.read(p, p.stat().st_size)

    def read_bytes(self, rel):
        return (self.root / rel).read_bytes()

    def show(self, rel):
        return str(self.root / rel)

    def _files_in(self, folder):
        try:
            return {p.name: (Path(folder) / p.name).as_posix() for p in (self.root / folder).iterdir() if p.is_file()}
        except OSError:
            return {}


class RemoteTree(Tree):
    """A folder on another machine, read through remote.py. Every thread that reads gets its own connection."""

    def __init__(self, host, root):
        super().__init__()
        self.host, self.root = host, root
        self.files = {}                     # relative path -> (size, mtime), audio files and their sidecars
        self.mine, self.agents, self.lock = threading.local(), [], threading.Lock()

    def agent(self):
        if not hasattr(self.mine, "agent"):
            self.mine.agent = remote.Agent(self.host)
            with self.lock:
                self.agents.append(self.mine.agent)
        return self.mine.agent

    def find_audio(self):
        keep_names = [stem + ext for stem in COVER_NAMES for ext in COVER_EXTS]
        head, _ = self.agent().request("walk", path=self.root, hidden=HIDDEN.pattern, keep_names=keep_names,
                                       keep_ext=sorted(tags.AUDIO_EXTS | {".lrc"}))
        self.files = {rel: (size, mtime) for rel, size, mtime in head["files"]}
        return sorted((r for r in self.files if PurePosixPath(r).suffix.lower() in tags.AUDIO_EXTS), key=str.lower)

    def stat(self, rel):
        return self.files[rel]

    def read_tags(self, rel):
        size = self.files[rel][0]
        return tags.read(remote.RemoteFile(self.agent(), self._abs(rel), size), size)

    def read_bytes(self, rel):
        return self.agent().request("read", path=self._abs(rel), ranges=[(0, self.files[rel][0])])[1]

    def show(self, rel):
        return f"{self.host}:{self._abs(rel)}"

    def _abs(self, rel):
        return self.root.rstrip("/") + "/" + rel

    def _files_in(self, folder):
        prefix = folder + "/" if folder else ""
        return {r[len(prefix):]: r for r in self.files if r.startswith(prefix) and "/" not in r[len(prefix):]}

    def close(self):
        for a in self.agents:
            a.close()


def folder_art(tree, folder):
    """cover.jpg / folder.png / ... sitting in a folder, as (bytes) or None."""
    if folder not in tree.art:
        names = {n.lower(): rel for n, rel in tree.sidecars(folder).items()}
        data = None
        for stem in COVER_NAMES:
            for ext in COVER_EXTS:
                if stem + ext in names:
                    try:
                        data = tree.read_bytes(names[stem + ext])
                    except OSError:
                        pass
                    break
            if data:
                break
        tree.art[folder] = data
    return tree.art[folder]


def parent_dir(folder):
    parent = PurePosixPath(folder).parent.as_posix()
    return "" if parent == "." else parent


def read_track(tree, rel, label, covers):
    folder = parent_dir(rel)
    size, mtime = tree.stat(rel)
    row = {
        "source": label, "rel_path": f"{label}/{rel}", "folder": folder,
        "filename": PurePosixPath(rel).name, "file_size": size, "file_mtime": mtime,
    }
    fields, raws, pics = tree.read_tags(rel)
    row.update(fields)
    row["n_covers"] = len(pics)

    data, src = None, None
    if pics:
        front = [p for p in pics if p[1]]
        data, src = (front or pics)[0][0], "embedded"
    else:
        data = folder_art(tree, folder)
        if not data and derive.DISC_DIR.match(PurePosixPath(folder).name) and folder:
            data = folder_art(tree, parent_dir(folder))       # art sits above the CD1/CD2 folders
        src = "folder" if data else None
    if data:
        h = hashlib.sha1(data).hexdigest()
        if h not in covers:
            covers[h] = make_thumb(data)
        if covers[h]:
            row.update(cover_hash=h, cover_src=src, cover_bytes=len(data),
                       cover_w=covers[h][1], cover_h=covers[h][2])
    lrc = PurePosixPath(rel).with_suffix(".lrc").name
    if lrc in tree.sidecars(folder):
        text = tree.read_bytes(tree.sidecars(folder)[lrc]).decode("utf-8", errors="replace")
        row["lrc_text"] = text.replace("\r\n", "\n").replace("\r", "\n")
    return row, raws


def scan(roots, out, progress=None):
    """Scan roots ([{"label", "path", "host"?}]) into a new database at `out` and return a summary dict.

    The old database is replaced only when the whole scan succeeds. progress(phase, done, total)
    is called as it goes; phase is 'finding', 'reading' or 'deriving'. A folder with a "host" is read
    over ssh; if that connection fails the scan stops with a ScanError."""
    trees = [RemoteTree(r["host"], r["path"]) if r.get("host") else LocalTree(r["path"]) for r in roots]
    try:
        return _scan(roots, trees, Path(out), progress or (lambda *a: None))
    except remote.RemoteError as e:
        raise ScanError(str(e))
    finally:
        for t in trees:
            t.close()


def _scan(roots, trees, out, progress):
    out.parent.mkdir(parents=True, exist_ok=True)

    progress("finding", 0, 0)
    files = []
    for r, tree in zip(roots, trees):
        files += [(tree, rel, r["label"]) for rel in tree.find_audio()]
        progress("finding", len(files), 0)
    if not files:
        raise ScanError("No audio files were found in " + ", ".join(config.where(r) for r in roots)
                        + ". Supported: " + ", ".join(sorted(e[1:] for e in tags.AUDIO_EXTS)) + ".")

    tmp = out.with_suffix(".tmp")
    tmp.unlink(missing_ok=True)
    db = sqlite3.connect(tmp)
    covers, errors, t0 = {}, [], time.time()

    def read_one(item):
        tree, rel, label = item
        try:
            return read_track(tree, rel, label, covers), None
        except remote.RemoteError:
            raise
        except Exception as e:             # unreadable file: record it, keep going
            return None, (tree.show(rel), str(e) or repr(e))

    # a remote file costs a few round trips, so several are read at once
    pool = ThreadPoolExecutor(REMOTE_WORKERS) if any(isinstance(t, RemoteTree) for t in trees) else None
    try:
        db.executescript(SCHEMA)
        db.executemany("INSERT INTO sources (label, path, position) VALUES (?,?,?)",
                       [(r["label"], config.where(r), i) for i, r in enumerate(roots)])
        for i, (read, error) in enumerate(pool.map(read_one, files) if pool else map(read_one, files), 1):
            if error:
                errors.append(error)
                continue
            row, raws = read
            keys = list(row)
            cur = db.execute(f"INSERT INTO tracks ({','.join(keys)}) VALUES ({','.join('?' * len(keys))})",
                             [row[k] for k in keys])
            db.executemany("INSERT INTO tags_raw VALUES (?,?,?)",
                           [(cur.lastrowid, k, None if v is None else str(v)) for k, v in raws])
            if i % 25 == 0 or i == len(files):
                progress("reading", i, len(files))
        if len(errors) == len(files):
            raise ScanError(f"None of the {len(files)} audio files could be read. First error: {errors[0][1]}")

        db.executemany("INSERT INTO covers (hash, mime, data) VALUES (?,?,?)",
                       [(h, "image/jpeg", v[0]) for h, v in covers.items() if v])
        db.commit()
        progress("deriving", 0, 0)
        stats = derive.derive(db)
        db.execute("VACUUM")
        db.close()
        os.replace(tmp, out)
    except BaseException:
        db.close()
        tmp.unlink(missing_ok=True)
        raise
    finally:
        if pool:
            pool.shutdown(cancel_futures=True)
    return {"tracks": len(files) - len(errors), "covers": len(covers), "errors": errors,
            "seconds": round(time.time() - t0, 1), "albums": stats["albums"], "artists": stats["artists"]}


def main():
    ap = argparse.ArgumentParser(description="Scan music folders into the library database.")
    ap.add_argument("folders", nargs="*", help="PATH, LABEL=PATH or [LABEL=]HOST:/PATH (over ssh); default: the folders saved by the app")
    ap.add_argument("--data", help="where the database and config live (default ./data)")
    args = ap.parse_args()

    data = config.data_dir(args.data)
    try:
        roots = config.normalise(args.folders or config.load(data)["roots"])
    except ValueError as e:
        raise SystemExit(f"error: {e}")
    config.save(data, roots)

    def show(phase, done, total):
        if phase == "reading" and done % 500 == 0:
            print(f"  {done}/{total}")
    print("Scanning " + ", ".join(f"{r['label']} ({config.where(r)})" for r in roots))
    try:
        res = scan(roots, config.db_path(data), show)
    except ScanError as e:
        raise SystemExit(f"error: {e}")
    print(f"Done in {res['seconds']} s: {res['tracks']} tracks, {res['albums']} albums, "
          f"{res['artists']} artists, {res['covers']} covers -> {config.db_path(data)}")
    for path, e in res["errors"]:
        print("could not read", path, "-", e, file=sys.stderr)


if __name__ == "__main__":
    main()
