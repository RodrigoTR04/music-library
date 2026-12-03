"""Export the library database to a file, and import one back.

    python3 server.py --export library.db       # a copy of the database
    python3 server.py --import library.db       # replace this library with that copy

The same two things are on the Folders page. An import brings the folder list along: it is read back from
the database's `sources` table, so the folders shown are the ones the imported library was scanned from.
They are only checked at the next scan, so a library scanned on another machine can be browsed here
without its music being here.
"""
import os
import shutil
import sqlite3
from pathlib import Path

import config
import scan

TABLES = {"sources", "tracks", "tags_raw", "covers", "artists", "albums", "genres", "track_genres",
          "album_genres", "years", "flags", "stats"}


def check(path):
    """Raise ValueError unless `path` is a library database this version can browse."""
    try:
        db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    except sqlite3.Error:
        raise ValueError("That is not a library database.")
    try:
        version = db.execute("PRAGMA user_version").fetchone()[0]
        objects = {name: kind for kind, name in db.execute("SELECT type, name FROM sqlite_master")}
        views = [n for n, k in objects.items() if k in ("view", "trigger")]
    except sqlite3.Error:
        raise ValueError("That is not a library database.")
    finally:
        db.close()
    if not TABLES <= {n for n, k in objects.items() if k == "table"}:
        raise ValueError("That is not a library database.")
    if version != scan.VERSION:
        raise ValueError("That database comes from a different version of this app. Scan the folders again instead.")
    if views:                                  # nothing here makes views or triggers; a file with them is not ours
        raise ValueError("That is not a library database.")


def roots_of(path):
    """The folder list an imported database was scanned from."""
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        rows = db.execute("SELECT label, path FROM sources ORDER BY position").fetchall()
    finally:
        db.close()
    return [{"label": label, **config.from_where(where)} for label, where in rows]


def incoming(data):
    """Where a database is put while it is being received, next to its final place."""
    return Path(data) / "import.tmp"


def install(data, new):
    """Check the database at `new` and make it the library in the data folder, then take its folders too.
    `new` is moved, so it should sit in the data folder already (a replace must not cross file systems)."""
    check(new)
    roots = roots_of(new)
    os.replace(new, config.db_path(data))
    config.save(data, roots)


def export(data, dest):
    """Copy the library database to `dest`. A scan only ever replaces the file whole, so a plain copy is consistent."""
    src = config.db_path(data)
    if not src.exists():
        raise ValueError("There is no library to export yet.")
    dest = Path(dest)
    tmp = dest.with_name(dest.name + ".tmp")
    try:
        shutil.copyfile(src, tmp)
        os.replace(tmp, dest)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def import_file(data, src):
    """Install the database file `src`, leaving it where it is."""
    Path(data).mkdir(parents=True, exist_ok=True)
    tmp = incoming(data)
    try:
        shutil.copyfile(src, tmp)
        install(data, tmp)
    finally:
        tmp.unlink(missing_ok=True)
