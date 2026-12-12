"""Phase 7: consolidation. Find near-duplicate approved memories (same type, scope, profile, project)
and ask the model to merge each pair into one note. The merge is saved as PENDING with
source "merge:<id>,<id>"; approving it (any review path, see store.revise) retires the originals.
Similarity: embedding cosine when available, else word overlap (Jaccard).
"""
from . import embed, lessons, store

TYPES = ("fact", "procedure", "lesson", "fix", "preference")
PROMPT = """You merge two notes from a coding assistant's long-term memory that say nearly the same thing.
Write ONE note that keeps every correct, specific detail from both (commands, paths, numbers) and drops repetition.
If they contradict each other, keep both claims and say they conflict. Do not add anything new.
Answer with ONLY a JSON object: {"text": "..."}"""


def _jaccard(a: str, b: str) -> float:
    x, y = set(store.norm(a).split()), set(store.norm(b).split())
    return len(x & y) / (len(x | y) or 1)


def _proposed() -> set:
    """Pairs already proposed (pending, approved or rejected): never ask twice."""
    out = set()
    for f in store.iter_files():
        try:
            src = store.read(f).get("source") or ""
        except (OSError, ValueError, KeyError):
            continue
        if isinstance(src, str) and src.startswith("merge:"):
            out.add(frozenset(src[6:].split(",")))
    return out


def pairs(db, cfg) -> list[tuple]:
    """[(similarity, path_a, path_b)] best first, at most max_pairs, none already proposed."""
    c, model = cfg["consolidate"], embed.get(cfg)
    rows = db.execute(f"""SELECT m.path, m.id, m.type, m.scope, m.profile, m.project, fts.body, vec.v
                          FROM mem m JOIN fts ON fts.path = m.path LEFT JOIN vec ON vec.path = m.path
                          WHERE m.dead = 0 AND m.status = 'approved'
                            AND m.type IN ({",".join("?" * len(TYPES))})""", TYPES).fetchall()
    groups: dict = {}
    for r in rows:
        groups.setdefault(r[2:6], []).append(r)
    done, out = _proposed(), []
    for g in groups.values():
        # shortcut: all pairs in a group (O(n^2)); fine for a few hundred notes per scope
        for i, a in enumerate(g):
            for b in g[i + 1:]:
                if frozenset((a[1], b[1])) in done:
                    continue
                if model is not None and a[7] and b[7]:
                    np = embed._np()
                    sim = float(np.frombuffer(a[7], np.float32) @ np.frombuffer(b[7], np.float32))
                else:
                    sim = _jaccard(a[6], b[6])
                if sim >= c["similarity"]:
                    out.append((sim, a[0], b[0]))
    return sorted(out, reverse=True)[: c["max_pairs"]]


def merge(cfg, path_a, path_b) -> dict | None:
    """One model call; the merged note is written as pending. None if the answer is unusable."""
    a, b = store.read(path_a), store.read(path_b)
    profile = a["profile"] or "default"
    d = lessons.first_json(lessons.chat(cfg, profile, [
        {"role": "system", "content": PROMPT},
        {"role": "user", "content": f"NOTE 1:\n{a['body']}\n\nNOTE 2:\n{b['body']}"}], max_tokens=3000), dict)
    text = d.get("text") if isinstance(d, dict) else None
    if not isinstance(text, str) or not text.strip():
        return None
    # a merge must not invent commands or files: same hard rule as lessons
    text = lessons.ground(text.strip()[:2000], a["body"] + "\n" + b["body"])
    if not text:
        return None
    return store.write(text, a["type"], a["scope"], profile, a["project"], status="pending",
                       importance=max(a["importance"], b["importance"]),
                       tags=sorted(set(a["tags"]) | set(b["tags"]) | {"merge"}),
                       source=f"merge:{a['id']},{b['id']}", created_by=f"{profile}@consolidate")


def run(db, cfg) -> list[dict]:
    """Propose merges for the most similar pairs. Raises OSError if the model is unreachable."""
    out = []
    for _, pa, pb in pairs(db, cfg):
        m = merge(cfg, pa, pb)
        if m:
            out.append(m)
    return out
