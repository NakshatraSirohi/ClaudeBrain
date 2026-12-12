"""SQLite cache over the memory files: rebuildable, never synced, safe to delete."""
import sqlite3

from . import config, history, store
from .util import ulid_ms

SCHEMA = """
CREATE TABLE IF NOT EXISTS mem(path TEXT PRIMARY KEY, mtime INTEGER, id TEXT, type TEXT, status TEXT,
  scope TEXT, profile TEXT, project TEXT, importance REAL, created INTEGER, dead INTEGER);
CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(path UNINDEXED, body, tags);
CREATE TABLE IF NOT EXISTS vec(path TEXT PRIMARY KEY, mtime INTEGER, v BLOB);
CREATE TABLE IF NOT EXISTS vecmeta(model TEXT);
CREATE TABLE IF NOT EXISTS hfile(path TEXT PRIMARY KEY, mtime INTEGER, profile TEXT, project TEXT, started REAL);
CREATE VIRTUAL TABLE IF NOT EXISTS hfts USING fts5(path UNINDEXED, idx UNINDEXED, role UNINDEXED, text);
"""


def connect() -> sqlite3.Connection:
    p = config.home() / "cache" / "brain.sqlite"
    p.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(p, check_same_thread=False)
    db.executescript(SCHEMA)
    return db


def refresh(db: sqlite3.Connection) -> None:
    """Bring the cache in line with the files on disk."""
    seen = {str(f): f for f in store.iter_files()}
    known = dict(db.execute("SELECT path, mtime FROM mem"))
    for p in known.keys() - seen.keys():
        db.execute("DELETE FROM mem WHERE path=?", (p,))
        db.execute("DELETE FROM fts WHERE path=?", (p,))
    for p, f in seen.items():
        try:
            mt = f.stat().st_mtime_ns
            dead = int(store.is_dead(f))
            if known.get(p) == mt:
                db.execute("UPDATE mem SET dead=? WHERE path=? AND dead!=?", (dead, p, dead))
                continue
            m = store.read(f)
        except (OSError, ValueError, KeyError):
            continue  # unreadable or malformed: skip it, the file stays for inspection
        db.execute("INSERT OR REPLACE INTO mem VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                   (p, mt, m["id"], m["type"], m["status"], m["scope"], m["profile"], m["project"],
                    m["importance"], ulid_ms(m["id"]), dead))
        db.execute("DELETE FROM fts WHERE path=?", (p,))
        db.execute("INSERT INTO fts VALUES(?,?,?)", (p, m["body"], " ".join(m["tags"])))
    history.refresh(db)
    db.commit()
