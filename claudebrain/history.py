"""Full conversation archive: one gzip JSON file per session, per model profile + project.

Never put in the prompt whole; the model searches it on demand (MCP: search_history, read_session).
"""
import datetime
import gzip
import json
from pathlib import Path

from . import config, store
from .util import atomic_write, ulid

CHUNK = 2000  # chars per indexed piece of a long message


def hist_dir(profile: str, project: str) -> Path:
    return store.scope_dir("profile/local" if project else "profile/global", profile, project) / "history"


def write(s: dict) -> Path:
    """Archive a closed session. Files are written once and never changed (safe to sync)."""
    p = hist_dir(s["profile"], s["project"]) / f"{ulid()}.json.gz"
    data = {k: s.get(k) for k in ("session", "profile", "project", "started", "last", "transcript", "events")}
    atomic_write(p, gzip.compress(json.dumps(data).encode(), mtime=0))
    return p


def load(path) -> dict:
    return json.loads(gzip.decompress(Path(path).read_bytes()))


def iter_files():
    base = config.home() / "profiles"
    if base.is_dir():
        yield from base.rglob("history/*.json.gz")


def refresh(db) -> None:
    """Index archives into SQLite FTS (called by cache.refresh)."""
    seen = {str(f): f for f in iter_files()}
    known = dict(db.execute("SELECT path, mtime FROM hfile"))
    for p in known.keys() - seen.keys():
        db.execute("DELETE FROM hfile WHERE path=?", (p,))
        db.execute("DELETE FROM hfts WHERE path=?", (p,))
    for p, f in seen.items():
        try:
            mt = f.stat().st_mtime_ns
            if known.get(p) == mt:
                continue
            h = load(f)
        except (OSError, ValueError, EOFError):  # unreadable archive: skip, keep the file
            continue
        db.execute("INSERT OR REPLACE INTO hfile VALUES(?,?,?,?,?)",
                   (p, mt, h.get("profile") or "", h.get("project") or "", h.get("started") or 0))
        db.execute("DELETE FROM hfts WHERE path=?", (p,))
        for i, m in enumerate(h.get("transcript") or []):
            text = m.get("text") or ""
            for c in range(0, max(len(text), 1), CHUNK):
                db.execute("INSERT INTO hfts VALUES(?,?,?,?)", (p, i, m.get("role", ""), text[c:c + CHUNK]))


def _day(ts) -> str:
    return datetime.datetime.fromtimestamp(ts or 0).strftime("%Y-%m-%d %H:%M")


def search(db, profile: str, project: str, query: str, limit: int = 8) -> str:
    from .recall import fts_query
    q = fts_query(query)
    if not q:
        return "Empty query."
    rows = db.execute(
        """SELECT hfile.path, hfile.started, hfts.idx, hfts.role, snippet(hfts, 3, '[', ']', '…', 30)
           FROM hfts JOIN hfile ON hfile.path = hfts.path
           WHERE hfts MATCH ? AND hfile.profile = ? AND hfile.project = ?
           ORDER BY bm25(hfts) LIMIT ?""", (q, store.sanitize(profile), project, limit)).fetchall()
    if not rows:
        return "No matches in past sessions."
    return "\n".join(f"- session {Path(p).name.split('.')[0]} · {_day(ts)} · msg {i} · {role}: {snip}"
                     for p, ts, i, role, snip in rows) + \
        "\n(Use read_session with a session id and offset to read more.)"


def read_session(profile: str, project: str, session_id: str, offset: int = 0, max_chars: int = 8000) -> str:
    p = hist_dir(profile, project) / f"{Path(session_id).name}.json.gz"
    if not p.exists():  # a session archived in parts: its newest part
        parts = sorted((f for f in hist_dir(profile, project).glob("*.json.gz") if load(f).get("session") == session_id),
                       key=lambda f: f.name)
        if not parts:
            return f"No session {session_id} for this project. Use the ids search_history returns."
        p = parts[-1]
    h = load(p)
    msgs = h.get("transcript") or []
    out, size, i = [f"Session {session_id} · {_day(h.get('started'))} · {len(msgs)} messages"], 0, max(0, offset)
    while i < len(msgs) and size < max_chars:
        line = f"[{i}] {msgs[i].get('role')}: {msgs[i].get('text', '')}"
        out.append(line[: max_chars - size])
        size += len(line)
        i += 1
    if i < len(msgs):
        out.append(f"(more: read_session offset={i})")
    return "\n".join(out)
