"""Upkeep: send doubtful memories back to review (never delete), similar-memory check, doctor, overview,
CLAUDE.md export, backups, code version for the daemon's self-restart."""
import datetime
import hashlib
import json
import os
import re
import shutil
import sys
import time
from pathlib import Path

from . import archive, config, embed, project, recall, store
from .util import atomic_write, ulid_ms

KEEP_TYPES = ("fact", "procedure", "lesson", "fix", "preference")
REASONS = {"unused": "shown often but never used", "wrong": "marked wrong by Claude several times",
           "outdated": "Claude said it is out of date", "expired": "its expiry date passed",
           "source_gone": "the file it is about no longer exists",
           "source_changed": "the file it is about no longer contains what it names"}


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
    rows = db.execute(f"""SELECT m.path, m.id, fts.tags, m.project FROM mem m JOIN fts ON fts.path = m.path
                          WHERE m.dead = 0 AND m.status = 'approved'
                            AND m.type IN ({",".join("?" * len(KEEP_TYPES))})""", KEEP_TYPES).fetchall()
    moved = {}
    for path, mid, tags, key in rows:
        exp = expires_of(tags.split())
        reason = ("expired" if exp and exp < today else
                  "wrong" if st.get(mid, {}).get("wrong", 0) >= limit else
                  "unused" if recall.faded(st, mid, now, fade) else
                  source_check(tags.split(), key) if cfg["review"].get("track_sources", True) else "")
        if not reason:
            continue
        try:
            to_review(store.read(path), reason)
        except (OSError, ValueError, KeyError):
            continue
        moved[reason] = moved.get(reason, 0) + 1
    return moved


# ---- memories tied to their source files ----
_FILE = re.compile(r"`([^`\n]+)`|((?:[\w.-]+/)+[\w.-]+)|\b([\w-]+\.(?:py|js|ts|tsx|json|toml|md|sh|go|rs|yml|yaml|txt|html|css|sql))\b")
_IDENT = re.compile(r"`([A-Za-z_][\w.]{2,60})(?:\(\))?`|\b([a-z]+_[a-z0-9_]+|[a-z]+[A-Z]\w+)\b")
_SKIP_DIRS = {".git", "node_modules", "venv", ".venv", "__pycache__", "dist", "build", ".claudebrain-sync"}


def project_root(key: str) -> Path | None:
    paths = project.load_index().get(key, {}).get("paths") or []
    return Path(paths[0]) if paths and Path(paths[0]).is_dir() else None


def _find(root: Path, name: str, cap: int = 5000) -> Path | None:
    """A relative path under root, or a bare file name found exactly once (first `cap` files)."""
    p = root / name
    if "/" in name:
        return p if p.is_file() and p.resolve().is_relative_to(root.resolve()) else None
    hits, n = [], 0
    for d, dirs, files in os.walk(root):
        dirs[:] = [x for x in dirs if x not in _SKIP_DIRS]
        n += len(files)
        if name in files:
            hits.append(Path(d) / name)
        if n > cap or len(hits) > 1:
            break
    return hits[0] if len(hits) == 1 else None


def source_tags(text: str, key: str) -> list:
    """`src:<file>` for project files the memory names, `anchor:<name>` for identifiers found in them."""
    root = project_root(key) if key else None
    if not root:
        return []
    files = []
    for m in _FILE.finditer(text):
        name = (m.group(1) or m.group(2) or m.group(3)).strip()
        if " " in name or len(name) > 200:
            continue
        f = _find(root, name)
        if f and f not in files:
            files.append(f)
    if not files:
        return []
    tags = [f"src:{f.relative_to(root).as_posix()}" for f in files[:3]]
    try:
        content = "\n".join(f.read_text(errors="ignore") for f in files[:3])
    except OSError:
        return tags
    idents = dict.fromkeys(m.group(1) or m.group(2) for m in _IDENT.finditer(text))
    tags += [f"anchor:{i}" for i in idents if i in content and "/" not in i and not i.endswith(tuple(".py .js .ts .md".split()))][:4]
    return tags


def source_check(tags, key: str | None = None) -> str:
    """'' if fine; 'source_gone' / 'source_changed' when the files a memory names moved on."""
    srcs = [t[4:] for t in tags if t.startswith("src:")]
    if not srcs:
        return ""
    root = project_root(key) if key else None
    if root is None:
        return ""  # project not on this machine: can't tell
    files = [root / s for s in srcs]
    if not any(f.is_file() for f in files):
        return "source_gone"
    anchors = [t[7:] for t in tags if t.startswith("anchor:")]
    if anchors:
        content = "\n".join(f.read_text(errors="ignore") for f in files if f.is_file())
        if any(a not in content for a in anchors):
            return "source_changed"
    return ""


# ---- contradictions: a new memory that disagrees with an approved one ----
_NEG = re.compile(r"\b(not|never|no|don'?t|doesn'?t|isn'?t|aren'?t|without|avoid|instead of)\b", re.I)
_VALUE = re.compile(r"`[^`]+`|\"[^\"]+\"|\b\d[\w.]*\b")


def contradictions(db, cfg, mid: str, body: str, limit: int = 2) -> list:
    """[(id, body, why)]: approved memories on the same topic that differ in a negation or a concrete value."""
    if not cfg["review"].get("check_contradictions", True):
        return []
    mine, out = _words(body), []
    q = recall.fts_query(body)
    if not q or not mine:
        return []
    for oid, obody in db.execute(
            f"""SELECT m.id, fts.body FROM fts JOIN mem m ON m.path = fts.path
                WHERE fts MATCH ? AND m.dead = 0 AND m.status = 'approved' AND m.id != ?
                  AND m.type IN ({",".join("?" * len(KEEP_TYPES))}) ORDER BY bm25(fts) LIMIT 8""",
            (q, mid, *KEEP_TYPES)):
        other = _words(obody)
        if len(mine & other) / max(1, min(len(mine), len(other))) < 0.5 or store.norm(obody) == store.norm(body):
            continue
        va, vb = set(_VALUE.findall(body)), set(_VALUE.findall(obody))
        if bool(_NEG.search(body)) != bool(_NEG.search(obody)):
            out.append((oid, obody, "one says not / never, the other does not"))
        elif va and vb and va != vb and not (va & vb):
            out.append((oid, obody, f"different values: {', '.join(sorted(va))[:60]} vs {', '.join(sorted(vb))[:60]}"))
        if len(out) >= limit:
            break
    return out


# ---- proven memories -> CLAUDE.md ----
def promotion_candidates(db, cfg) -> list:
    """[(id, body, uses)] approved, used `after_uses`+ times, never wrong, not in CLAUDE.md, not declined."""
    pc = cfg.get("promote", {})
    if not pc.get("enabled", True):
        return []
    st = recall.load_stats()
    out = []
    for mid, body, tags in db.execute(f"""SELECT m.id, fts.body, fts.tags FROM mem m JOIN fts ON fts.path = m.path
                                          WHERE m.dead = 0 AND m.status = 'approved'
                                            AND m.type IN ({",".join("?" * len(KEEP_TYPES))})""", KEEP_TYPES):
        e, t = st.get(mid, {}), (tags or "").split()
        uses = e.get("used", 0) + e.get("useful", 0)
        if uses >= pc.get("after_uses", 10) and not e.get("wrong") and "in:claude_md" not in t and "promote:no" not in t:
            out.append((mid, body, uses))
    return sorted(out, key=lambda x: -x[2])


# ---- effectiveness and the weekly digest ----
def effectiveness(db, days: int = 30) -> dict:
    cut = time.time() - days * 86400
    rows = [r for r in recall.load_log().values() if r.get("t", 0) > cut]
    arms = {}
    for arm in ("on", "off"):
        rs = [r for r in rows if r.get("arm") == arm]
        n = len(rs) or 1
        arms[arm] = {"sessions": len(rs), **{k: round(sum(r.get(k, 0) for r in rs) / n, 2)
                                             for k in ("tokens", "shown", "used", "errors", "corrections", "wrong", "prompts")}}
    on = [r for r in rows if r.get("arm") == "on"]
    shown = sum(r.get("shown", 0) for r in on)
    st = recall.load_stats()
    never = sorted(((mid, e.get("shown", 0)) for mid, e in st.items()
                    if e.get("shown", 0) >= 3 and not e.get("used") and not e.get("useful")), key=lambda x: -x[1])
    bodies = dict(db.execute("SELECT m.id, fts.body FROM mem m JOIN fts ON fts.path = m.path WHERE m.dead = 0"))
    return {"days": days, "use_rate": round(sum(r.get("used", 0) for r in on) / shown, 3) if shown >= 20 else None,
            "shown": shown, "arms": arms,
            "never_used": [{"id": mid, "shown": n, "body": bodies[mid]} for mid, n in never if mid in bodies][:10]}


def stats(db, cfg, days: int = 30) -> dict:
    """Stats tab: memory counts, daily series, per-memory usage and recent sessions."""
    import datetime
    counts = {}
    for col in ("status", "type", "scope"):
        counts[col] = dict(db.execute(f"SELECT {col}, COUNT(*) FROM mem WHERE dead = 0 GROUP BY {col} ORDER BY 2 DESC"))
    cut = time.time() - days * 86400
    rows = sorted((r for r in recall.load_log().values() if r.get("t", 0) > cut), key=lambda r: r["t"])
    daily = {}
    for r in rows:
        d = daily.setdefault(datetime.date.fromtimestamp(r["t"]).isoformat(),
                             {"sessions": 0, "tokens": 0, "shown": 0, "used": 0, "errors": 0, "corrections": 0, "wrong": 0})
        d["sessions"] += 1
        for k in ("tokens", "shown", "used", "errors", "corrections", "wrong"):
            d[k] += r.get(k, 0)
    keys = ("tokens", "shown", "used", "errors", "corrections", "wrong", "prompts")
    totals = {k: sum(r.get(k, 0) for r in rows) for k in keys}
    totals["sessions"], totals["off"] = len(rows), sum(r.get("arm") == "off" for r in rows)
    st = recall.load_stats()
    live = {i: (b, t, ty) for i, b, t, ty in db.execute(
        "SELECT m.id, fts.body, fts.tags, m.type FROM mem m JOIN fts ON fts.path = m.path WHERE m.dead = 0 AND m.status = 'approved'")}
    per = [{"id": i, "type": live[i][2], "body": live[i][0][:200], "shown": e.get("shown", 0), "used": e.get("used", 0),
            "useful": e.get("useful", 0), "wrong": e.get("wrong", 0), "last_used": e.get("last_used")}
           for i, e in st.items() if i in live]
    return {"counts": counts, "daily": daily, "totals": totals,
            "demoted": sum(recall.demoted(st, i, cfg["adapt"]["demote_after_shown"]) for i in live),
            "unseen": len(live) - len(per),
            "top_used": sorted((x for x in per if x["used"] or x["useful"]), key=lambda x: -(x["used"] + x["useful"]))[:15],
            "most_wrong": sorted((x for x in per if x["wrong"]), key=lambda x: -x["wrong"])[:15],
            "recent": [{**{k: r.get(k, 0) for k in keys}, "t": r["t"], "arm": r.get("arm", "on")} for r in rows[-20:][::-1]]}


def digest(db, cfg, days: int = 7) -> dict:
    cut = (time.time() - days * 86400) * 1000
    pend = db.execute("""SELECT m.id, m.created, fts.body, fts.tags FROM mem m JOIN fts ON fts.path = m.path
                         WHERE m.dead = 0 AND m.status = 'pending'""").fetchall()
    stale = [p for p in pend if any(t.startswith("review:") for t in (p[3] or "").split())]
    new = [p for p in pend if p[1] >= cut and p not in stale]
    conflicts = [p[0] for p in pend if contradictions(db, cfg, p[0], p[2])]
    eff = effectiveness(db)
    return {"new": len(new), "stale": len(stale), "contradictions": len(conflicts),
            "proven": len(promotion_candidates(db, cfg)), "use_rate": eff["use_rate"]}


def digest_text(d: dict) -> str:
    parts = [f"{d['new']} new", f"{d['stale']} back in review", f"{d['contradictions']} possible contradictions",
             f"{d['proven']} ready for CLAUDE.md"]
    if d.get("use_rate") is not None:
        parts.append(f"{round(d['use_rate'] * 100)}% of shown memories used")
    return ", ".join(parts)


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


# ---- reset: delete all memories, or everything back to a fresh install ----
MEMORY_PARTS = ("profiles", "shared", "desktop", "cache", "sync-state.json", "run/stats.json", "run/lesson-queue.json",
                "run/consolidate.json", "run/sessions")
ALL_PARTS = MEMORY_PARTS + ("checkpoints", "index.json", "run/current.json")


def reset(cfg, everything: bool = False, backup_first: bool = True) -> dict:
    """Delete memories (or everything) after a backup zip. Keeps the install, token, logs, backups and port.
    Sync is switched off: otherwise the next sync would pull every memory back from the drive."""
    h = config.home()
    saved = None
    if backup_first and any(True for _ in store.iter_files()):
        z = backup(cfg, force=True)  # raises if the backup folder is missing: then nothing is deleted
        saved = z.with_name(f"before-reset-{time.strftime('%Y-%m-%d-%H%M%S')}.zip")
        z.rename(saved)  # not named claudebrain-export-*, so backup rotation never removes it
    removed = []
    for part in ALL_PARTS if everything else MEMORY_PARTS:
        p = h / part
        if p.is_dir():
            shutil.rmtree(p)
        elif p.exists():
            p.unlink()
        else:
            continue
        removed.append(part)
    if everything:  # settings back to defaults, keeping what must not change: the port Claude is set up with
        cfgp = h / "config.toml"
        if cfgp.exists():
            cfgp.rename(h / f"config.toml.before-reset-{time.strftime('%Y%m%d%H%M%S')}")
        keep = (f"[daemon]\nport = {int(cfg['daemon']['port'])}\n"
                f"[sync]\nenabled = false\ndrive_marker = {json.dumps(cfg['sync']['drive_marker'])}\n")
        atomic_write(cfgp, ("# reset by claudebrain; the old file is next to this one\n" + keep).encode())
    else:
        config.set_value("sync", "enabled", False)
    return {"backup": str(saved) if saved else None, "removed": removed, "settings_reset": everything}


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
