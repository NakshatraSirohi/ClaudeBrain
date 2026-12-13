"""Recall: pick the most relevant approved memories for a query, within a token budget.

Prompt-cache rule: the <memory> block built for a session is frozen (server keeps it), so Claude's prompt cache can
reuse the processed prompt. New memories for later messages go into that message instead (delta).
"""
import json
import re
import time

from . import config, embed, history, store
from .store import SCOPES
from .util import atomic_write, tokens, ulid_ms

# fixed text (prompt-cache safe): memory goes stale (undo, edits outside the chat) and this model guesses
RULE = ("Notes from past sessions; they can be out of date. Read a file before stating what it contains. "
        "Never say you did something unless a tool call in this chat did it.")
RECALL_TYPES = ("fact", "procedure", "lesson", "fix")
DAY = 86_400_000


def fts_query(text: str) -> str:
    words = dict.fromkeys(re.findall(r"\w{3,}", text.lower()))
    return " OR ".join(f'"{w}"' for w in list(words)[:30])


# ---- ranking: local usage stats (not synced; a memory is never deleted, only ranked down) ----
def _stats_path():
    return config.home() / "run" / "stats.json"


def load_stats() -> dict:
    try:
        return json.loads(_stats_path().read_text())
    except (OSError, ValueError):
        return {}


def save_stats(st: dict) -> None:
    atomic_write(_stats_path(), json.dumps(st).encode())


def bump(ids, field: str, n: int = 1) -> None:
    st = load_stats()
    for i in ids:
        e = st.setdefault(i, {})
        e[field] = e.get(field, 0) + n
        e["last"] = time.time()
        if field in ("used", "useful"):
            e["last_used"] = time.time()
    save_stats(st)


def carry(old: str, new: str) -> None:
    st = load_stats()
    if old in st:
        st[new] = st.pop(old)
        save_stats(st)


def rank(st: dict, mid: str) -> float:
    e = st.get(mid, {})
    return (1 + e.get("used", 0) + 2 * e.get("useful", 0)) / (1 + 0.2 * e.get("shown", 0)) * 0.3 ** e.get("wrong", 0)


def fresh(st: dict, mid: str, created_ms: float) -> float:
    """Age counts from the last time the memory was used, not only from when it was written."""
    return max(created_ms, st.get(mid, {}).get("last_used", 0) * 1000)


def faded(st: dict, mid: str, now_ms: float, days: int) -> bool:
    """Out of automatic recall only after `days` (default 30) and only if often shown, never used."""
    e = st.get(mid, {})
    return (now_ms - ulid_ms(mid)) > days * DAY and e.get("shown", 0) >= 5 and not e.get("used") \
        and not e.get("useful")


# ---- per-session log: how much memory was shown and used, errors and corrections (Health tab, A/B) ----
def _log_path():
    return config.home() / "run" / "recall-log.json"


def load_log() -> dict:
    try:
        return json.loads(_log_path().read_text())
    except (OSError, ValueError):
        return {}


def log_session(session: str, add: dict | None = None, **set_) -> None:
    """Update one session's row: set fields, or add to counters. Rows older than 60 days are dropped."""
    lg, now = load_log(), time.time()
    row = lg.setdefault(session, {"t": now, "arm": "on", "tokens": 0, "shown": 0, "used": 0, "wrong": 0,
                                  "errors": 0, "corrections": 0, "prompts": 0})
    row.update(set_)
    for k, n in (add or {}).items():
        row[k] = row.get(k, 0) + n
    lg = {k: v for k, v in lg.items() if now - v.get("t", now) < 60 * 86400}
    atomic_write(_log_path(), json.dumps(lg).encode())


def use_rate(days: int = 30) -> float | None:
    """Share of shown memories that got used, over recent sessions with memory on. None until 20 were shown."""
    cut = time.time() - days * 86400
    rows = [r for r in load_log().values() if r.get("t", 0) > cut and r.get("arm") == "on"]
    shown = sum(r.get("shown", 0) for r in rows)
    return sum(r.get("used", 0) for r in rows) / shown if shown >= 20 else None


def demoted(st: dict, mid: str, after: int) -> bool:
    e = st.get(mid, {})
    return e.get("shown", 0) >= after and not e.get("used") and not e.get("useful")


# ---- just-in-time rules: a memory about a file or command, shown right before a tool call touches it ----
_TRIG = re.compile(r"`([^`\n]{4,120})`|((?:[\w.~-]+/)+[\w.-]+/?)|\b([\w-]+\.(?:py|js|ts|tsx|json|toml|md|sh|go|rs|yml|yaml|env|lock|sql|html|css))\b")
_RULE = re.compile(r"\b(never|don'?t|do not|must|always|avoid|only|before|instead of|not)\b", re.I)


def triggers(body: str, tags) -> list:
    """Paths, file names and commands a memory is about (tags `when:X` too). Only memories that state a rule."""
    out = [t[5:] for t in tags if t.startswith("when:") and len(t) > 7]
    if len(body) > 400:  # a rule is short; long notes and procedures only mention files in passing
        return out
    for sent in re.split(r"(?<=[.!?;])\s+|\n+", body):
        if not _RULE.search(sent):  # the file or command must be in the same sentence as the rule word
            continue
        for m in _TRIG.finditer(sent):
            t = (m.group(1) or m.group(2) or m.group(3)).strip().strip("/")
            if len(t) >= 4 and t not in out:
                out.append(t)
    return out[:8]


def jit_index(db) -> list:
    """[(id, line, [triggers])] over approved rule-like memories."""
    rows = db.execute(f"""SELECT m.id, m.type, m.scope, fts.body, fts.tags FROM fts JOIN mem m ON m.path = fts.path
                          WHERE m.dead = 0 AND m.status = 'approved'
                            AND m.type IN ('preference', 'fact', 'lesson', 'fix')""").fetchall()
    out = []
    for mid, type_, scope, body, tags in rows:
        tr = triggers(body, (tags or "").split())
        if tr:
            out.append((mid, line(mid, type_, scope, body), tr))
    return out


def jit_match(index: list, target: str, project: str, skip=(), limit: int = 2) -> list:
    """Memories whose trigger appears in the tool call's path or command (case-insensitive)."""
    t = target.lower()
    hits = [(mid, ln) for mid, ln, tr in index if mid not in skip and any(x.lower() in t for x in tr)]
    return hits[:limit]


def _layer(db, scope, profile, project, q):
    return db.execute(
        f"""SELECT m.id, m.type, m.importance, m.created, fts.body, bm25(fts)
            FROM fts JOIN mem m ON m.path = fts.path
            WHERE fts MATCH ? AND m.dead = 0 AND m.status = 'approved' AND m.scope = ?
              AND m.profile = ? AND m.project = ? AND m.type IN ({",".join("?" * len(RECALL_TYPES))})
            ORDER BY bm25(fts) LIMIT 50""",
        (q, scope, profile if scope.startswith("profile") else "",
         project if scope.endswith("/local") else "", *RECALL_TYPES)).fetchall()


def _vlayer(db, scope, profile, project, qv, min_sim):
    rows = db.execute(
        f"""SELECT m.id, m.type, m.importance, m.created, fts.body, vec.v
            FROM mem m JOIN fts ON fts.path = m.path JOIN vec ON vec.path = m.path
            WHERE m.dead = 0 AND m.status = 'approved' AND m.scope = ?
              AND m.profile = ? AND m.project = ? AND m.type IN ({",".join("?" * len(RECALL_TYPES))})""",
        (scope, profile if scope.startswith("profile") else "",
         project if scope.endswith("/local") else "", *RECALL_TYPES)).fetchall()
    return [r for r, _ in embed.similar(rows, qv, min_sim)]


def _fuse(fts_rows, vec_rows) -> dict:
    """id -> (type, importance, created, body, relevance > 0). Keyword only: -bm25.
    Hybrid: reciprocal rank fusion, so bm25 and cosine need no common scale."""
    if not vec_rows:
        return {r[0]: (*r[1:5], -r[5]) for r in fts_rows}
    out = {}
    for rows in (fts_rows, vec_rows):
        for i, r in enumerate(rows):
            old = out.get(r[0], (*r[1:5], 0.0))
            out[r[0]] = (*old[:4], old[4] + 1 / (60 + i))
    return out


def line(mid, type_, scope, body, cut: int = 0) -> str:
    text = " ".join(body.split())
    if cut and len(text) > cut:  # one line; recall(id) gives the full text
        text = text[:cut].rsplit(" ", 1)[0] + " …"
    return f"- [{type_} · {scope} · id {mid[-6:]}] " + text


def left_out(db, cfg) -> set:
    """Ids kept out of automatic recall: promoted to CLAUDE.md (retire on), and just-in-time rules (skip_in_block)."""
    out = set()
    if cfg.get("promote", {}).get("retire", True):
        out |= {i for (i,) in db.execute("""SELECT m.id FROM mem m JOIN fts ON fts.path = m.path
                                            WHERE m.dead = 0 AND fts.tags LIKE '%in:claude_md%'""")}
    if cfg.get("jit", {}).get("enabled") and cfg["jit"].get("skip_in_block"):
        out |= {mid for mid, _, _ in jit_index(db)}
    return out


def hidden(db, cfg) -> set:
    """Global memories made in a project that is switched off (Projects mode): never recalled.
    Older globals with no from: tag stay visible."""
    if cfg.get("switch", {}).get("mode", "all") == "all":
        return set()
    rows = db.execute("""SELECT m.id, fts.tags FROM mem m JOIN fts ON fts.path = m.path
                         WHERE m.dead = 0 AND m.scope LIKE '%global' AND fts.tags LIKE '%from:%'""")
    return {mid for mid, tags in rows
            if any(t.startswith("from:") and not config.project_on(cfg, t[5:]) for t in tags.split())}


def desktop_recall(db, cfg, query: str, limit: int = 20) -> str:
    """Desktop chat recall: its own memories; with desktop.reads_code also Claude Code's (read-only)."""
    q = fts_query(query)
    if not q:
        return ""
    code = cfg.get("desktop", {}).get("reads_code")
    rows = db.execute(
        f"""SELECT m.id, m.type, m.scope, m.project, fts.body FROM fts JOIN mem m ON m.path = fts.path
            WHERE fts MATCH ? AND m.dead = 0 AND m.status = 'approved' AND m.type IN ({",".join("?" * len(RECALL_TYPES))})
              AND (m.scope = 'desktop' {"OR 1" if code else ""}) ORDER BY bm25(fts) LIMIT 100""",
        (q, *RECALL_TYPES)).fetchall()
    skip = hidden(db, cfg)
    out = [line(i, t, sc, b) for i, t, sc, p, b in rows
           if i not in skip and (not p or config.project_on(cfg, p))][:limit]
    return "\n".join(out)


def memories(db, cfg, profile, project, query, budget, scopes=SCOPES, skip=(), auto=True):
    """[(id, line)] ranked by relevance x importance x recency x usage, within budget tokens."""
    rc, st, now, q = cfg["recall"], load_stats(), time.time() * 1000, fts_query(query)
    ad = cfg.get("adapt", {})
    cut = rc.get("compact_chars", 160) if rc.get("compact") and auto else 0
    skip = set(skip) | (left_out(db, cfg) if auto else set()) | hidden(db, cfg)
    if cfg.get("desktop", {}).get("code_reads") and scopes == SCOPES:
        scopes = (*SCOPES, "desktop")  # read-only; gets the budget the other scopes left
    model = embed.get(cfg)
    qv = embed.vector(model, query) if model is not None and query.strip() else None
    out, carry = [], 0.0
    for scope in (scopes if q or qv is not None else ()):
        if scope.endswith("/local") and not project:
            continue
        share, used = budget * rc["shares"].get(scope, 0) + carry, 0
        vrows = _vlayer(db, scope, profile, project, qv, cfg["embed"]["min_similarity"]) if qv is not None else []
        fused = _fuse(_layer(db, scope, profile, project, q) if q else [], vrows)
        rows = [(mid, *v) for mid, v in fused.items()
                if mid not in skip and not (auto and faded(st, mid, now, rc.get("fade_after_days", 30)))
                and not (auto and ad.get("enabled") and demoted(st, mid, ad.get("demote_after_shown", 8)))]
        rows.sort(key=lambda r: -r[5] * (0.5 + r[2]) * rank(st, r[0]) / (1 + (now - fresh(st, r[0], r[3])) / DAY / 30))
        for mid, type_, _, _, body, _ in rows:
            ln = line(mid, type_, scope, body, cut)
            if used + tokens(ln) <= share:
                out.append((mid, ln))
                used += tokens(ln)
        carry = share - used
    return out


def head(profile, project, cfg) -> list[str]:
    """Continuity: brief, last session, recent plan, task board."""
    rc, out = cfg["recall"], []
    if not project:
        return out
    for type_, title, cap in (("brief", "## Project brief", rc.get("brief_tokens", 2000)),
                              ("handoff", "## Last session", rc.get("handoff_tokens", 1500)),
                              ("plan", "## Latest plan", rc.get("plan_tokens", 1500))):
        m = store.latest(type_, profile, project)
        if m and not (type_ == "plan" and time.time() * 1000 - ulid_ms(m["id"]) > 14 * DAY):
            out += [title, m["body"][: cap * 4]]
    tasks = store.open_tasks(project)
    if tasks:
        out += ["## Open tasks (task_done when finished)", *(f"- [{t['id'][-6:]}] {t['body']}" for t in tasks[:30])]
    if history.hist_dir(profile, project).is_dir():
        out.append("(Older sessions are archived: use the search_history tool for details.)")
    return out


CORE_HINT = ("More memory exists than shown here: call the recall tool with a topic when the task needs it, "
             "or recall with an id for a memory's full text.")


def budget_for(cfg) -> int:
    """Session block size: core or full, shrunk when little of what is shown gets used (adapt)."""
    rc, ad = cfg["recall"], cfg.get("adapt", {})
    b = rc.get("core_tokens", 3000) if rc.get("mode") == "core" else rc["budget_tokens"]
    rate = use_rate() if ad.get("enabled") else None
    if rate is not None and rate < ad.get("target_use_rate", 0.2):
        b = max(ad.get("min_tokens", 1000), int(b * max(rate / ad["target_use_rate"], 0.25)))
    return b


def build(db, cfg: dict, profile: str, project: str, query: str, scopes=SCOPES, auto=True):
    """The session's <memory> block. Returns (text, [shown ids])."""
    rc = cfg["recall"]
    top = head(profile, project, cfg)
    budget = (budget_for(cfg) if auto else rc["budget_tokens"]) - sum(tokens(x) for x in top)

    prefs, spent = [], 0
    out_ids = left_out(db, cfg) if auto else set()
    for mid, body in db.execute("""SELECT m.id, fts.body FROM fts JOIN mem m ON m.path = fts.path
                                   WHERE m.type='preference' AND m.status='approved' AND m.dead=0
                                   ORDER BY m.importance DESC, m.created DESC"""):
        if mid in out_ids:
            continue
        ln = "- " + " ".join(body.split())
        if spent + tokens(ln) > min(rc["preferences_tokens"], max(0, budget // 2)):
            break
        prefs.append(ln)
        spent += tokens(ln)

    mems = memories(db, cfg, profile, project, query, budget - spent, scopes, auto=auto)
    if not top and not prefs and not mems:
        return "", []
    out = ["<memory>", RULE + (" " + CORE_HINT if auto and rc.get("mode") == "core" else ""), *top]
    if prefs:
        out += ["## Preferences", *prefs]
    if mems:
        out += ["## Relevant memories (memory_feedback if one is wrong)", *(ln for _, ln in mems)]
    return "\n".join(out + ["</memory>"]), [i for i, _ in mems]


def delta(db, cfg, profile, project, query, shown) -> tuple[str, list]:
    """Memories for a later message that the frozen block doesn't already have."""
    mems = memories(db, cfg, profile, project, query, cfg["recall"].get("delta_tokens", 1500), skip=shown)
    if not mems:
        return "", []
    return "<memory-update>\n" + "\n".join(ln for _, ln in mems) + "\n</memory-update>", [i for i, _ in mems]


def _notes(db, project, q, types, limit):
    return db.execute(
        f"""SELECT m.id, m.type, m.scope, fts.body FROM fts JOIN mem m ON m.path = fts.path
            WHERE fts MATCH ? AND m.dead = 0 AND m.status = 'approved' AND m.project IN ('', ?)
              AND m.type IN ({",".join("?" * len(types))})
            ORDER BY bm25(fts) LIMIT ?""", (q, project, *types, limit)).fetchall()


def file_notes(db, project, path: str, skip=(), limit: int = 3) -> list:
    """Summary notes that mention a file (by name), for code-aware recall."""
    name = re.split(r"[\\/]", path.rstrip("/\\"))[-1]
    if len(name) < 3 or not re.search(r"\w", name):
        return []
    q = '"' + name.replace('"', "") + '"'
    # not handoff/plan: the newest is already in the session block, older ones are stale
    return [r for r in _notes(db, project, q, RECALL_TYPES, limit + len(skip)) if r[0] not in skip][:limit]


def fixes(db, project, command: str, error: str, limit: int = 2) -> list:
    """Known fixes for an error: same program, similar error words."""
    prog = (command.split() or [""])[0]
    q = fts_query(prog + " " + error)
    rows = _notes(db, project, q, ("fix",), 10) if q and prog else []
    return [r for r in rows if f"`{prog}" in r[3]][:limit]
