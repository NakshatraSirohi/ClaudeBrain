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


def line(mid, type_, scope, body) -> str:
    return f"- [{type_} · {scope} · id {mid[-6:]}] " + " ".join(body.split())


def memories(db, cfg, profile, project, query, budget, scopes=SCOPES, skip=(), auto=True):
    """[(id, line)] ranked by relevance x importance x recency x usage, within budget tokens."""
    rc, st, now, q = cfg["recall"], load_stats(), time.time() * 1000, fts_query(query)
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
                if mid not in skip and not (auto and faded(st, mid, now, rc.get("fade_after_days", 30)))]
        rows.sort(key=lambda r: -r[5] * (0.5 + r[2]) * rank(st, r[0]) / (1 + (now - fresh(st, r[0], r[3])) / DAY / 30))
        for mid, type_, _, _, body, _ in rows:
            ln = line(mid, type_, scope, body)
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


def build(db, cfg: dict, profile: str, project: str, query: str, scopes=SCOPES, auto=True):
    """The session's <memory> block. Returns (text, [shown ids])."""
    rc = cfg["recall"]
    top = head(profile, project, cfg)
    budget = rc["budget_tokens"] - sum(tokens(x) for x in top)

    prefs, spent = [], 0
    for (body,) in db.execute("""SELECT fts.body FROM fts JOIN mem m ON m.path = fts.path
                                 WHERE m.type='preference' AND m.status='approved' AND m.dead=0
                                 ORDER BY m.importance DESC, m.created DESC"""):
        ln = "- " + " ".join(body.split())
        if spent + tokens(ln) > rc["preferences_tokens"]:
            break
        prefs.append(ln)
        spent += tokens(ln)

    mems = memories(db, cfg, profile, project, query, budget - spent, scopes, auto=auto)
    if not top and not prefs and not mems:
        return "", []
    out = ["<memory>", RULE, *top]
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
