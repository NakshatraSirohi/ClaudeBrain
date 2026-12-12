"""Daemon: local HTTP API for the Claude Code hooks + an MCP endpoint for Claude's memory tools.

Listens on 127.0.0.1 only and requires a bearer token (~/.claudebrain/run/token).
"""
import datetime
import json
import os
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

from . import cache, checkpoints, config, consolidate, embed, episodes, history, lessons, project, recall, store, sync
from .util import atomic_write

MCP_TOOLS = [
    {"name": "recall",
     "description": "Search your long-term memory (facts, procedures, lessons) for this user and project.",
     "inputSchema": {"type": "object", "additionalProperties": False, "required": ["query"],
                     "properties": {"query": {"type": "string"},
                                    "scope": {"type": "string", "enum": list(store.SCOPES)}}}},
    {"name": "remember",
     "description": ("Save something worth remembering in future tasks. It stays pending until the user approves it. "
                     "Scope: shared/local = project fact, shared/global = fact about the user, "
                     "profile/* = about your own habits."),
     "inputSchema": {"type": "object", "additionalProperties": False, "required": ["text"],
                     "properties": {"text": {"type": "string"},
                                    "type": {"type": "string", "enum": ["fact", "procedure", "preference", "lesson"]},
                                    "scope": {"type": "string", "enum": list(store.SCOPES)}}}},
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
     "description": ("Tell memory that a recalled memory (by the id shown next to it) was useful or wrong. "
                     "Wrong ones are ranked down; nothing is deleted."),
     "inputSchema": {"type": "object", "additionalProperties": False, "required": ["id", "verdict"],
                     "properties": {"id": {"type": "string"}, "verdict": {"type": "string", "enum": ["useful", "wrong"]}}}},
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
        cur = config.home() / "run" / "current.json"
        self.current = json.loads(cur.read_text()) if cur.exists() else {"profile": "default", "project": "", "cwd": ""}
        checkpoints.prune()
        embed.get(self.cfg)  # phase 6: start loading the embedding model (if fastembed is installed)
        for s in self.eps.open_sessions():  # left over from a previous run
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
        for s in self.eps.open_sessions():  # a new session in this project ends older idle ones
            if s["session"] != session and s["project"] == proj["key"] and time.time() - s.get("last", 0) > 300:
                self.eps.close(s["session"])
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
                self.frozen[session], self.agent[session] = text, prof
                self._show(session, text, ids)
            if mode == "delta":  # a new user message: only memories the block doesn't have
                if first or not query:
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

    def _used(self, session, transcript) -> None:
        """A memory counts as used when the reply repeats enough of its distinctive words."""
        reply = words(" ".join(m.get("text", "") for m in transcript if m.get("role") in ("assistant", "tool")))
        sh = self.shown.get(session, {})
        used = [i for i, w in sh.items() if w and len(w & reply) >= min(3, max(1, len(w) // 2))]
        for i in used:
            sh[i] = set()  # count once per session
        if used:
            recall.bump(used, "used")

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

    def event(self, d: dict) -> dict:
        """Log a tool call; answer with notes for the model: known fixes, notes about the file touched."""
        self.last_activity = time.time()
        session, ok = str(d.get("session") or "default"), bool(d.get("ok", True))
        if d.get("call"):
            checkpoints.after(session, str(d["call"]))
        s = self.eps.event(session, d.get("tool", "?"), d.get("args", ""), ok, d.get("error", ""))
        if not s:
            return {"ok": True, "hint": ""}
        try:
            a = json.loads(d.get("args") or "{}")
        except ValueError:
            a = {}
        a = a if isinstance(a, dict) else {}
        cmd, key, hint = str(a.get("command") or ""), s["project"], []
        with self.dblock:
            cache.refresh(self.db)
            if cmd and not ok:
                rows = recall.fixes(self.db, key, cmd, str(d.get("error", "")))
                hint += [f"- {' '.join(b.split())[:600]}" for _, _, _, b in rows]
                hint = ["Known fixes for a similar error (from memory):", *hint] if hint else []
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
            if path and key:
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
        if glob:  # /mcp/global: a client with no project folder (Claude Desktop chat) sees global memory only
            proj = ""
        if name == "recall":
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
            m = store.write(str(a["text"])[:2000], kind, scope, prof, proj, status="pending",
                            created_by=f"{prof}@model")
            return f"Saved as pending ({m['id']}); the user will review it."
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
            recall.bump(hits, "useful" if a["verdict"] == "useful" else "wrong")
            return f"Noted: {a['verdict']}."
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
            if idle > self.cfg["lessons"]["idle_seconds"]:  # only when you are not working, to spare your usage limits
                if self._lesson_step() is None and not episodes.queue():
                    self.consolidate_now({"wait": True, "due": True})
            if idle > dcfg["idle_timeout_minutes"] * 60 and not self.eps.open_sessions() and not self.tasks:
                break
        self.shutdown(server)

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
        """Phase 7: ask the model to merge near-duplicate memories (results are pending)."""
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

    # ---- GUI (phase 7): list, search and review memories ----
    def memories(self, d: dict) -> dict:
        q, status = recall.fts_query(str(d.get("query") or "")), str(d.get("status") or "")
        where, args = ["m.dead = 0"], []
        if status in store.STATUSES:
            where.append("m.status = ?")
            args.append(status)
        if q:
            where.append("fts MATCH ?")
            args.append(q)
        with self.dblock:
            cache.refresh(self.db)
            rows = self.db.execute(
                f"""SELECT m.path FROM mem m JOIN fts ON fts.path = m.path WHERE {" AND ".join(where)}
                    ORDER BY {"bm25(fts)" if q else "m.created DESC"} LIMIT 300""", args).fetchall()
        out = []
        for (p,) in rows:
            try:
                m = store.read(p)
            except (OSError, ValueError, KeyError):
                continue
            out.append({k: m[k] for k in ("id", "type", "status", "scope", "profile", "project", "importance",
                                          "tags", "source", "created_by", "body")})
        return {"memories": out, "scopes": list(store.SCOPES)}

    def review(self, d: dict) -> dict:
        mid, action = str(d.get("id") or ""), d.get("action")
        if not mid.isalnum():
            raise ValueError("bad id")
        with self.dblock:
            cache.refresh(self.db)
            row = self.db.execute("SELECT path FROM mem WHERE id = ? AND dead = 0", (mid,)).fetchone()
        if not row:
            raise ValueError("no such memory (already changed?)")
        m, changes = store.read(row[0]), {}
        if action in ("approve", "reject"):
            changes["status"] = "approved" if action == "approve" else "rejected"
        elif action == "edit" and str(d.get("body") or "").strip():
            changes["body"] = str(d["body"])
        elif action == "scope" and d.get("scope") in store.SCOPES:
            changes["scope"] = d["scope"]
        else:
            raise ValueError("action must be approve, reject, edit (with body) or scope (with scope)")
        new = store.revise(m, self.current.get("profile") or "default", self.current.get("project") or "", **changes)
        return {"id": new["id"], "status": new["status"], "scope": new["scope"]}

    def shutdown(self, server) -> None:
        self.stop.set()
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
                return self._send(200, {"ok": True})
            if self.path == "/ui":  # static page, no data: it reads the token from the URL #fragment
                host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
                if host not in ("127.0.0.1", "localhost"):
                    return self._send(401, {"error": "unauthorized"})
                body = (Path(__file__).parent / "ui.html").read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'")
                self.send_header("Referrer-Policy", "no-referrer")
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
                      "/api/process": brain.process, "/api/checkpoint": brain.checkpoint, "/api/flush": brain.flush,
                      "/api/consolidate": brain.consolidate_now,
                      "/api/memories": brain.memories, "/api/review": brain.review}.get(self.path)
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
