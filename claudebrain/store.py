"""Memory files: one immutable Markdown file per memory. Files are the source of truth."""
import re
import json
from pathlib import Path

from . import config
from .project import sanitize
from .util import atomic_write, ulid

TYPES = {"episode": "episodic", "fact": "semantic", "procedure": "procedural",
         "preference": "preferences", "lesson": "lessons",
         "brief": "brief", "handoff": "handoff", "plan": "plan",  # per profile + project, latest one wins
         "task": "tasks", "fix": "fixes"}
SCOPES = ("profile/local", "shared/local", "profile/global", "shared/global")
DESKTOP = "desktop"  # Claude Desktop chat: its own memory folder, never mixed into SCOPES
STATUSES = ("pending", "approved", "rejected")
FIELDS = ("id", "type", "status", "scope", "profile", "project", "importance", "tags",
          "source", "supersedes", "created_by")


def scope_dir(scope: str, profile: str, project: str) -> Path:
    if scope == DESKTOP:
        return config.home() / DESKTOP
    if scope not in SCOPES:
        raise ValueError(f"bad scope {scope!r}")
    if scope.endswith("/local") and not project:
        raise ValueError("a local scope needs a project")
    h = config.home()
    base = h / "profiles" / sanitize(profile) if scope.startswith("profile") else h / "shared"
    return base / "global" if scope.endswith("/global") else base / "local" / project


def write(body: str, type: str, scope: str, profile: str, project: str, status: str = "approved",
          importance: float = 0.5, tags=(), source=None, supersedes=None, created_by: str = "",
          origin: str | None = None) -> dict:
    """origin: the project a global memory came from (default: `project`), kept as tag from:<key>."""
    if type not in TYPES:
        raise ValueError(f"bad type {type!r}")
    if status not in STATUSES:
        raise ValueError(f"bad status {status!r}")
    body = body.strip()
    if not body:
        raise ValueError("empty memory")
    tags = [str(t) for t in tags]
    origin = project if origin is None else origin
    if scope.endswith("/global") and origin and not any(t.startswith("from:") for t in tags):
        tags.append(f"from:{origin}")
    meta = {"id": ulid(), "type": type, "status": status, "scope": scope,
            "profile": sanitize(profile) if scope.startswith("profile") else "",
            "project": project if scope.endswith("/local") else "",
            "importance": max(0.0, min(1.0, float(importance))), "tags": tags,
            "source": source, "supersedes": supersedes, "created_by": created_by}
    path = scope_dir(scope, profile, project) / TYPES[type] / f"{meta['id']}.md"
    head = "\n".join(f"{k}: {json.dumps(meta[k])}" for k in FIELDS)
    atomic_write(path, f"---\n{head}\n---\n{body}\n".encode())
    return meta | {"path": path, "body": body}


def read(path) -> dict:
    """Raises ValueError/KeyError on a malformed file."""
    _, head, body = Path(path).read_text(encoding="utf-8").split("---\n", 2)
    meta = {}
    for line in head.splitlines():
        k, _, v = line.partition(": ")
        meta[k] = json.loads(v)
    missing = set(FIELDS) - meta.keys()
    if missing:
        raise KeyError(f"missing fields {missing}")
    return meta | {"path": Path(path), "body": body.strip()}


def tombstone(path) -> None:
    atomic_write(Path(path).with_suffix(".deleted"), b"")


def is_dead(path) -> bool:
    return Path(path).with_suffix(".deleted").exists()


def revise(mem: dict, profile: str, project: str, **changes) -> dict:
    """Memories never change in place: write a new version, tombstone the old one."""
    fields = {k: mem[k] for k in ("type", "scope", "status", "importance", "tags", "source", "created_by")}
    fields |= changes
    body = fields.pop("body", mem["body"])
    new = write(body, profile=mem["profile"] or profile, project=mem["project"] or project,
                supersedes=mem["id"], origin=mem["project"], **fields)
    tombstone(mem["path"])
    from . import recall  # late: recall imports store
    recall.carry(mem["id"], new["id"])  # usage stats follow the memory to its new version
    src = new.get("source")
    if new["status"] == "approved" and isinstance(src, str) and src.startswith("merge:"):
        ids = set(src[6:].split(","))  # an approved merge replaces the notes it was made from
        for f in iter_files():
            if f.stem in ids:
                tombstone(f)
    return new


def live(type: str, scope: str, profile: str, project: str):
    """Live memories of a type in one scope, newest first (ULID names sort by time)."""
    d = scope_dir(scope, profile, project) / TYPES[type]
    for f in sorted(d.glob("*.md"), reverse=True) if d.is_dir() else []:
        if not is_dead(f):
            try:
                yield read(f)
            except (ValueError, KeyError):
                continue


def norm(text: str) -> str:
    return " ".join(re.findall(r"\w+", text.lower()))


def known(profile: str, project: str) -> set:
    """Normalized bodies of every memory the user has seen (approved, pending or rejected), all scopes."""
    return {norm(m["body"]) for t in ("fact", "lesson", "procedure", "preference", "fix") for sc in SCOPES
            if project or sc.endswith("/global") for m in live(t, sc, profile, project)}


def latest(type: str, profile: str, project: str) -> dict | None:
    """Newest live memory of a type for a profile + project."""
    return next(live(type, "profile/local", profile, project), None)


def open_tasks(project: str) -> list[dict]:
    """The project's task board (shared by every model), oldest first."""
    return [] if not project else [t for t in reversed(list(live("task", "shared/local", "", project)))
                                   if "done" not in t["tags"]]


def iter_files():
    h = config.home()
    for root in (h / "profiles", h / "shared", h / DESKTOP):
        if root.is_dir():
            yield from root.rglob("*.md")
