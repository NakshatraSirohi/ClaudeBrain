"""Upkeep: send doubtful memories back to review (never delete), similar-memory check, doctor, overview,
CLAUDE.md export, backups, code version for the daemon's self-restart."""
import datetime
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path

from . import archive, config, embed, project, recall, store
from .util import ulid_ms

KEEP_TYPES = ("fact", "procedure", "lesson", "fix", "preference")
REASONS = {"unused": "shown often but never used", "wrong": "marked wrong by Claude several times",
           "outdated": "Claude said it is out of date", "expired": "its expiry date passed"}


# ---- review sweep: doubtful approved memories go back to pending; nothing is deleted ----
def expiry(text) -> str:
    """'30d', '2w', a number of days, or YYYY-MM-DD -> YYYY-MM-DD. '' clears it."""
    s = str(text or "").strip().lower()
    if not s:
        return ""
    m = re.fullmatch(r"(\d+)\s*([dw]?)", s)
    if m:
        days = int(m.group(1)) * (7 if m.group(2) == "w" else 1)
        return (datetime.date.today() + datetime.timedelta(days=days)).isoformat()
    try:
        return datetime.date.fromisoformat(s).isoformat()
    except ValueError:
        raise ValueError(f"bad expiry {text!r}: use 30d, 2w or YYYY-MM-DD") from None


def expires_of(tags) -> str:
    return next((t[8:] for t in tags if t.startswith("expires:")), "")


def with_expiry(tags, date: str) -> list:
    return [t for t in tags if not t.startswith("expires:")] + ([f"expires:{date}"] if date else [])


def reasons(tags) -> list:
    return [t[7:] for t in tags if t.startswith("review:")]


def to_review(mem: dict, reason: str) -> dict:
    tags = [t for t in mem["tags"] if not t.startswith("review:")] + [f"review:{reason}"]
    return store.revise(mem, mem["profile"], mem["project"], status="pending", tags=tags)


def approve_changes(mem: dict) -> dict:
    """Approving clears the review reason; an expired memory also loses its old expiry date."""
    tags = [t for t in mem["tags"] if not t.startswith("review:")]
    if "expired" in reasons(mem["tags"]):
        tags = with_expiry(tags, "")
    return {"status": "approved", "tags": tags}


def sweep(db, cfg) -> dict:
    """Approved memories that expired, were marked wrong too often, or are shown but never used -> pending."""
    st, now, today = recall.load_stats(), time.time() * 1000, datetime.date.today().isoformat()
    limit, fade = cfg["review"]["wrong_limit"], cfg["recall"].get("fade_after_days", 30)
    rows = db.execute(f"""SELECT m.path, m.id, fts.tags FROM mem m JOIN fts ON fts.path = m.path
                          WHERE m.dead = 0 AND m.status = 'approved'
                            AND m.type IN ({",".join("?" * len(KEEP_TYPES))})""", KEEP_TYPES).fetchall()
    moved = {}
    for path, mid, tags in rows:
        exp = expires_of(tags.split())
        reason = ("expired" if exp and exp < today else
                  "wrong" if st.get(mid, {}).get("wrong", 0) >= limit else
                  "unused" if recall.faded(st, mid, now, fade) else "")
        if not reason:
            continue
        try:
            to_review(store.read(path), reason)
        except (OSError, ValueError, KeyError):
            continue
        moved[reason] = moved.get(reason, 0) + 1
    return moved


# ---- possible conflicts: approved memories that say nearly the same thing ----
def _words(text):
    return {w for w in store.norm(text).split() if len(w) > 2}


def similar(db, cfg, mid: str, body: str, limit: int = 3) -> list:
    """[(id, body, score)] of approved memories close to `body` (word overlap, or meaning if fastembed)."""
    found, mine = {}, _words(body)
    q = recall.fts_query(body)
    if q and mine:
        for oid, obody in db.execute(
                f"""SELECT m.id, fts.body FROM fts JOIN mem m ON m.path = fts.path
                    WHERE fts MATCH ? AND m.dead = 0 AND m.status = 'approved' AND m.id != ?
                      AND m.type IN ({",".join("?" * len(KEEP_TYPES))}) ORDER BY bm25(fts) LIMIT 5""",
                (q, mid, *KEEP_TYPES)):
            other = _words(obody)
            score = len(mine & other) / max(1, min(len(mine), len(other)))
            if score >= 0.6:
                found[oid] = (obody, score)
    model = embed.get(cfg)
    if model is not None and body.strip():
        rows = db.execute(f"""SELECT m.id, fts.body, vec.v FROM mem m JOIN fts ON fts.path = m.path
                              JOIN vec ON vec.path = m.path WHERE m.dead = 0 AND m.status = 'approved'
                              AND m.id != ? AND m.type IN ({",".join("?" * len(KEEP_TYPES))})""",
                          (mid, *KEEP_TYPES)).fetchall()
        for (oid, obody), sim in embed.similar(rows, embed.vector(model, body), 0.85, limit):
            if sim > found.get(oid, ("", 0))[1]:
                found[oid] = (obody, sim)
    best = sorted(found.items(), key=lambda kv: -kv[1][1])[:limit]
    return [(oid, b, round(s, 2)) for oid, (b, s) in best]


# ---- all projects at a glance (`brief --all`) ----
def _newest(key: str, type_: str):
    best = None
    for d in (config.home() / "profiles").glob(f"*/local/{key}/{store.TYPES[type_]}"):
        for f in d.glob("*.md"):
            if not store.is_dead(f) and (best is None or f.name > best.name):
                best = f
    try:
        return store.read(best) if best else None
    except (OSError, ValueError, KeyError):
        return None


def overview(db) -> list:
    ix, out = project.load_index(), []
    pend = dict(db.execute("SELECT project, COUNT(*) FROM mem WHERE dead=0 AND status='pending' GROUP BY 1"))
    for key, name in project.list_projects().items():
        h = _newest(key, "handoff")
        out.append({"key": key, "name": name, "path": (ix.get(key, {}).get("paths") or [""])[0],
                    "pending": pend.get(key, 0),
                    "tasks": [{"id": t["id"][-6:], "body": t["body"]} for t in store.open_tasks(key)],
                    "handoff": h["body"] if h else "",
                    "last": datetime.datetime.fromtimestamp(ulid_ms(h["id"]) / 1000).strftime("%Y-%m-%d %H:%M")
                    if h else ""})
    out.sort(key=lambda p: p["last"], reverse=True)
    return out


def overview_text(db) -> str:
    glob = db.execute("SELECT COUNT(*) FROM mem WHERE dead=0 AND status='pending' AND project=''").fetchone()[0]
    lines = [f"{glob} global memory(ies) waiting in review", ""] if glob else []
    for p in overview(db):
        lines.append(f"## {p['name']}  ({p['last'] or 'no session summary yet'})  {p['path']}")
        if p["pending"]:
            lines.append(f"  {p['pending']} memory(ies) waiting in review")
        lines += [f"  [ ] [{t['id']}] {t['body']}" for t in p["tasks"][:5]]
        if len(p["tasks"]) > 5:
            lines.append(f"  … {len(p['tasks']) - 5} more task(s)")
        if p["handoff"]:
            lines.append("  last: " + " ".join(p["handoff"].split())[:280])
        lines.append("")
    return "\n".join(lines).strip() or "No projects with memory yet."


# ---- approved memories -> CLAUDE.md (only when the user asks for it) ----
HEAD = "## Lessons (from claudebrain)"


def claude_dir() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def claude_md(mem: dict) -> Path:
    """Add the memory as a line to the project's CLAUDE.md (global memory: ~/.claude/CLAUDE.md)."""
    if mem["project"]:
        paths = project.load_index().get(mem["project"], {}).get("paths") or []
        if not paths or not Path(paths[0]).is_dir():
            raise ValueError("project folder not known on this machine; open the project in Claude Code once")
        target = Path(paths[0]) / "CLAUDE.md"
    else:
        target = claude_dir() / "CLAUDE.md"
    line = "- " + " ".join(mem["body"].split())
    text = target.read_text(encoding="utf-8") if target.exists() else ""
    lines = text.splitlines()
    if line in lines:
        return target
    if HEAD not in lines:
        lines += ([""] if text.strip() else []) + [HEAD]
    i = lines.index(HEAD) + 1
    while i < len(lines) and lines[i].startswith("- "):  # end of our list
        i += 1
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("\n".join(lines[:i] + [line] + lines[i:]) + "\n", encoding="utf-8")
    return target


# ---- backups ----
def backup_dir(cfg) -> Path:
    return Path(cfg["backup"].get("dir") or config.home() / "backups").expanduser()


def backups(cfg) -> list:
    d = backup_dir(cfg)
    return sorted(d.glob("claudebrain-export-*.zip"), reverse=True) if d.is_dir() else []


def backup(cfg, force: bool = False) -> Path | None:
    """A dated export every `every_days`; keeps the newest `keep` zips (0 = keep all)."""
    b, old = cfg["backup"], backups(cfg)
    if b.get("dir"):  # a chosen folder on an unplugged drive: skip, never write to its empty mount point
        from .sync import _mounted
        d = backup_dir(cfg)
        if not d.is_dir() or not _mounted(d):
            if force:
                raise ValueError(f"backup folder {d} not found: is the drive plugged in?")
            return None
    if not force and (not b["every_days"] or (old and time.time() - old[0].stat().st_mtime < b["every_days"] * 86400)):
        return None
    if not force and not any(True for _ in store.iter_files()):
        return None
    p = archive.export(backup_dir(cfg))
    if b["keep"]:
        for z in backups(cfg)[b["keep"]:]:  # rotates old backup copies only; memory files are untouched
            z.unlink(missing_ok=True)
    return p


# ---- code version: the daemon restarts itself when its code changed on disk ----
def code_version() -> str:
    h = hashlib.sha256()
    here = Path(__file__).parent
    for f in sorted(here.glob("*.py")) + [here / "ui.html"]:
        try:
            s = f.stat()
        except OSError:
            continue
        h.update(f"{f.name}:{s.st_mtime_ns}:{s.st_size};".encode())
    return h.hexdigest()[:12]


# ---- doctor ----
def doctor(cfg, db) -> list:
    """[(level, name, detail)], level: ok | warn | fail | info."""
    from . import lessons, server
    from .setup_claude import EVENTS, desktop_dir
    out, h = [], config.home()

    def add(lvl, name, detail=""):
        out.append((lvl, name, detail))

    add("ok" if sys.version_info >= (3, 11) else "fail", "python", sys.version.split()[0])
    tok = h / "run" / "token"
    add("ok" if tok.exists() else "fail", "daemon token", str(tok) if tok.exists() else "missing: run the installer")
    if os.name != "nt":
        for p, want in ((h, "700"), (tok, "600")):
            if p.exists():
                mode = p.stat().st_mode & 0o777
                add("ok" if not mode & 0o077 else "fail", f"permissions of {p.name}",
                    oct(mode)[2:] if not mode & 0o077 else f"{oct(mode)[2:]}: others can read it (chmod {want} {p})")
    try:
        d = server.client("/api/health", timeout=3)
        same = d.get("code") == code_version()
        add("ok" if same else "warn", "daemon", f"running (pid {d.get('pid', '?')})" + (
            "" if same else "; it runs older code and restarts itself when it is not busy"))
    except OSError:
        add("info", "daemon", "not running (the next Claude Code prompt starts it)")
    s = claude_dir() / "settings.json"
    try:
        hooks = json.loads(s.read_text(encoding="utf-8")).get("hooks", {})
        miss = [e for e in EVENTS if "claudebrain" not in json.dumps(hooks.get(e, []))]
        add("fail" if miss else "ok", "Claude Code hooks",
            f"missing: {', '.join(miss)} (run the installer)" if miss else "all installed")
    except (OSError, ValueError):
        add("fail", "Claude Code hooks", f"{s} missing or unreadable (run the installer)")
    cmd = claude_dir() / "commands" / "brain.md"
    add("ok" if cmd.exists() else "warn", "slash commands", "/brain /review /remember" if cmd.exists()
        else "not installed (run the installer)")
    cj = Path(os.environ["CLAUDE_CONFIG_DIR"]) / ".claude.json" if os.environ.get("CLAUDE_CONFIG_DIR") \
        else Path.home() / ".claude.json"
    try:
        mcp = "claudebrain" in json.loads(cj.read_text(encoding="utf-8")).get("mcpServers", {})
    except (OSError, ValueError):
        mcp = False
    add("ok" if mcp else "warn", "MCP memory tools", "registered" if mcp else
        f"not found in {cj} (run the installer, or check `claude mcp list`)")
    dc = desktop_dir() / "claude_desktop_config.json"
    try:
        chat = "claudebrain" in json.loads(dc.read_text(encoding="utf-8")).get("mcpServers", {})
        add("ok" if chat else "warn", "Claude Desktop Chat tab", "connected" if chat else "not set up (run the installer)")
    except (OSError, ValueError):
        add("info", "Claude Desktop Chat tab", "Claude Desktop not found, or never opened")
    try:
        import fastembed  # noqa: F401
        add("ok", "meaning search", "fastembed installed")
    except ImportError:
        add("info", "meaning search", "keyword search only (pip install fastembed, then `claudebrain rebuild`)")
    cli = lessons.claude_cli(cfg)
    add("ok" if cli else "warn", "background jobs", f"{cli} -p" if cli else
        "no `claude` CLI found: session summaries and lessons wait in the queue")
    try:
        ok = db.execute("PRAGMA quick_check").fetchone()[0] == "ok"
    except Exception:  # noqa: BLE001  a damaged cache: rebuildable
        ok = False
    add("ok" if ok else "fail", "search cache", "ok" if ok else "damaged: run `claudebrain rebuild`")
    n = db.execute("SELECT COUNT(*) FROM mem WHERE dead=0 AND status='pending'").fetchone()[0]
    add("info" if n else "ok", "review", f"{n} memory(ies) waiting (`claudebrain review` or `claudebrain ui`)"
        if n else "nothing waiting")
    from . import sync
    found, problem = sync.targets(cfg)
    if problem:
        add("warn", "sync folder", problem)
    elif found:
        add("ok", "sync folder", ", ".join(str(f) for f in found) + ("" if cfg["sync"].get("folder") else " (auto-detected)"))
    else:
        add("info", "sync folder", "none (optional: pick one in `claudebrain ui` > Settings > Sync & backup)")
    if cfg["backup"].get("dir") and not backup_dir(cfg).is_dir():
        add("warn", "backup folder", f"{backup_dir(cfg)} not found: is the drive plugged in?")
    bk = backups(cfg)
    if bk:
        age = (time.time() - bk[0].stat().st_mtime) / 86400
        add("ok" if age < cfg["backup"]["every_days"] * 2 + 1 else "warn", "backup", f"{bk[0].name}, {age:.0f} day(s) old")
    else:
        add("info", "backup", "none yet (the daemon makes one weekly, or run `claudebrain backup`)")
    return out
