"""Phase 6: optional local embeddings for hybrid recall (keyword + meaning).

Needs `pip install fastembed` (brings numpy + onnxruntime; the model, ~70 MB, downloads once into
~/.claudebrain/cache/models). Without it everything stays keyword-only (FTS5), exactly as before.
The model loads in a background thread, so a request never waits for a download.
Vectors live in the cache db (table vec): rebuildable, never synced.
"""
import threading

from . import config

DEFAULT_MODEL = "BAAI/bge-small-en-v1.5"
TYPES = ("fact", "procedure", "lesson", "fix", "preference")
_lock = threading.Lock()
_models: dict = {}   # name -> model, None (unavailable) or "loading"


def _name(cfg: dict) -> str:
    e = cfg.get("embed", {})
    return e.get("model", DEFAULT_MODEL) if e.get("enabled", True) else ""


def _load(name: str) -> None:
    try:
        from fastembed import TextEmbedding
        m = TextEmbedding(name, cache_dir=str(config.home() / "cache" / "models"))
    except Exception:  # not installed, offline, unknown model: keyword search only
        m = None
    with _lock:
        _models[name] = m


def get(cfg: dict, wait: bool = False):
    """The loaded model, or None (not ready yet / not available). Starts loading on first call."""
    name = _name(cfg)
    if not name:
        return None
    with _lock:
        m = _models.get(name, "start")
        if m == "start":
            _models[name] = "loading"
    if m == "start":
        if wait:
            _load(name)
        else:
            threading.Thread(target=_load, args=(name,), daemon=True).start()
    m = _models.get(name)
    return None if isinstance(m, str) else m


def _np():
    import numpy  # comes with fastembed; only imported when a model is loaded
    return numpy


def vector(model, text: str):
    np = _np()
    v = np.asarray(next(iter(model.embed([text]))), dtype=np.float32)
    return v / (np.linalg.norm(v) or 1.0)


def update(db, model, name: str = DEFAULT_MODEL, batch: int = 64) -> int:
    """Embed memories that have no vector yet (or changed). Returns how many were embedded."""
    if model is None:
        return 0
    np = _np()
    if db.execute("SELECT model FROM vecmeta").fetchone() != (name,):  # another model: vectors don't mix
        db.execute("DELETE FROM vec")
        db.execute("DELETE FROM vecmeta")
        db.execute("INSERT INTO vecmeta VALUES(?)", (name,))
    db.execute("DELETE FROM vec WHERE path NOT IN (SELECT path FROM mem WHERE dead = 0)")
    todo = db.execute(f"""SELECT m.path, m.mtime, fts.body FROM mem m JOIN fts ON fts.path = m.path
                          LEFT JOIN vec ON vec.path = m.path
                          WHERE m.dead = 0 AND m.type IN ({",".join("?" * len(TYPES))})
                            AND (vec.path IS NULL OR vec.mtime != m.mtime)""", TYPES).fetchall()
    for i in range(0, len(todo), batch):
        part = todo[i:i + batch]
        vs = np.asarray(list(model.embed([b for _, _, b in part])), dtype=np.float32)
        vs /= np.maximum(np.linalg.norm(vs, axis=1, keepdims=True), 1e-9)
        db.executemany("INSERT OR REPLACE INTO vec VALUES(?,?,?)",
                       [(p, mt, v.tobytes()) for (p, mt, _), v in zip(part, vs)])
    db.commit()
    return len(todo)


def similar(rows, qv, min_sim: float, limit: int = 50) -> list:
    """rows end with a vector blob; returns (row without blob, similarity) best first, sim >= min_sim."""
    if not rows:
        return []
    np = _np()
    # shortcut: brute force over every vector of the scope; fine for thousands, use sqlite-vec past ~50k
    sims = np.frombuffer(b"".join(r[-1] for r in rows), dtype=np.float32).reshape(len(rows), -1) @ qv
    best = [i for i in np.argsort(-sims)[:limit] if sims[i] >= min_sim]
    return [(rows[i][:-1], float(sims[i])) for i in best]
