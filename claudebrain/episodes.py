"""Episodes: what happened in a session, collected from plugin events, saved when closed."""
import datetime
import json
import re
import threading
import time

from . import config, history, store
from .util import atomic_write

MAX_EVENTS = 200
MAX_MSG = 20_000         # chars per archived message
MAX_TRANSCRIPT = 5_000   # messages per archived session
# shortcut: the open session file is rewritten on every call; fine up to a few MB, split it if sessions get huge


class Episodes:
    """Open sessions live in run/sessions/*.json so a daemon restart loses nothing."""

    def __init__(self):
        self.dir = config.home() / "run" / "sessions"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()

    def _path(self, session):
        return self.dir / f"{store.sanitize(session)}.json"

    def _load(self, session):
        p = self._path(session)
        return json.loads(p.read_text()) if p.exists() else None

    def _save(self, s):
        atomic_write(self._path(s["session"]), json.dumps(s).encode())

    def turn(self, session, profile, project, query, transcript_from=None, transcript=None):
        with self.lock:
            s = self._load(session) or {"session": session, "profile": profile, "project": project,
                                        "started": time.time(), "queries": [], "events": [], "transcript": []}
            if query and (not s["queries"] or s["queries"][-1] != query):
                s["queries"] = (s["queries"] + [query[:2000]])[-20:]
            if transcript:
                # plugin sends only messages it hasn't sent; from = its count so far, or None for a plugin
                # process that hasn't sent anything yet (new process resuming a session: append)
                old = s.setdefault("transcript", [])
                n = len(old) if transcript_from is None else max(0, min(int(transcript_from), len(old)))
                s["transcript"] = (old[:n] + [{"role": str(m.get("role", "?"))[:20],
                                               "text": str(m.get("text", ""))[:MAX_MSG]}
                                              for m in transcript if isinstance(m, dict)])[-MAX_TRANSCRIPT:]
            s["profile"], s["last"] = profile, time.time()
            self._save(s)

    def event(self, session, tool, args, ok, error="") -> dict | None:
        with self.lock:
            s = self._load(session)
            if not s:
                return None
            if len(s["events"]) < MAX_EVENTS:
                s["events"].append({"tool": str(tool)[:80], "args": str(args)[:500], "ok": bool(ok),
                                    "error": str(error or "")[:500]})
            s["last"] = time.time()
            self._save(s)
            return s

    def update(self, session, **kv) -> None:
        """Extra per-session state (files already noted, last failure, ...)."""
        with self.lock:
            s = self._load(session)
            if s:
                s.update(kv)
                self._save(s)

    def open_sessions(self):
        # oldest first, so the newest session's handoff is written last and wins
        return sorted((json.loads(p.read_text()) for p in self.dir.glob("*.json")), key=lambda s: s.get("last", 0))

    def close(self, session) -> dict | None:
        """Write the episode memory and queue it for lesson extraction."""
        with self.lock:
            s = self._load(session)
            self._path(session).unlink(missing_ok=True)
        if not s or not (s["queries"] or s.get("transcript")):
            return None
        hist = history.write(s) if s.get("transcript") else None
        if not s["events"] and not any(m.get("role") == "assistant" for m in s.get("transcript") or []):
            return None  # nothing happened (failed or aborted call): keep the archive, not a new handoff
        if s["project"]:
            write_handoff(s)
        if not s["queries"]:
            queue_add({"episode": None, "history": str(hist)})
            return None
        errors = [e for e in s["events"] if not e["ok"]]
        lines = ["# Request", s["queries"][0]]
        if s["queries"][1:]:
            lines += ["", "# Follow-ups", *(f"- {q}" for q in s["queries"][1:])]
        lines += ["", f"# Tools ({len(s['events'])} calls, {len(errors)} errors)"]
        lines += [f"- {'ok ' if e['ok'] else 'ERR'} {e['tool']} {e['args'][:200]}"
                  + (f"\n  error: {e['error']}" if e["error"] else "") for e in s["events"]]
        scope = "profile/local" if s["project"] else "profile/global"
        mem = store.write("\n".join(lines), "episode", scope, s["profile"], s["project"],
                          importance=0.3 + 0.1 * min(len(errors), 5), created_by=f"{s['profile']}@episode")
        queue_add({"episode": str(mem["path"]), "history": str(hist) if hist else None})
        return mem


def _files_touched(events) -> list[str]:
    files = []
    for e in events:
        for k in ("path", "filePath", "file"):
            m = re.search(rf'"{k}"\s*:\s*"([^"]+)"', e["args"])
            if m and m.group(1) not in files:
                files.append(m.group(1))
    return files[:30]


_CHECK = re.compile(r"\b(test|tests|pytest|unittest|jest|vitest|mocha|cargo (?:test|check|clippy)|go (?:test|vet)|"
                    r"make (?:test|check)|lint|ruff|flake8|mypy|tsc|eslint|doctor|check)\b")


def _checks(events) -> list[str]:
    """The last result of each test / check command, e.g. "`python -m unittest` passed"."""
    last = {}
    for e in events:
        m = re.search(r'"command"\s*:\s*"((?:[^"\\]|\\.)*)"', e["args"])
        cmd = m.group(1)[:120] if m else ""
        if e["tool"].lower() == "bash" and cmd and _CHECK.search(cmd):
            last[cmd] = "passed" if e["ok"] else "FAILED"
    return [f"`{c}` {r}" for c, r in list(last.items())[-5:]]


def write_handoff(s: dict) -> dict:
    """Mechanical 'last time' note, written the moment a session closes (needs no model).
    The model replaces it later with a better summary (lessons.review)."""
    started = datetime.datetime.fromtimestamp(s["started"])
    mins = int((s.get("last", s["started"]) - s["started"]) / 60)
    errors = [e for e in s["events"] if not e["ok"]]
    last_reply = next((m["text"] for m in reversed(s.get("transcript") or []) if m["role"] == "assistant"), "")
    lines = [f"Last session: {started:%Y-%m-%d %H:%M} ({mins} min)"]
    if s["queries"]:
        lines.append(f"Goal: {s['queries'][0][:500]}")
        lines += [f"Then: {q[:300]}" for q in s["queries"][1:][-5:]]
    files = _files_touched(s["events"])
    if files:
        lines.append("Done (files changed): " + ", ".join(files))
    checks = _checks(s["events"])
    lines.append("Verified: " + ("; ".join(checks) if checks else "no test or check ran"))
    if errors:
        lines.append(f"Not done / failing: {len(errors)} error(s) (last: {errors[-1]['tool']} {errors[-1]['error'][:200]})")
    if last_reply:
        lines.append(f"Last reply: {last_reply[:800]}")
    return store.write("\n".join(lines), "handoff", "profile/local", s["profile"], s["project"],
                       created_by=f"{s['profile']}@auto")


def _queue_path():
    return config.home() / "run" / "lesson-queue.json"


def queue() -> list:
    p = _queue_path()
    return json.loads(p.read_text()) if p.exists() else []


def queue_add(item: dict):
    atomic_write(_queue_path(), json.dumps(queue() + [item]).encode())


def queue_pop(item):
    atomic_write(_queue_path(), json.dumps([q for q in queue() if q != item]).encode())
