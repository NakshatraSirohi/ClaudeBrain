"""Daemon: local HTTP API for the Claude Code hooks + an MCP endpoint for Claude's memory tools.

Listens on 127.0.0.1 only and requires a bearer token (~/.claudebrain/run/token).
"""
import datetime
import json
import os
import random
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import cache, care, checkpoints, config, consolidate, embed, episodes, history, lessons, project, prompts, recall, store, sync
from .util import atomic_write, tokens

MCP_TOOLS = [
    {"name": "recall",
     "description": "Search your long-term memory (facts, procedures, lessons) for this user and project.",
     "inputSchema": {"type": "object", "additionalProperties": False,
                     "properties": {"query": {"type": "string"},
                                    "id": {"type": "string", "description": "a memory id (or its last 6 characters): its full text"},
                                    "scope": {"type": "string", "enum": list(store.SCOPES)}}}},
    {"name": "remember",
     "description": ("Save something worth remembering in future tasks. It stays pending until the user approves it. "
                     "Scope: shared/local = project fact, shared/global = fact about the user, "
                     "profile/* = about your own habits."),
     "inputSchema": {"type": "object", "additionalProperties": False, "required": ["text"],
                     "properties": {"text": {"type": "string"},
                                    "type": {"type": "string", "enum": ["fact", "procedure", "preference", "lesson"]},
                                    "scope": {"type": "string", "enum": list(store.SCOPES)},
                                    "expires": {"type": "string", "description": (
                                        "Only for facts that will stop being true (a running process, an open "
                                        "branch): when to send it back to review, e.g. 14d or YYYY-MM-DD.")}}}},
    {"name": "search_history",
     "description": ("Search the full archive of your past sessions on this project (what was said, done and "
                     "decided). Use it when the brief or last-session note mentions something you need details on."),
     "inputSchema": {"type": "object", "additionalProperties": False, "required": ["query"],
                     "properties": {"query": {"type": "string"}}}},
    {"name": "read_session",
     "description": "Read a past session from the archive, in pages. Get session ids from search_history.",
     "inputSchema": {"type": "object", "additionalProperties": False, "required": ["session_id"],
                     "properties": {"session_id": {"type": "string"}, "offset": {"type": "integer", "minimum": 0}}}},
    {"name": "memory_feedback",
     "description": ("Tell memory that a recalled memory (by the id shown next to it) was useful, wrong or "
                     "outdated. Wrong ones are ranked down; outdated ones (and ones marked wrong several times) "
                     "go back to the user's review. Nothing is deleted."),
     "inputSchema": {"type": "object", "additionalProperties": False, "required": ["id", "verdict"],
                     "properties": {"id": {"type": "string"},
                                    "verdict": {"type": "string", "enum": ["useful", "wrong", "outdated"]}}}},
    {"name": "task_add",
     "description": "Add an item to this project's task board (it lasts across sessions and models).",
     "inputSchema": {"type": "object", "additionalProperties": False, "required": ["text"],
                     "properties": {"text": {"type": "string"}}}},
    {"name": "task_done",
     "description": "Check off a task-board item by the id shown next to it.",
     "inputSchema": {"type": "object", "additionalProperties": False, "required": ["id"],
                     "properties": {"id": {"type": "string"}}}},
    {"name": "task_list",
     "description": "Show this project's open tasks.",
     "inputSchema": {"type": "object", "additionalProperties": False, "properties": {}}},
]

WORD = re.compile(r"[a-z0-9_./-]{6,}")


# a prompt that corrects the assistant: counted per session to compare with and without memory
CORRECTION = re.compile(r"^\s*(no\b|nope|wrong|that'?s (?:not|wrong)|not what i|i (?:said|meant|asked)|actually\b|"
                        r"undo|revert|you (?:forgot|missed|broke|didn'?t))", re.I)


def words(text: str) -> set:
    return set(WORD.findall(text.lower()))


def token() -> str:
    p = config.home() / "run" / "token"
    if not p.exists():
        atomic_write(p, secrets.token_urlsafe(32).encode())  # mkstemp makes it 0600
    return p.read_text().strip()


def log(kind: str, **data) -> None:
    p = config.home() / "logs" / f"{datetime.date.today().isoformat()}.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a", encoding="utf-8") as f:
        f.write(json.dumps({"t": time.time(), "kind": kind, **data}) + "\n")


def notify(title: str, body: str) -> None:
    """Best-effort desktop notification; the activity indicator works without it."""
    if not config.load()["daemon"].get("notify", True):
        return
    try:
        if os.name == "nt":
            ps = ("[reflection.assembly]::loadwithpartialname('System.Windows.Forms')|Out-Null;"
                  "$n=New-Object System.Windows.Forms.NotifyIcon;$n.Icon=[System.Drawing.SystemIcons]::Information;"
                  "$n.Visible=$true;$n.ShowBalloonTip(8000,$env:T,$env:B,'Info');Start-Sleep 9;$n.Dispose()")
            subprocess.Popen(["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps],
                             env={**os.environ, "T": title, "B": body}, creationflags=0x08000000)
        elif sys.platform == "darwin":  # title and body as arguments, never inside the script text
            subprocess.Popen(["osascript", "-e", "on run argv", "-e",
                              "display notification (item 2 of argv) with title (item 1 of argv)", "-e", "end run",
                              title, body])
        elif shutil.which("notify-send"):
            subprocess.Popen(["notify-send", "-a", "claudebrain", title, body])
    except OSError:
        pass


def client(path: str, body: dict | None = None, timeout: float = 10):
    """Call the running daemon (used by the CLI). Raises OSError if it isn't running."""
    port = config.load()["daemon"]["port"]
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}",
                                 data=None if body is None else json.dumps(body).encode(),
                                 headers={"Authorization": f"Bearer {token()}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


class Brain:
    def __init__(self):
        self.cfg = config.load()
        self.db = cache.connect()
        self.dblock = threading.Lock()
        self.eps = episodes.Episodes()
        self.stop = threading.Event()
        self.last_activity = time.time()
        self.frozen: dict = {}                # session -> memory block, fixed for prompt caching
        self.agent: dict = {}                 # session -> profile the block was built for
        self.pending: dict = {}               # session -> corrected block not yet delivered
        self.shown: dict = {}                 # session -> {memory id: its words}, for usage ranking
        self.warning = ""                     # e.g. the `claude` CLI is unreachable
        self.tasks: dict = {}                 # running background work: name -> {detail, since}
        self.tasklock = threading.Lock()
        self.joblock = threading.Lock()       # one background `claude -p` job at a time
        self.last_sync: dict = {}
        self.code = care.code_version()       # code on disk at start: a change means restart (feature: self-restart)
        self.last_sweep = 0.0
        self.last_session = ""
        self.arm: dict = {}                   # session -> "on" / "off" (A/B: off = no memory this session)
        self.jit_cache = (None, [])
        cur = config.home() / "run" / "current.json"
        self.current = json.loads(cur.read_text()) if cur.exists() else {"profile": "default", "project": "", "cwd": ""}
        checkpoints.prune()
        embed.get(self.cfg)  # start loading the embedding model (if fastembed is installed)
        mark = config.home() / "run" / "restart.json"
        try:  # a restart for new code (code_changed): the sessions are still running, keep them
            keep = time.time() - json.loads(mark.read_text())["at"] < 3600
        except (OSError, ValueError, KeyError, TypeError):
            keep = False
        mark.unlink(missing_ok=True)
        for s in [] if keep else self.eps.open_sessions():  # left over from a previous run (crash, reboot)
            self.eps.close(s["session"])

    # ---- plugin API ----
    def context(self, d: dict) -> dict:
        self.last_activity = time.time()
        model = str(d.get("model") or "").split("[")[0]  # Claude Code: "claude-x[1m]"
        if model:
            self.cfg["lessons"]["last_model"] = model
        self.cfg["agents"] = config.load()["agents"]  # `claudebrain agents` takes effect without a restart
        prof = config.profile_for(self.cfg, model)
        if not model:  # no reply yet: `claude --model` hint, else the agent last seen
            hint = str(d.get("model_hint") or "")
            prof = config.profile_for(self.cfg, hint) if hint else self.current.get("profile") or prof
        cwd = d.get("cwd") or self.current.get("cwd")  # never the daemon's own folder
        if not cwd:
            raise ValueError("cwd is required")
        proj = project.resolve(cwd)
        self.current = {"profile": prof, "project": proj["key"], "cwd": str(proj["root"])}
        atomic_write(config.home() / "run" / "current.json", json.dumps(self.current).encode())

        session, query = str(d.get("session") or "default"), str(d.get("query") or "")
        self.last_session = session
        if d.get("recall") == "delta" and query:
            recall.log_session(session, add={"prompts": 1, "corrections": int(bool(CORRECTION.search(query)))})
        for s in self.eps.open_sessions():  # a new session in this project ends older idle ones
            if s["session"] != session and s["project"] == proj["key"] and time.time() - s.get("last", 0) > 300:
                self.eps.close(s["session"])
        if d.get("record", True):  # On/Off: recording can be paused while memory still flows
            self.eps.turn(session, prof, proj["key"], query, d.get("transcript_from"), d.get("transcript"))
        res = {"text": "", "profile": prof, "project": proj["key"], "copy_of": proj["copy_of"]}
        mode = d.get("recall")
        if session in self.frozen and self.agent.get(session) != prof:
            # the agent guessed at session start was wrong: rebuild the block for the real one, deliver it once
            with self.dblock:
                cache.refresh(self.db)
                text, ids = recall.build(self.db, self.cfg, prof, proj["key"], query)
            self.frozen[session], self.agent[session], self.shown[session] = text, prof, {}
            self._show(session, text, ids)
            self.pending[session] = (f"(Memory for agent {prof}; it replaces the earlier memory block.)\n{text}" if text
                                     else f"(Memory for agent {prof}: nothing yet; ignore the earlier memory block.)")
        swap = self.pending.pop(session, "") if mode == "delta" or d.get("inject") else ""
        if mode is False:  # transcript update only (the model's reply)
            self._used(session, d.get("transcript") or [])
            if d.get("plan") and proj["key"]:
                self._save_plan(str(d["plan"]), prof, proj["key"])
            return res | {"text": swap}
        with self.dblock:
            first = session not in self.frozen
            if first:  # build once per session: same bytes every call = Claude prompt cache hit
                cache.refresh(self.db)
                text, ids = recall.build(self.db, self.cfg, prof, proj["key"], query)
                ms = self.cfg.get("measure", {})
                off = ms.get("ab_enabled") and random.random() < ms.get("ab_off", 1) / max(2, ms.get("ab_of", 5))
                self.arm[session] = "off" if off else "on"
                if off:  # A/B: this session runs without memory, to compare
                    text, ids = "", []
                recall.log_session(session, arm=self.arm[session], tokens=tokens(text), project=proj["key"])
                self.frozen[session], self.agent[session] = text, prof
                self._show(session, text, ids)
            if mode == "delta":  # a new user message: only memories the block doesn't have
                if first or not query or self.arm.get(session) == "off":
                    return res | {"text": swap}
                cache.refresh(self.db)
                text, ids = recall.delta(self.db, self.cfg, prof, proj["key"], query, self.shown[session])
                self._show(session, text, ids)
                return res | {"text": "\n\n".join(x for x in (swap, text) if x)}
        return res | {"text": self.frozen[session]}

    def _show(self, session, text, ids) -> None:
        sh = self.shown.setdefault(session, {})
        for i in ids:
            ln = next((x for x in text.splitlines() if f"id {i[-6:]}]" in x), "")
            sh[i] = words(ln.split("] ", 1)[-1])
        if ids:
            recall.bump(ids, "shown")
            recall.log_session(session, add={"shown": len(ids)})

    def _used(self, session, transcript) -> None:
        """A memory counts as used when the reply repeats enough of its distinctive words."""
        reply = words(" ".join(m.get("text", "") for m in transcript if m.get("role") in ("assistant", "tool")))
        sh = self.shown.get(session, {})
        used = [i for i, w in sh.items() if w and len(w & reply) >= min(3, max(1, len(w) // 2))]
        for i in used:
            sh[i] = set()  # count once per session
        if used:
            recall.bump(used, "used")
            recall.log_session(session, add={"used": len(used)})

    def _save_plan(self, text, prof, key) -> None:
        old = store.latest("plan", prof, key)
        if len(text.strip()) > 80 and (not old or old["body"] != text.strip()):
            store.write(text, "plan", "profile/local", prof, key, created_by=f"{prof}@plan")

    def checkpoint(self, d: dict) -> dict:
        """Before an edit/write/patch/bash call: copy what it may change (undo without git)."""
        self.last_activity = time.time()
        a = d.get("args") if isinstance(d.get("args"), dict) else {}
        return checkpoints.before(str(d.get("session") or "default"), str(d.get("call") or ""), str(d.get("tool") or ""),
                                  a, str(d.get("cwd") or ""), self.current.get("project", ""))

    def pretool(self, d: dict) -> dict:
        """Before any tool call: undo copy for edits, then just-in-time rules about the file or command it touches.
        Only ever adds a note; never blocks or changes the call."""
        res = {"ok": True, "text": ""}
        if d.get("edit"):
            res |= self.checkpoint(d) or {}
        jc = self.cfg.get("jit", {})
        session = str(d.get("session") or "default")
        a = d.get("args") if isinstance(d.get("args"), dict) else {}
        target = " ".join(str(a[k]) for k in ("file_path", "path", "notebook_path", "command", "pattern", "url")
                          if isinstance(a.get(k), str))
        if not jc.get("enabled") or not d.get("jit", True) or not target.strip() or self.arm.get(session) == "off":
            return res
        s = next((x for x in self.eps.open_sessions() if x["session"] == session), {})
        seen = set(s.get("noted") or [])
        with self.dblock:
            cache.refresh(self.db)
            sig = self.db.execute("SELECT COUNT(*), MAX(mtime) FROM mem WHERE dead=0").fetchone()
            if self.jit_cache[0] != sig:
                self.jit_cache = (sig, recall.jit_index(self.db))
        hits = recall.jit_match(self.jit_cache[1], target, self.current.get("project", ""), skip=seen,
                                limit=jc.get("max_per_call", 2))
        if hits:
            if s:
                self.eps.update(session, noted=list(seen | {i for i, _ in hits}))
            recall.bump([i for i, _ in hits], "shown")
            recall.log_session(session, add={"shown": len(hits)})
            res["text"] = "[claudebrain] Before this call, from memory:\n" + "\n".join(ln[:600] for _, ln in hits)
        return res

    def event(self, d: dict) -> dict:
        """Log a tool call; answer with notes for the model: known fixes, notes about the file touched."""
        self.last_activity = time.time()
        session, ok = str(d.get("session") or "default"), bool(d.get("ok", True))
        if d.get("call"):
            checkpoints.after(session, str(d["call"]))
        rec, fixes = d.get("record", True), d.get("fixes", True)
        s = self.eps.event(session, d.get("tool", "?"), d.get("args", ""), ok, d.get("error", "")) if rec else None
        if not ok and rec:
            recall.log_session(session, add={"errors": 1})
        if (rec and not s) or not (fixes or rec):
            return {"ok": True, "hint": ""}
        s = s or {"project": self.current.get("project", ""), "profile": self.current.get("profile", "default")}
        try:
            a = json.loads(d.get("args") or "{}")
        except ValueError:
            a = {}
        a = a if isinstance(a, dict) else {}
        cmd, key, hint = str(a.get("command") or ""), s["project"], []
        with self.dblock:
            cache.refresh(self.db)
            if cmd and not ok:
                rows = recall.fixes(self.db, key, cmd, str(d.get("error", ""))) if fixes else []
                hint += [f"- {' '.join(b.split())[:600]}" for _, _, _, b in rows]
                hint = ["Known fixes for a similar error (from memory):", *hint] if hint else []
                if rec:
                    self.eps.update(session, last_fail={"cmd": cmd[:300], "error": str(d.get("error", ""))[:300]})
            elif cmd and s.get("last_fail"):
                f = s["last_fail"]
                if f["cmd"].split()[:1] == cmd.split()[:1] and f["cmd"] != cmd:
                    store.write(f"Command `{f['cmd']}` failed with: {f['error']}\nFix that worked: `{cmd[:300]}`",
                                "fix", "shared/local" if key else "shared/global", s["profile"], key,
                                importance=0.5, created_by=f"{s['profile']}@auto")
                    self.eps.update(session, last_fail=None)
            path = next((str(a[k]) for k in ("filePath", "path", "file") if isinstance(a.get(k), str)), "")
            seen = s.get("noted") or []
            if path and key and fixes and rec:
                rows = recall.file_notes(self.db, key, path, skip=seen)
                if rows:
                    hint += [f"Notes from memory about {path.rsplit('/', 1)[-1]}:",
                             *(recall.line(i, t, sc, b)[:600] for i, t, sc, b in rows)]
                    self.eps.update(session, noted=seen + [r[0] for r in rows])
                    recall.bump([r[0] for r in rows], "shown")
        return {"ok": True, "hint": "\n".join(hint)}

    def end(self, d: dict) -> dict:
        target = d.get("session") or "*"
        closed = [s["session"] for s in self.eps.open_sessions()
                  if s["session"] == target or (target == "*" and s["project"] == self.current["project"])]
        for s in closed:  # close() returns None for a chat-only session it still queued: count sessions, not episodes
            self.eps.close(s)
        return {"closed": len(closed)}

    # ---- activity indicator ----
    def _begin(self, name: str, detail: str, model: bool = False) -> None:
        with self.tasklock:
            self.tasks[name] = {"detail": detail, "since": time.time(), "model": model}
        self._publish()
        if model:
            notify("claudebrain: asking Claude", detail)

    def _end(self, name: str, note: str = "") -> None:
        with self.tasklock:
            t = self.tasks.pop(name, None)
        self._publish()
        if t and t["model"]:
            notify("claudebrain: background work finished", note or "Nothing left in the queue.")

    def activity(self, d: dict | None = None) -> dict:
        with self.tasklock:
            tasks = {k: dict(v) for k, v in self.tasks.items()}
        q = len(episodes.queue())
        return {"warning": self.warning, "busy": bool(tasks), "model_busy": any(t["model"] for t in tasks.values()), "tasks": tasks,
                "queue": q, "open_sessions": len(self.eps.open_sessions()), "last_sync": self.last_sync}

    def _publish(self) -> None:
        """run/activity.json mirrors the indicator, for status bars and scripts."""
        try:
            atomic_write(config.home() / "run" / "activity.json", json.dumps(self.activity()).encode())
        except OSError:
            pass

    # ---- background work, also callable on demand ----
    def sync_now(self, d: dict | None = None) -> dict:
        self._begin("sync", "syncing with the pendrive")
        try:
            res = sync.sync(self.cfg)
        finally:
            self._end("sync")
        self.last_sync = res | {"at": time.time()}
        log("sync", **res)
        return res

    def process(self, d: dict | None = None) -> dict:
        """Run every queued model job now (session summaries, brief, lessons), without waiting for idle."""
        d = d or {}
        if not d.get("wait"):
            threading.Thread(target=self.process, args=({"wait": True},), daemon=True).start()
            return {"started": True, "queue": len(episodes.queue())}
        if not lessons.healthy(self.cfg):
            # shown by `claudebrain watch`: a background flush has no other way to report it
            self.warning = "model unreachable: the `claude` CLI is missing or not logged in"
            return {"error": "model unreachable (check `claude` is installed and logged in)", "queue": len(episodes.queue())}
        if self.warning.startswith("model unreachable"):
            self.warning = ""
        done = 0
        while episodes.queue():
            r = self._lesson_step()
            if r is None:  # busy elsewhere or `claude -p` failed
                break
            done += 1
        return {"processed": done, "queue": len(episodes.queue())}

    def flush(self, d: dict | None = None) -> dict:
        """Close every open session, run all model jobs, sync. Use before shutting down."""
        d = d or {}
        if not d.get("wait"):
            threading.Thread(target=self.flush, args=({"wait": True},), daemon=True).start()
            return {"started": True}
        sessions = self.eps.open_sessions()
        for x in sessions:
            self.eps.close(x["session"])
        closed = len(sessions)
        res = {"closed_sessions": closed} | self.process({"wait": True})
        res["sync"] = self.sync_now()
        return res

    def status(self) -> dict:
        with self.dblock:
            cache.refresh(self.db)
            counts = self.db.execute("SELECT scope, status, COUNT(*) FROM mem WHERE dead=0 GROUP BY 1, 2").fetchall()
        return {"pid": os.getpid(), "current": self.current, "open_sessions": len(self.eps.open_sessions()),
                "lesson_queue": len(episodes.queue()), "memories": [list(c) for c in counts], "warning": self.warning}

    # ---- MCP (streamable HTTP, JSON responses only) ----
    def mcp(self, req: dict, glob: bool = False) -> dict | None:
        rid, method = req.get("id"), req.get("method")
        if rid is None:
            return None  # notification
        if method == "initialize":
            res = {"protocolVersion": (req.get("params") or {}).get("protocolVersion", "2025-06-18"),
                   "capabilities": {"tools": {}}, "serverInfo": {"name": "claudebrain", "version": "0.1.0"}}
        elif method == "ping":
            res = {}
        elif method == "tools/list":
            res = {"tools": MCP_TOOLS}
        elif method == "tools/call":
            p = req.get("params") or {}
            try:
                res = {"content": [{"type": "text", "text": self._tool(p.get("name"), p.get("arguments") or {}, glob)}]}
            except (ValueError, KeyError, TypeError, AttributeError) as e:  # bad arguments from the model
                msg = f"missing argument {e}" if isinstance(e, KeyError) else str(e)
                res = {"content": [{"type": "text", "text": f"error: {msg}"}], "isError": True}
        else:
            return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"unknown method {method}"}}
        return {"jsonrpc": "2.0", "id": rid, "result": res}

    def _tool(self, name, a: dict, glob: bool = False) -> str:
        # shortcut: tools act on the profile/project of the latest plugin call; fine for one user at a time
        prof, proj = self.current["profile"], self.current["project"]
        cfg = config.load()  # On/Off and Desktop switches take effect without a restart
        if not config.active(cfg, "tools", None if glob else proj):
            return "ClaudeBrain is paused (turned off, or off for this project). Nothing was read or saved."
        if glob:  # /mcp/global: Claude Desktop chat, with its own memory (~/.claudebrain/desktop)
            return self._desktop_tool(name, a, cfg)
        if name == "recall" and a.get("id"):
            mid = str(a["id"]).upper()
            with self.dblock:
                cache.refresh(self.db)
                row = [r for r in self.db.execute("SELECT id, path FROM mem WHERE dead=0 AND status='approved'")
                       if r[0].endswith(mid)]
            if len(row) != 1:
                raise ValueError(f"no single approved memory with id {a['id']}")
            m = store.read(row[0][1])
            recall.bump([m["id"]], "used")
            return f"[{m['type']} · {m['scope']} · id {m['id'][-6:]}]\n{m['body']}"
        if name == "recall":
            if not str(a.get("query") or "").strip():
                raise ValueError("give a query or an id")
            scopes = [a["scope"]] if a.get("scope") in store.SCOPES else store.SCOPES
            with self.dblock:
                cache.refresh(self.db)
                return recall.build(self.db, self.cfg, prof, proj, str(a["query"]), scopes, auto=False)[0] \
                    or "No matching memories."
        if name == "remember":
            scope = a.get("scope") if a.get("scope") in store.SCOPES else "shared/local"
            if scope.endswith("/local") and not proj:
                scope = scope.replace("/local", "/global")
            if store.norm(str(a["text"])) in store.known(prof, proj):
                return "Already in memory; nothing saved."
            kind = a.get("type") if a.get("type") in ("fact", "procedure", "preference", "lesson") else "fact"
            exp = care.expiry(a.get("expires"))
            text = str(a["text"])[:2000]
            tags = care.with_expiry(care.source_tags(text, proj) if self.cfg["review"].get("track_sources") else [], exp)
            m = store.write(text, kind, scope, prof, proj, status="pending", tags=tags, created_by=f"{prof}@model")
            with self.dblock:
                cache.refresh(self.db)
                clash = care.contradictions(self.db, self.cfg, m["id"], text)
            note = "".join(f"\nIt may contradict approved memory {i[-6:]} ({why}): {' '.join(b.split())[:200]}"
                           for i, b, why in clash)
            return f"Saved as pending ({m['id']}); the user will review it." + note
        if name == "search_history":
            with self.dblock:
                cache.refresh(self.db)
                return history.search(self.db, prof, proj, str(a["query"]))
        if name == "memory_feedback":
            mid = str(a["id"]).upper()
            with self.dblock:
                cache.refresh(self.db)
                hits = [i for (i,) in self.db.execute("SELECT id FROM mem WHERE dead=0") if i.endswith(mid)]
            if len(hits) != 1:
                raise ValueError(f"no single memory with id {a['id']}")
            verdict = a["verdict"] if a["verdict"] in ("useful", "outdated") else "wrong"
            recall.bump(hits, verdict)
            if verdict != "useful" and self.last_session:
                recall.log_session(self.last_session, add={"wrong": 1})
            wrong = recall.load_stats().get(hits[0], {}).get("wrong", 0)
            if verdict == "outdated" or wrong >= self.cfg["review"]["wrong_limit"]:
                with self.dblock:
                    row = self.db.execute("SELECT path, status FROM mem WHERE id=?", hits).fetchone()
                if row and row[1] == "approved":
                    care.to_review(store.read(row[0]), "outdated" if verdict == "outdated" else "wrong")
                    return f"Noted: {verdict}. It is out of recall until the user reviews it."
            return f"Noted: {verdict}."
        if name == "task_add":
            if not proj:
                raise ValueError("no project open")
            t = store.write(str(a["text"])[:500], "task", "shared/local", prof, proj, created_by=f"{prof}@model")
            return f"Added task {t['id'][-6:]}."
        if name == "task_done":
            return done_task(proj, str(a["id"]), prof)
        if name == "task_list":
            return "\n".join(f"- [{t['id'][-6:]}] {t['body']}" for t in store.open_tasks(proj)) or "No open tasks."
        if name == "read_session":
            return history.read_session(prof, proj, str(a["session_id"]), int(a.get("offset") or 0))
        raise ValueError(f"unknown tool {name}")

    def _desktop_tool(self, name, a: dict, cfg: dict) -> str:
        if not cfg["desktop"]["enabled"]:
            return "Desktop chat memory is turned off in ClaudeBrain. Nothing was read or saved."
        if name == "recall":
            with self.dblock:
                cache.refresh(self.db)
                if a.get("id"):
                    mid = str(a["id"]).upper()
                    rows = [p for i, p, sc in self.db.execute(
                        "SELECT id, path, scope FROM mem WHERE dead=0 AND status='approved'")
                        if i.endswith(mid) and (sc == store.DESKTOP or cfg["desktop"]["reads_code"])]
                    if len(rows) != 1:
                        raise ValueError(f"no single memory with id {a['id']}")
                    m = store.read(rows[0])
                    return f"[{m['type']} · {m['scope']} · id {m['id'][-6:]}]\n{m['body']}"
                if not str(a.get("query") or "").strip():
                    raise ValueError("give a query or an id")
                return recall.desktop_recall(self.db, cfg, str(a["query"])) or "No matching memories."
        if name == "remember":
            text = str(a["text"])[:2000]
            kind = a.get("type") if a.get("type") in ("fact", "procedure", "preference", "lesson") else "fact"
            if store.norm(text) in {store.norm(m["body"]) for t in ("fact", "procedure", "preference", "lesson")
                                    for m in store.live(t, store.DESKTOP, "", "")}:
                return "Already in memory; nothing saved."
            m = store.write(text, kind, store.DESKTOP, "", "", tags=care.with_expiry([], care.expiry(a.get("expires"))),
                            created_by="desktop@model")
            return f"Saved to Desktop memory ({m['id'][-6:]}). The user can see it in the Desktop tab."
        if name == "memory_feedback":
            verdict = a["verdict"] if a["verdict"] in ("useful", "outdated") else "wrong"
            mid = str(a["id"]).upper()
            hits = [f.stem for f in store.iter_files() if f.stem.endswith(mid) and f.parent.parent.name == store.DESKTOP]
            recall.bump(hits[:1], verdict)
            return f"Noted: {verdict}."
        return "This tool needs a Claude Code project; in Desktop chat only recall, remember and memory_feedback work."

    def desktop_api(self, d: dict) -> dict:
        """Desktop tab: list, add, delete, copy (to Claude Code's Review tab, pending; the original stays)."""
        act = d.get("action") or "list"
        if act == "add":
            kind = d.get("type") if d.get("type") in ("fact", "procedure", "preference", "lesson") else "fact"
            store.write(str(d.get("text") or "")[:4000], kind, store.DESKTOP, "", "", created_by="desktop@user")
        elif act in ("delete", "copy"):
            m = self._get(str(d.get("id") or ""))
            if m["scope"] != store.DESKTOP:
                raise ValueError("not a Desktop memory")
            if act == "delete":
                store.tombstone(m["path"])
            else:
                kind = m["type"] if m["type"] in ("fact", "procedure", "preference", "lesson") else "fact"
                store.write(m["body"], kind, "shared/global", "", "", status="pending", tags=m["tags"],
                            source=f"desktop:{m['id']}", created_by="desktop@copy", origin="")
        res = self.memories({"scope": store.DESKTOP, "query": d.get("query") or ""})
        return {"memories": res["memories"], "settings": config.load()["desktop"]}

    def switch_api(self, d: dict) -> dict:
        """Main switch (header, tray, CLI) and the per-project choice."""
        if "off" in d:
            config.set_switch(bool(d["off"]), float(d.get("minutes") or 0))
        if d.get("project"):
            config.set_project(str(d["project"]), bool(d.get("on")))
        full = config.load()
        self.cfg["switch"].update(full["switch"])
        cur, sw = self.current.get("project", ""), full["switch"]
        return config.switch_state(full) | {"mode": sw["mode"], "projects": sw["projects"], "current": cur,
                                            "current_on": config.project_on(full, cur) if cur else True}

    # ---- background work ----
    def background(self, server) -> None:
        dcfg, last_sync = self.cfg["daemon"], 0.0
        threading.Thread(target=self.sync_now, daemon=True).start()
        while not self.stop.wait(30):
            now = time.time()
            idle = now - self.last_activity
            for s in self.eps.open_sessions():
                if now - s.get("last", now) > dcfg["idle_timeout_minutes"] * 60:
                    self.eps.close(s["session"])
            if now - last_sync > self.cfg["sync"]["interval_minutes"] * 60:
                self.sync_now()
                last_sync = now
            self._embed_step()
            if now - self.last_sweep > self.cfg["review"]["sweep_minutes"] * 60:
                self.last_sweep = now
                self.upkeep()
            if self.code_changed():
                log("restart", reason="code changed on disk")
                break
            if idle > self.cfg["lessons"]["idle_seconds"]:  # only when you are not working, to spare your usage limits
                if self._lesson_step() is None and not episodes.queue():
                    self.consolidate_now({"wait": True, "due": True})
            if idle > dcfg["idle_timeout_minutes"] * 60 and not self.eps.open_sessions() and not self.tasks:
                break
        self.shutdown(server)

    def upkeep(self) -> None:
        """Hourly: doubtful memories back to review; the weekly backup."""
        try:
            with self.dblock:
                cache.refresh(self.db)
                moved = care.sweep(self.db, self.cfg)
            if moved:
                log("review-sweep", **moved)
                notify("claudebrain: memories to review", ", ".join(f"{n} {r}" for r, n in moved.items()))
            b = care.backup(self.cfg)
            if b:
                log("backup", path=str(b))
            dg = self.cfg.get("digest", {})
            mark = config.home() / "run" / "digest.json"
            last = json.loads(mark.read_text()).get("at", 0) if mark.exists() else 0
            if dg.get("enabled") and time.time() - last > dg.get("every_days", 7) * 86400:
                with self.dblock:
                    text = care.digest_text(care.digest(self.db, self.cfg))
                atomic_write(mark, json.dumps({"at": time.time(), "text": text}).encode())
                if last:  # not on the very first run
                    notify("claudebrain: weekly review", text + ". Open: claudebrain ui")
        except OSError as e:
            log("upkeep-error", error=str(e))

    def code_changed(self) -> bool:
        """New code on disk (reinstall, update): stop when nothing runs; the next hook starts the new code.
        Open sessions stay open (they live in run/sessions), so this is invisible to the user."""
        if self.tasks or care.code_version() == self.code or not self.joblock.acquire(blocking=False):
            return False
        self.joblock.release()
        self.restarting = True
        atomic_write(config.home() / "run" / "restart.json", json.dumps({"at": time.time()}).encode())
        return True

    def _lesson_step(self) -> bool | None:
        """Process one queued job. True = done (or dropped), None = nothing run."""
        q = episodes.queue()
        if not q or not lessons.healthy(self.cfg) or not self.joblock.acquire(blocking=False):
            return None
        item = q[0]
        self._begin("model", f"summarizing a finished session ({len(q)} in queue)", model=True)
        note = ""
        try:
            r = lessons.review(self.cfg, item if isinstance(item, dict) else {"episode": item})
            note = f"Saved handoff{', brief' if r['brief'] else ''} and {len(r['lessons'])} pending lesson(s)."
            log("review", item=item, lessons=len(r["lessons"]), handoff=bool(r["handoff"]), brief=bool(r["brief"]))
        except (FileNotFoundError, ValueError, KeyError) as e:  # bad or missing files: drop it
            log("review-skip", item=item, error=str(e))
        except OSError as e:  # `claude -p` failed: keep it queued for later
            log("review-retry", item=item, error=str(e))
            note = f"Model call failed, will retry: {e}"
            return None
        finally:
            self._end("model", note)
            self.joblock.release()
        episodes.queue_pop(item)
        self._publish()
        return True

    def _embed_step(self) -> None:
        m = embed.get(self.cfg)
        if m is None:
            return
        with self.dblock:
            cache.refresh(self.db)
            n = embed.update(self.db, m, self.cfg["embed"]["model"])
        if n:
            log("embed", count=n)

    def consolidate_now(self, d: dict | None = None) -> dict:
        """Ask the model to merge near-duplicate memories (results are pending)."""
        d, c = d or {}, self.cfg["consolidate"]
        if not d.get("wait"):
            threading.Thread(target=self.consolidate_now, args=({"wait": True},), daemon=True).start()
            return {"started": True}
        stamp = config.home() / "run" / "consolidate.json"
        if d.get("due"):
            try:
                last = json.loads(stamp.read_text())["at"]
            except (OSError, ValueError, KeyError, TypeError):
                last = 0
            if not c["enabled"] or time.time() - last < c["every_hours"] * 3600:
                return {"skipped": "not due"}
        if not lessons.healthy(self.cfg):
            return {"error": "`claude` CLI unreachable"}
        if not self.joblock.acquire(blocking=False):
            return {"error": "busy"}
        self._begin("model", "merging similar memories", model=True)
        made, note = [], ""
        try:
            with self.dblock:
                cache.refresh(self.db)
                pairs = consolidate.pairs(self.db, self.cfg)
            for _, a, b in pairs:
                m = consolidate.merge(self.cfg, a, b)
                if m:
                    made.append(m["id"])
            atomic_write(stamp, json.dumps({"at": time.time()}).encode())
            note = f"{len(made)} merge(s) waiting in /review."
            log("consolidate", pairs=len(pairs), merged=len(made))
        except OSError as e:
            note = f"Model call failed: {e}"
        finally:
            self._end("model", note)
            self.joblock.release()
        return {"merged": len(made), "ids": made, "note": note}

    # ---- memory manager page (`claudebrain ui`) ----
    def memories(self, d: dict) -> dict:
        """Filter: status, type, scope, project ('-' = global only), query (keyword + meaning), sort."""
        text = str(d.get("query") or "")
        q, where, args = recall.fts_query(text), ["m.dead = 0", "m.type NOT IN ('episode')"], []
        if d.get("scope") != store.DESKTOP:  # Desktop memories have their own tab
            where.append("m.scope != 'desktop'")
        for col, vals in (("status", store.STATUSES), ("type", tuple(store.TYPES)), ("scope", (*store.SCOPES, store.DESKTOP))):
            if d.get(col) in vals:
                where.append(f"m.{col} = ?")
                args.append(d[col])
        if d.get("project"):
            where.append("m.project = ?")
            args.append("" if d["project"] == "-" else str(d["project"]))
        with self.dblock:
            cache.refresh(self.db)
            sql = f"SELECT m.id, m.path FROM mem m JOIN fts ON fts.path = m.path WHERE {' AND '.join(where)}"
            hits = []
            if q:
                hits = self.db.execute(sql + " AND fts MATCH ? ORDER BY bm25(fts) LIMIT 300", (*args, q)).fetchall()
            model = embed.get(self.cfg) if text.strip() else None
            if model is not None:  # meaning search: add close memories the words missed
                vrows = self.db.execute(sql.replace("SELECT m.id, m.path", "SELECT m.id, m.path, vec.v").replace(
                    "JOIN fts ON fts.path = m.path", "JOIN fts ON fts.path = m.path JOIN vec ON vec.path = m.path"),
                    args).fetchall()
                seen = {i for i, _ in hits}
                hits += [r for r, _ in embed.similar(vrows, embed.vector(model, text),
                                                     self.cfg["embed"]["min_similarity"], 100) if r[0] not in seen]
            if not text.strip():
                hits = self.db.execute(sql + " ORDER BY m.created DESC LIMIT 1000", args).fetchall()
            st, out = recall.load_stats(), []
            for mid, p in hits:
                try:
                    m = store.read(p)
                except (OSError, ValueError, KeyError):
                    continue
                e = st.get(mid, {})
                row = {k: m[k] for k in ("id", "type", "status", "scope", "profile", "project", "importance",
                                         "tags", "source", "created_by", "body")}
                row |= {"created": recall.ulid_ms(mid), "shown": e.get("shown", 0), "used": e.get("used", 0),
                        "useful": e.get("useful", 0), "wrong": e.get("wrong", 0),
                        "last_used": e.get("last_used", 0) * 1000, "expires": care.expires_of(m["tags"]),
                        "reasons": [care.REASONS.get(r, r) for r in care.reasons(m["tags"])]}
                if m["status"] == "pending" and len(out) < 200:
                    row["similar"] = [{"id": i, "body": b, "score": sc}
                                      for i, b, sc in care.similar(self.db, self.cfg, mid, m["body"])]
                    row["contradicts"] = [{"id": i, "body": b, "why": w}
                                          for i, b, w in care.contradictions(self.db, self.cfg, mid, m["body"])]
                out.append(row)
            counts = dict(self.db.execute("SELECT status, COUNT(*) FROM mem WHERE dead=0 AND type!='episode' "
                                          "AND scope!='desktop' GROUP BY 1"))
        sort = d.get("sort")
        if sort == "used":
            out.sort(key=lambda r: -(r["used"] + 2 * r["useful"]))
        elif sort == "importance":
            out.sort(key=lambda r: -r["importance"])
        elif sort == "old":
            out.sort(key=lambda r: r["created"])
        return {"memories": out, "scopes": list(store.SCOPES), "types": list(store.TYPES), "counts": counts,
                "projects": project.list_projects(), "current": self.current}

    def _get(self, mid: str) -> dict:
        if not mid.isalnum():
            raise ValueError("bad id")
        with self.dblock:
            cache.refresh(self.db)
            row = self.db.execute("SELECT path FROM mem WHERE id = ? AND dead = 0", (mid,)).fetchone()
        if not row:
            raise ValueError("no such memory (already changed?)")
        return store.read(row[0])

    def review(self, d: dict) -> dict:
        """One action on one memory: approve, reject, pending, edit, scope, type, importance, expires, claude_md.
        Every change writes a new version; the old file stays (tombstoned), nothing is erased."""
        m, action, changes = self._get(str(d.get("id") or "")), d.get("action"), {}
        if action == "approve":
            changes = care.approve_changes(m)
        elif action == "reject":
            changes["status"] = "rejected"
        elif action == "pending":
            changes["status"] = "pending"
        elif action == "edit" and str(d.get("body") or "").strip():
            changes["body"] = str(d["body"])
        elif action == "scope" and d.get("scope") in store.SCOPES:
            if d["scope"].endswith("/local") and not m["project"] and not self.current.get("project"):
                raise ValueError("a project scope needs a project")
            changes["scope"] = d["scope"]
        elif action == "type" and d.get("type") in store.TYPES and d["type"] not in ("episode", "task"):
            changes["type"] = d["type"]
        elif action == "importance":
            changes["importance"] = max(0.0, min(1.0, float(d.get("importance") or 0)))
        elif action == "expires":
            changes["tags"] = care.with_expiry(m["tags"], care.expiry(d.get("expires")))
        elif action == "promote":  # into CLAUDE.md, then out of recall (promote.retire)
            if m["status"] != "approved":
                raise ValueError("approve it first")
            path = care.claude_md(m)
            changes["tags"] = [t for t in m["tags"] if t != "in:claude_md"] + ["in:claude_md"]
            new = store.revise(m, m["profile"] or "default", m["project"], **changes)
            return {"id": new["id"], "claude_md": str(path)}
        elif action == "promote_no":
            changes["tags"] = m["tags"] + ["promote:no"]
        elif action == "claude_md":
            if m["status"] != "approved":
                raise ValueError("approve it first")
            return {"id": m["id"], "claude_md": str(care.claude_md(m))}
        else:
            raise ValueError("unknown action")
        new = store.revise(m, self.current.get("profile") or "default", self.current.get("project") or "", **changes)
        return {"id": new["id"], "status": new["status"], "scope": new["scope"]}

    def bulk(self, d: dict) -> dict:
        ids, done, errors = d.get("ids") or [], 0, []
        if not isinstance(ids, list) or len(ids) > 500:
            raise ValueError("ids must be a list (at most 500)")
        for i in ids:
            try:
                self.review({"id": str(i), "action": d.get("action")} | {k: d[k] for k in ("scope",) if k in d})
                done += 1
            except ValueError as e:
                errors.append(f"{str(i)[-6:]}: {e}")
        return {"done": done, "errors": errors}

    def add(self, d: dict) -> dict:
        """A memory written by the user on the page: approved at once."""
        kind = d.get("type") if d.get("type") in ("fact", "procedure", "preference", "lesson") else "fact"
        key = str(d.get("project") or "")
        scope = d.get("scope") if d.get("scope") in store.SCOPES else ("shared/local" if key else "shared/global")
        if scope.endswith("/local") and key not in project.list_projects() and key != self.current.get("project"):
            raise ValueError("pick a project for a project scope")
        prof = self.current.get("profile") or "default"
        text = str(d.get("text") or "")[:4000]
        src = care.source_tags(text, key) if self.cfg["review"].get("track_sources") and scope.endswith("/local") else []
        m = store.write(text, kind, scope, prof, key, importance=float(d.get("importance") or 0.5),
                        tags=care.with_expiry(src, care.expiry(d.get("expires"))), created_by=f"{prof}@user")
        return {"id": m["id"]}

    def tasks_api(self, d: dict) -> dict:
        key, prof = str(d.get("project") or ""), self.current.get("profile") or "default"
        if not key:
            raise ValueError("pick a project")
        if d.get("action") == "add" and str(d.get("text") or "").strip():
            store.write(str(d["text"])[:500], "task", "shared/local", prof, key, created_by=f"{prof}@user")
        elif d.get("action") == "done":
            done_task(key, str(d.get("id") or ""), prof)
        return {"tasks": [{"id": t["id"][-6:], "body": t["body"]} for t in store.open_tasks(key)]}

    def prompts_api(self, d: dict) -> dict:
        """Saved prompts (Prompts tab, /brain prompt): list, save, delete, match."""
        act = d.get("action") or "list"
        if act == "save":
            prompts.save(d.get("title"), d.get("body"), d.get("intent"), d.get("id") or None)
        elif act == "delete":
            prompts.delete(str(d.get("id") or ""))
        elif act == "match":
            return {"matches": prompts.match(str(d.get("query") or ""), self.cfg)}
        return {"prompts": prompts.all_()}

    def insights(self, d: dict) -> dict:
        """Health and Review: effectiveness, A/B comparison, weekly digest, memories ready for CLAUDE.md."""
        with self.dblock:
            cache.refresh(self.db)
            return {"effectiveness": care.effectiveness(self.db), "digest": care.digest(self.db, self.cfg),
                    "stats": care.stats(self.db, self.cfg), "budget": recall.budget_for(self.cfg), "mode": self.cfg["recall"].get("mode"),
                    "promote": [{"id": i, "body": b, "uses": u} for i, b, u in care.promotion_candidates(self.db, self.cfg)[:20]]}

    def overview(self, d: dict) -> dict:
        with self.dblock:
            cache.refresh(self.db)
            return {"projects": care.overview(self.db)}

    def doctor(self, d: dict) -> dict:
        with self.dblock:
            cache.refresh(self.db)
            checks = care.doctor(self.cfg, self.db)
        return {"checks": [{"level": lv, "name": n, "detail": x} for lv, n, x in checks],
                "backups": [b.name for b in care.backups(self.cfg)]}

    def settings(self, d: dict) -> dict:
        """Read the page's settings; with `changes`, save them to config.toml and apply them now (in place, so
        loops holding a section, like background(), see the new values)."""
        if d.get("changes"):
            if not isinstance(d["changes"], list):
                raise ValueError("changes must be a list")
            for sec, vals in config.save_settings(d["changes"]).items():
                self.cfg[sec].update(vals)
        return config.settings_view()

    def reset(self, d: dict) -> dict:
        """Danger zone. Needs confirm == "DELETE"; waits for any background job, then wipes and starts clean."""
        if d.get("confirm") != "DELETE":
            raise ValueError('type DELETE to confirm')
        with self.joblock, self.dblock:
            self.db.close()
            try:
                res = care.reset(self.cfg, bool(d.get("everything")), d.get("backup", True) is not False)
            finally:
                self.db = cache.connect()
            fresh = config.load()
            for sec, vals in fresh.items():  # in place: other threads hold these dicts
                if isinstance(vals, dict) and isinstance(self.cfg.get(sec), dict):
                    self.cfg[sec].clear()
                    self.cfg[sec].update(vals)
            for m in (self.frozen, self.agent, self.pending, self.shown):
                m.clear()
            self.eps = episodes.Episodes()
            self.last_sync = {}
            if res["settings_reset"]:
                self.current = {"profile": "default", "project": "", "cwd": ""}
        log("reset", **res)
        return res

    def storage(self, d: dict) -> dict:
        """Where memory syncs and backs up. actions: status, drives, browse, check, use (path, create?), auto,
        backup_dir (path; "" = default)."""
        from . import sync
        a, path = d.get("action") or "status", d.get("path")
        if a == "drives":
            return {"drives": sync.drives()}
        if a == "browse":
            return sync.browse(path)
        if a == "check":
            return sync.check_folder(path, self.cfg, for_backup=bool(d.get("backup")))
        if a == "use":
            sync.use_folder(self.cfg, path, str(d.get("create") or ""))
            threading.Thread(target=self.sync_now, daemon=True).start()
        elif a == "auto":
            sync.use_auto(self.cfg)
        elif a == "backup_dir":
            target = str(path or "").strip()
            if target:
                chk = sync.check_folder(target, self.cfg, for_backup=True)
                if not chk["ok"]:
                    raise ValueError("; ".join(chk["problems"]))
                target = chk["path"]
            config.set_value("backup", "dir", target)
            self.cfg["backup"]["dir"] = target
        elif a != "status":
            raise ValueError("unknown action")
        found, problem = sync.targets(self.cfg)
        return {"mode": "folder" if self.cfg["sync"].get("folder") else "auto", "folder": self.cfg["sync"].get("folder"),
                "found": [str(x) for x in found], "problem": problem, "last_sync": self.last_sync,
                "backup_dir": str(care.backup_dir(self.cfg)), "backup_custom": bool(self.cfg["backup"].get("dir"))}

    def backup_now(self, d: dict) -> dict:
        return {"path": str(care.backup(self.cfg, force=True))}

    def sweep_now(self, d: dict) -> dict:
        with self.dblock:
            cache.refresh(self.db)
            return {"moved": care.sweep(self.db, self.cfg)}

    def shutdown(self, server) -> None:
        self.stop.set()
        if not getattr(self, "restarting", False):  # a code restart keeps sessions open for the new daemon
            for s in self.eps.open_sessions():
                self.eps.close(s["session"])
        self.sync_now()
        threading.Thread(target=server.shutdown, daemon=True).start()


def done_task(project: str, tid: str, by: str) -> str:
    hits = [t for t in store.open_tasks(project) if t["id"].endswith(tid.upper())]
    if len(hits) != 1:
        raise ValueError(f"no single open task with id {tid}")
    store.revise(hits[0], "", project, tags=[*hits[0]["tags"], "done"], created_by=f"{by}@task")
    return f"Done: {hits[0]['body']}"


def _handler(brain: Brain, tok: str):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, obj=None):
            body = b"" if obj is None else json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _authorized(self) -> bool:
            host = (self.headers.get("Host") or "").rsplit(":", 1)[0]  # blocks DNS-rebinding from browsers
            return host in ("127.0.0.1", "localhost") and \
                secrets.compare_digest(self.headers.get("Authorization", ""), f"Bearer {tok}")

        def do_GET(self):
            if self.path == "/api/health":
                return self._send(200, {"ok": True, "pid": os.getpid(), "code": brain.code})
            if self.path.split("?")[0] == "/ui":  # static page, no data: it reads the token from the URL #fragment
                host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
                if host not in ("127.0.0.1", "localhost"):
                    return self._send(401, {"error": "unauthorized"})
                body = (Path(__file__).parent / "ui.html").read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("Cache-Control", "no-store")  # an update must show the new page at once
                self.end_headers()
                return self.wfile.write(body)
            if not self._authorized():
                return self._send(401, {"error": "unauthorized"})
            if self.path == "/api/status":
                return self._send(200, brain.status())
            if self.path == "/api/activity":
                return self._send(200, brain.activity())
            self._send(405 if self.path in ("/mcp", "/mcp/global") else 404, {"error": "not found"})

        def do_POST(self):
            if not self._authorized():
                return self._send(401, {"error": "unauthorized"})
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = -1
            if n < 0:  # rfile.read(-1) would wait for EOF and hang this thread
                return self._send(400, {"error": "bad length"})
            if n > 50_000_000:  # first call of a resumed long session can carry its whole transcript
                return self._send(413, {"error": "too large"})
            try:
                d = json.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                return self._send(400, {"error": "bad json"})
            try:
                if self.path in ("/mcp", "/mcp/global"):
                    glob = self.path == "/mcp/global"
                    if isinstance(d, list):
                        if not all(isinstance(x, dict) for x in d):
                            return self._send(400, {"error": "batch items must be JSON objects"})
                        out = [r for r in (brain.mcp(x, glob) for x in d) if r]
                        return self._send(200, out) if out else self._send(202)
                    if not isinstance(d, dict):
                        return self._send(400, {"error": "body must be a JSON object"})
                    r = brain.mcp(d, glob)
                    return self._send(202) if r is None else self._send(200, r)
                fn = {"/api/context": brain.context, "/api/event": brain.event,
                      "/api/end": brain.end, "/api/sync": brain.sync_now,
                      "/api/process": brain.process, "/api/checkpoint": brain.checkpoint, "/api/pretool": brain.pretool, "/api/insights": brain.insights, "/api/flush": brain.flush,
                      "/api/consolidate": brain.consolidate_now,
                      "/api/memories": brain.memories, "/api/review": brain.review, "/api/bulk": brain.bulk,
                      "/api/add": brain.add, "/api/tasks": brain.tasks_api, "/api/prompts": brain.prompts_api, "/api/desktop": brain.desktop_api, "/api/switch": brain.switch_api, "/api/overview": brain.overview,
                      "/api/doctor": brain.doctor, "/api/settings": brain.settings, "/api/storage": brain.storage, "/api/reset": brain.reset, "/api/backup": brain.backup_now,
                      "/api/sweep": brain.sweep_now}.get(self.path)
                if not fn:
                    return self._send(404, {"error": "not found"})
                if not isinstance(d, dict):
                    return self._send(400, {"error": "body must be a JSON object"})
                self._send(200, fn(d))
            except ValueError as e:  # bad input from the caller
                self._send(400, {"error": str(e)})
            except Exception as e:  # keep the daemon alive; the error goes to the log and the caller
                log("error", path=self.path, error=repr(e))
                self._send(500, {"error": str(e)})
    return H


class Server(ThreadingHTTPServer):
    request_queue_size = 64  # default 5: many hooks at once got refused, looked down, and started a 2nd daemon


def serve() -> None:
    os.umask(0o077)  # every file and folder the daemon writes: readable by you only
    config.home().mkdir(parents=True, exist_ok=True)
    config.home().chmod(0o700)
    port = config.load()["daemon"]["port"]
    try:  # bind before Brain(): a second daemon that loses the race must not close the live one's sessions
        server = Server(("127.0.0.1", port), BaseHTTPRequestHandler)
    except OSError as e:
        sys.exit(f"claudebrain: cannot listen on 127.0.0.1:{port} ({e}); already running?")
    brain = Brain()  # requests wait in the listen queue until serve_forever
    server.RequestHandlerClass = _handler(brain, token())
    server.daemon_threads = True
    info = config.home() / "run" / "daemon.json"
    atomic_write(info, json.dumps({"port": port, "pid": os.getpid()}).encode())
    log("start", port=port, pid=os.getpid())
    threading.Thread(target=brain.background, args=(server,), daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        brain.shutdown(server)
    finally:
        info.unlink(missing_ok=True)
        log("stop", pid=os.getpid())
