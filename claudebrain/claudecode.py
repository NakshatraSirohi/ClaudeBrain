"""Claude Code hooks: one small handler per hook event.

Claude Code runs `python -m claudebrain.claudecode` with the hook's JSON on stdin; we call the daemon's HTTP API.
A hook never blocks Claude Code: any error is printed to stderr and the hook exits 0.
"""
import json
import os
import http.client
import re
import sys
import time
from pathlib import Path

from . import config

EDIT = {"edit", "write", "multiedit", "notebookedit", "bash"}


def port() -> int:
    try:
        return int(json.loads((config.home() / "run" / "daemon.json").read_text())["port"])
    except (OSError, ValueError, KeyError):
        return int(config.load()["daemon"]["port"])


def call(path: str, body: dict | None = None, timeout: float = 15) -> dict:
    tok = (config.home() / "run" / "token").read_text().strip()
    return json.loads(_request("POST", path, json.dumps(body or {}).encode(), timeout,
                               {"Content-Type": "application/json", "Authorization": f"Bearer {tok}"}))


def _request(method: str, path: str, data: bytes | None, timeout: float, headers: dict | None = None) -> bytes:
    # http.client, not urllib.request: ~13 ms less import time on every hook
    conn = http.client.HTTPConnection("127.0.0.1", port(), timeout=timeout)
    try:
        conn.request(method, path, data, headers or {})
        r = conn.getresponse()
        body = r.read()
        if r.status >= 400:  # urlopen raised HTTPError (an OSError) here; callers rely on that
            raise OSError(f"HTTP {r.status} from {path}")
        return body
    except http.client.HTTPException as e:
        raise OSError(str(e)) from e
    finally:
        conn.close()


def healthy() -> bool:
    try:
        _request("GET", "/api/health", None, 1)
        return True
    except OSError:
        return False


def ensure_daemon() -> bool:
    if healthy():
        return True
    # Windows: detached (DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW), so it outlives the hook
    import subprocess  # only here: most hooks never spawn anything
    flags = {"creationflags": 0x08000208} if os.name == "nt" else {"start_new_session": True}
    subprocess.Popen([sys.executable, "-P", "-m", "claudebrain", "serve"], stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **flags)
    for _ in range(20):
        time.sleep(0.25)
        if healthy():
            return True
    return False


def ctx(d: dict, recall, **extra) -> str:
    """POST /api/context for this session; transcript_from None = append."""
    # the model picks the agent: its own local + global memory (shared/* is common to all agents)
    body = {"model": str(d.get("model") or model_of(d)), "session": d.get("session_id") or "default",
            "cwd": d.get("cwd") or os.getcwd(), "recall": recall, "transcript_from": None} | extra
    return call("/api/context", body).get("text") or ""


def on(d: dict, part: str) -> bool:
    """On/Off and Projects (config.active) for this hook's project. Read-only: never creates an ID file."""
    cfg = config.load()
    if part != "undo" and not config.paused(cfg) and cfg["switch"]["mode"] == "all":
        return True  # the common case: skip the project lookup
    from . import project
    key = (project.read_id(project.find_root(d.get("cwd") or os.getcwd())) or {}).get("key", "")
    return config.active(cfg, part, key)


def args_of(d: dict) -> dict:
    """Claude Code names the file `file_path` / `notebook_path`; the daemon reads `filePath`."""
    a = dict(d.get("tool_input") or {})
    p = a.get("file_path") or a.get("notebook_path")
    if p:
        a["filePath"] = p
    return a


def last_reply(d: dict) -> str:
    if d.get("last_assistant_message"):
        return str(d["last_assistant_message"])
    for ln in reversed(tail(d)):  # older Claude Code: read the transcript file
        try:
            m = json.loads(ln).get("message") or {}
        except (ValueError, AttributeError):
            continue
        if m.get("role") == "user" and isinstance(m.get("content"), str):
            return ""  # reached your prompt: no text reply after it
        if m.get("role") == "assistant":
            c = m.get("content")
            text = c if isinstance(c, str) else "\n".join(x.get("text", "") for x in c or [] if x.get("type") == "text")
            if text.strip():
                return text
    return ""


def out(event: str, text: str) -> dict:
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}} if text else {}


def session_start(d):
    start, rec = on(d, "start"), on(d, "record")
    if not (start or rec):
        return {}
    if not ensure_daemon():
        print("claudebrain: daemon did not start; memory is off for this session", file=sys.stderr)
        return {}
    text = ctx(d, True if start else False, model_hint=model_hint(), record=rec)
    return out("SessionStart", text) if start else {}


def model_hint() -> str:
    """`claude --model X` names the agent before any reply. Linux: /proc; macOS: ps. shortcut: Windows has no
    cheap way, so the daemon uses the agent last seen until the first reply (then it swaps the memory block)."""
    try:
        pid = int(os.environ["CLAUDE_PID"])
        if sys.platform == "darwin":
            import subprocess
            try:
                argv = subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True,
                                      timeout=2).stdout.split()
            except subprocess.SubprocessError:
                return ""
        else:
            argv = Path(f"/proc/{pid}/cmdline").read_bytes().decode(errors="replace").split("\0")
    except (OSError, KeyError, ValueError):
        return ""
    for i, a in enumerate(argv):
        v = argv[i + 1] if a == "--model" and i + 1 < len(argv) else a[8:] if a.startswith("--model=") else ""
        if v:
            return v if v.startswith("claude-") else f"claude-{v}"  # aliases: sonnet -> claude-sonnet
    return ""


def user_prompt(d):
    prompt = str(d.get("prompt") or "").strip()
    mark = command_mark(d)
    if COMMAND.search(prompt):  # commands are not your request: keep this turn out of memory and recall
        mark.touch()
        return {}
    mark.unlink(missing_ok=True)
    if not prompt:
        return {}
    mem, rec = on(d, "prompt"), on(d, "record")
    if not (mem or rec):
        return {}
    ensure_daemon()  # it may have stopped itself while idle
    text = ctx(d, "delta" if mem else False, query=prompt, transcript=[{"role": "user", "text": prompt}], record=rec)
    return out("UserPromptSubmit", text) if mem else {}


def pre_tool(d):
    tool = str(d.get("tool_name") or "")
    if tool.startswith("mcp__claudebrain__"):
        # MCP tools act for "the latest hook call": make that this session (its agent + project), not another
        # session running at the same time. shortcut: two tool calls in the same instant can still cross.
        ctx(d, False, record=False)
        return {}
    if tool.lower() not in EDIT:
        return {}
    undo, jit = on(d, "undo"), on(d, "jit")
    if not (undo or jit):
        return {}
    body = {"session": d.get("session_id"), "call": d.get("tool_use_id") or "", "tool": tool,
            "args": args_of(d), "cwd": d.get("cwd") or os.getcwd(), "edit": undo, "jit": jit}
    try:  # undo copy first, then just-in-time rules about this file or command (a note only, never a block)
        r = call("/api/pretool", body, timeout=30)
    except OSError:  # a daemon still on older code: at least keep the undo copy
        if undo:
            call("/api/checkpoint", body, timeout=30)
        return {}
    return out("PreToolUse", r.get("text") or "")


def post_tool(d):
    if command_mark(d).exists():
        return {}
    tool, failed = str(d.get("tool_name") or "?"), d.get("hook_event_name") == "PostToolUseFailure"
    rec, fixes = on(d, "record"), on(d, "fixes")
    if not (rec or fixes or (tool.lower() in EDIT and on(d, "undo"))):  # undo: the copy is marked finished
        return {}
    a = json.dumps(args_of(d))
    res = str(d.get("error") if failed else d.get("tool_response") or "")
    plan = (d.get("tool_input") or {}).get("plan") if tool == "ExitPlanMode" and not failed else None
    swap = ctx(d, False, inject=True, transcript=[{"role": "tool", "text": f"[{tool}] {a[:300]} → {res[:300]}"}],
               **({"plan": str(plan)} if plan else {})) if rec else ""  # an accepted plan: `/brain plan` shows it
    r = call("/api/event", {"session": d.get("session_id"), "call": d.get("tool_use_id") or "", "tool": tool,
                            "args": a[:500], "ok": not failed, "error": res[-500:] if failed else "",
                            "record": rec, "fixes": fixes})
    # known fixes for this error / notes about this file: the model reads them with the tool result
    hint = "[claudebrain]\n" + r["hint"] if r.get("hint") else ""
    return out(d["hook_event_name"], "\n\n".join(x for x in (swap, hint) if x))


def tail(d: dict) -> list[str]:
    """Last 256 KB of the session transcript, as lines (long sessions stay fast)."""
    try:
        with open(d["transcript_path"], "rb") as f:
            f.seek(max(0, f.seek(0, 2) - 262144))
            return f.read().decode("utf-8", "replace").splitlines()
    except (OSError, KeyError, TypeError):
        return []


def model_of(d: dict) -> str:
    """Hooks don't say which model runs; the transcript does."""
    for ln in reversed(tail(d)):
        try:
            m = json.loads(ln).get("message") or {}
        except (ValueError, AttributeError):
            continue
        if m.get("role") == "assistant" and str(m.get("model") or "<").startswith("claude"):  # not "<synthetic>"
            return str(m["model"])
    return ""


# installed command (stored with tags) or the same text typed where the command isn't installed.
# `/brain prompt --use` is real work (a saved prompt), so it is recorded like any request.
COMMAND = re.compile(r"^\s*/(brain(?!\s+prompt\s+--use\b)|review|remember)\b")


def command_mark(d: dict) -> Path:
    """Set while a /brain, /review or /remember turn runs (the transcript isn't written yet when hooks fire)."""
    return config.home() / "run" / f"cmd-{re.sub(r'[^A-Za-z0-9_-]', '', str(d.get('session_id') or 'default'))}"


def stop(d):
    if command_mark(d).exists() or not on(d, "record"):
        return {}
    text = last_reply(d)
    if text.strip():
        ctx(d, False, transcript=[{"role": "assistant", "text": text}])
    return {}


def end(d):
    """PreCompact / SessionEnd: close the episode now, so a handoff note is written before context is lost."""
    if not on(d, "record"):
        return {}
    call("/api/end", {"session": d.get("session_id") or "default"})
    return {}


HANDLERS = {"SessionStart": session_start, "UserPromptSubmit": user_prompt, "PreToolUse": pre_tool,
            "PostToolUse": post_tool, "PostToolUseFailure": post_tool, "Stop": stop,
            "PreCompact": end, "SessionEnd": end}


def main() -> None:
    if os.environ.get("CLAUDEBRAIN_NO_HOOKS"):  # our own background `claude -p` call: don't record it
        return
    try:
        d = json.load(sys.stdin)
        fn = HANDLERS.get(d.get("hook_event_name"))
        res = fn(d) if fn else {}
        if res:
            print(json.dumps(res))
    except Exception as e:  # never block Claude Code
        print(f"claudebrain hook: {e!r}", file=sys.stderr)


if __name__ == "__main__":
    main()
