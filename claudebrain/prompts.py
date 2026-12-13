"""Saved prompts: one JSON file each in ~/.claudebrain/prompts/, apart from memory. Synced and exported."""
import json
import re
import time

from . import config, embed
from .util import atomic_write, ulid

MAX_TITLE, MAX_INTENT, MAX_BODY = 120, 1000, 50_000


def _dir():
    return config.home() / "prompts"


def _read_all() -> dict:
    out = {}
    for f in _dir().glob("*.json") if _dir().is_dir() else ():
        try:
            p = json.loads(f.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            continue
        if isinstance(p, dict) and p.get("id") == f.stem:
            out[f.stem] = p
    return out


def all_() -> list:
    """Live prompts, by title."""
    return sorted((p for p in _read_all().values() if not p.get("deleted")), key=lambda p: p["title"].casefold())


def get(pid: str) -> dict:
    p = _read_all().get(str(pid))
    if not p or p.get("deleted"):
        raise ValueError(f"no saved prompt {pid!r}")
    return p


def _write(p: dict) -> dict:
    p["updated"] = int(time.time())
    atomic_write(_dir() / f"{p['id']}.json", json.dumps(p, indent=1, ensure_ascii=False).encode())
    return p


def save(title, body, intent="", pid=None) -> dict:
    """Add (no pid) or update. Titles are unique, case ignored."""
    title, body, intent = str(title or "").strip(), str(body or "").strip(), str(intent or "").strip()
    if not title or not body:
        raise ValueError("a prompt needs a title and the prompt text")
    if len(title) > MAX_TITLE or len(intent) > MAX_INTENT or len(body) > MAX_BODY:
        raise ValueError(f"too long: title ≤ {MAX_TITLE}, intent ≤ {MAX_INTENT}, prompt ≤ {MAX_BODY} characters")
    clash = next((p for p in all_() if p["title"].casefold() == title.casefold() and p["id"] != pid), None)
    if clash:
        raise ValueError(f"a prompt titled {clash['title']!r} already exists (titles ignore case)")
    p = get(pid) if pid else {"id": ulid(), "created": int(time.time())}
    p.update(title=title, body=body, intent=intent)
    return _write(p)


def delete(pid: str) -> None:
    get(pid)
    _write({"id": pid, "deleted": True})  # a tombstone, so sync doesn't bring it back


def _words(s: str) -> set:
    return {w for w in re.findall(r"[a-z0-9]+", s.casefold()) if len(w) > 2}


def match(query: str, cfg=None, model=None) -> list:
    """Prompts that fit `query`, best first. One item = use it; several = ask which; none = no match.
    An exact title (case ignored) wins outright; otherwise title + intent are scored by words and,
    when the embedding model is loaded, by meaning. Prompts scoring close to the best are all returned."""
    q, ps = " ".join(str(query or "").split()), all_()
    exact = [p for p in ps if p["title"].casefold() == q.casefold()]
    if exact or not q:
        return exact
    qw = _words(q)
    if model is None and cfg is not None:
        model = embed.get(cfg)
    qv = embed.vector(model, q) if model else None
    scored = []
    for p in ps:
        text = f"{p['title']} {p.get('intent', '')}"
        s = 1.0 if q.casefold() in p["title"].casefold() else len(qw & _words(text)) / len(qw) if qw else 0.0
        if qv is not None:
            s = max(s, float(embed.vector(model, text) @ qv))
        if s >= 0.5:
            scored.append((s, p))
    scored.sort(key=lambda x: -x[0])
    return [p for s, p in scored if s >= scored[0][0] - 0.1] if scored else []


def as_text(p: dict) -> str:
    return f"## {p['title']}\nWhen to use: {p.get('intent') or '-'}\n\n{p['body']}"
