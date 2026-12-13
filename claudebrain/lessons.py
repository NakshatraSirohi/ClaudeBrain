"""Lesson extraction: ask the model for 0-3 reusable lessons from an episode. Saved as pending."""
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from . import config, history, store

# Rules for what counts as a lesson, by strictness. Shown read-only on the Settings page.
STRICTNESS = {
    "relaxed": """Extract 0 to 3 short lessons worth remembering in future tasks.
Good lessons are reusable: project facts (build/test commands, structure, conventions), user preferences,
or mistakes to avoid. Do not restate the task. Return [] if nothing is worth keeping.""",
    "balanced": """Extract 0 to 3 short lessons worth remembering in future tasks.
Keep only what is specific to THIS project or THIS user: exact commands, paths, names, conventions, preferences,
or a mistake that happened here. Drop general good practice any competent engineer already follows
("write tests", "read the file first", "be careful with X"). Do not restate the task. Return [] if nothing qualifies.""",
    "strict": """Extract 0 to 2 lessons, only if this session showed something that differs from common practice.
Each lesson must name something concrete from the record: a command, file, path, setting, identifier or the user's
stated rule. Reject anything a competent engineer would do anyway, anything true of most projects, and anything
only guessed. When in doubt, leave it out. Return [] most of the time.""",
    "very strict": """Extract at most 1 lesson, and only if forgetting it would likely cause a real mistake or rework
next time: a rule the user stated, a trap that cost time in this session, or a non-obvious project fact with
its exact command, file or setting. It must quote that concrete thing. Otherwise return [].""",
}

FORMAT = """An item may instead be a procedure: the exact steps that worked for a task likely to come up again
(deploy, release, run a migration, set up the dev environment). Give it "type": "procedure" and number the steps.

Scope rules:
- "shared/local": a fact about this project, useful to any model
- "shared/global": a fact about the user, useful everywhere
- "profile/local" or "profile/global": a habit or mistake of this assistant itself"""

ANSWER = """Answer with ONLY a JSON array, no other text:
[{"type": "lesson", "text": "...", "scope": "shared/local", "importance": 0.6, "tags": ["tag"]}]"""


def rules(cfg: dict) -> str:
    """The lesson rules in effect: the user's own rules when strictness is custom, else that level's rules."""
    custom = str(cfg["lessons"].get("custom_prompt") or "").strip()
    if cfg["lessons"].get("strictness") == "custom" and custom:
        return custom
    return STRICTNESS.get(cfg["lessons"].get("strictness"), STRICTNESS["balanced"])


def prompt(cfg: dict) -> str:
    return "You review one finished episode of a coding agent.\n" + rules(cfg) + "\n\n" + FORMAT + "\n\n" + ANSWER


PROMPT = prompt({"lessons": {}})  # default text, kept for callers that have no cfg

_ANCHOR = re.compile(r"`[^`]+`|[\w.-]+/[\w./-]+|\b[\w-]+\.(?:py|js|ts|tsx|json|toml|md|sh|go|rs|yml|yaml|txt|html|css)\b"
                     r"|\b[a-z]+_[a-z_]+\b|\b[a-z]+[A-Z]\w+\b|\d|\"[^\"]+\"|--\w")
_PLATITUDE = re.compile(r"\b(always|make sure|be careful|double[- ]check|remember to|it is (?:important|good)|"
                        r"best practice|verify|test (?:before|after)|read (?:the )?files? (?:first|before)|"
                        r"carefully|properly|thoroughly|good idea)\b", re.I)


def generic(text: str, strictness: str) -> bool:
    """True for advice with nothing concrete in it ("always test before committing"). Relaxed keeps everything."""
    if strictness in ("relaxed", "custom"):  # custom: the user's rules decide what counts
        return False
    concrete = bool(_ANCHOR.search(text)) or bool(re.search(r"\b(user|they)\s+(prefers?|wants?|asked|said|likes?|hates?)\b", text, re.I))
    if strictness in ("strict", "very strict"):
        return not concrete
    return not concrete and bool(_PLATITUDE.search(text))


def claude_cli(cfg: dict) -> str | None:
    if not cfg["lessons"].get("claude_cli", True):
        return None
    # the daemon may be started from the desktop app, whose PATH can miss ~/.local/bin
    spots = (Path.home() / ".local/bin/claude", Path.home() / ".local/bin/claude.exe", Path("/opt/homebrew/bin/claude"),
             Path("/usr/local/bin/claude"), Path(os.environ.get("APPDATA", "~")) / "npm/claude.cmd")
    return shutil.which("claude") or next((str(p) for p in spots if p.exists()), None)


def chat(cfg: dict, profile: str, messages: list, max_tokens: int = 6000, timeout: int = 600) -> str:
    """Ask Claude through the `claude` CLI, which uses your Claude login (Pro plan works).
    One question, one answer: no tools, no MCP, no settings (so none of our hooks), nothing saved as a session."""
    exe = claude_cli(cfg)
    if not exe:
        raise OSError("no `claude` CLI found")
    system = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
    prompt = "\n\n".join(m["content"] for m in messages if m["role"] != "system")
    cmd = [exe, "-p", "--output-format", "text", "--tools", "", "--strict-mcp-config", "--setting-sources", "",
           "--no-session-persistence", "--system-prompt", system or "You are a careful assistant."]
    model = config.model_name(cfg, profile)
    if model.startswith("claude"):
        cmd += ["--model", model]
    with tempfile.TemporaryDirectory() as tmp:  # no project folder: no CLAUDE.md, nothing to read
        try:
            r = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=timeout, cwd=tmp,
                               env=os.environ | {"CLAUDEBRAIN_NO_HOOKS": "1"})
        except subprocess.TimeoutExpired as e:
            raise OSError(f"claude -p timed out after {timeout}s") from e
    if r.returncode != 0 or not r.stdout.strip():  # OSError: the job stays queued and is retried later
        raise OSError(f"claude -p failed ({r.returncode}): {(r.stderr or r.stdout)[-300:]}")
    return r.stdout


def healthy(cfg: dict) -> bool:
    return bool(claude_cli(cfg))


def first_json(text: str, kind: type):
    """First JSON value of `kind` in a model answer, ignoring chatter around it and the thinking part."""
    if "<think>" in text and "</think>" not in text:
        return None  # cut off while thinking: no answer yet
    text = text.split("</think>")[-1]
    dec = json.JSONDecoder()
    for m in re.finditer(r"[\[{]", text):
        try:
            v = dec.raw_decode(text, m.start())[0]
        except ValueError:
            continue
        if isinstance(v, kind):
            return v
    return None


def parse(text: str) -> list[dict]:
    """Validate a JSON array of lessons; anything malformed is dropped, never trusted."""
    return _lessons(first_json(text, list) or [])


def _lessons(items) -> list[dict]:
    out = []
    for it in items[:3] if isinstance(items, list) else []:
        if not isinstance(it, dict) or not isinstance(it.get("text"), str) or not it["text"].strip():
            continue
        try:
            imp = float(it.get("importance", 0.5))
        except (TypeError, ValueError):
            imp = 0.5
        tags = it.get("tags") if isinstance(it.get("tags"), list) else []
        proc = it.get("type") == "procedure"
        out.append({"type": "procedure" if proc else "lesson", "text": it["text"].strip()[:1500 if proc else 500],
                    "scope": it.get("scope") if it.get("scope") in store.SCOPES else "profile/local",
                    "importance": max(0.0, min(1.0, imp)),
                    "tags": [str(t)[:40] for t in tags[:8]]})
    return out


REVIEW_PROMPT = """You are the long-term memory of a coding assistant. You get the current PROJECT BRIEF (may be empty)
and the record of the work session that just ended. Answer with ONLY one JSON object:

{"handoff": "...", "brief": "..." or null, "lessons": [...]}

handoff: at most 250 words, written to your future self opening the next session, in exactly these sections:
  "Goal:" what the user wanted.
  "Done:" what was changed, with files.
  "Verified:" checks that ran and their result, e.g. "`python -m unittest`: 90 passed". Only checks in the record.
  "Not done / not verified:" what is unfinished, broken, or changed but never checked.
  "Next:" the next step.
  Only state what the record shows. A failed, rejected or missing tool call means that change was NOT made.
brief: the FULL updated project brief, at most 500 words: what the project is, stack, layout, how to
  build / run / test, conventions, key decisions, current status. Keep correct old facts, fix wrong ones,
  drop stale ones. Use null if nothing about the project changed.
lessons: items {"type", "text", "scope", "importance", "tags"} following these rules:
"""


def review_prompt(cfg: dict) -> str:
    return REVIEW_PROMPT + rules(cfg) + "\n\n" + FORMAT


VERIFY_PROMPT = """You fact-check notes a coding assistant wrote about a work session. You get the RECORD
(old brief, tool log, conversation) and the DRAFT notes. Remove every claim the record does not support:
commands that were never run, files never touched, changes that failed or were rejected, results never seen.
Keep everything that is supported, in the same words. Do not add anything new.
Answer with ONLY the corrected JSON object, same keys as the draft."""

_SPAN = re.compile(r"`([^`\n]{2,200})`|((?:[\w.-]+/)+[\w.-]+|\b[\w-]+\.(?:py|js|ts|tsx|json|toml|md|sh|go|rs|c|h|cpp|java|yml|yaml|txt|html|css))")


def ground(text: str, record: str) -> str:
    """Hard rule after the model check: drop any sentence naming a command or file the record never mentions."""
    rec = record.lower()
    out = []
    for ln in text.splitlines():
        keep = [s for s in re.split(r"(?<=[.!?])\s+", ln)
                if all((m.group(1) or m.group(2)).strip().lower() in rec for m in _SPAN.finditer(s))]
        if keep or not ln.strip():
            out.append(" ".join(keep))
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()


def verify(cfg: dict, profile: str, record: str, draft: dict) -> dict:
    """Second model pass: the model checks its own notes against the record."""
    body = {"handoff": draft["handoff"], "brief": draft["brief"],
            "lessons": [x["text"] for x in draft["lessons"]]}
    try:
        text = chat(cfg, profile, [{"role": "system", "content": VERIFY_PROMPT},
                                   {"role": "user", "content": f"RECORD:\n{record}\n\nDRAFT:\n{json.dumps(body)}"}])
    except OSError:
        return draft  # the rule check below still runs
    d = first_json(text, dict)
    if not isinstance(d, dict):
        return draft
    out = dict(draft)
    for k in ("handoff", "brief"):
        if isinstance(d.get(k), str) and d[k].strip() and draft[k]:
            out[k] = d[k].strip()[:6000]
    if isinstance(d.get("lessons"), list):
        kept = {str(x).strip() for x in d["lessons"]}
        out["lessons"] = [x for x in draft["lessons"] if x["text"] in kept]
    return out


def render_transcript(msgs: list, limit: int = 30_000) -> str:
    text = "\n".join(f"{m.get('role')}: {m.get('text', '')}" for m in msgs)
    # keep the start (the goal) and most of the end (where things were left)
    return text if len(text) <= limit else text[:5_000] + "\n[…middle omitted…]\n" + text[-(limit - 5_000):]


def parse_review(text: str) -> dict:
    d = first_json(text, dict) or {}
    hand, brief = d.get("handoff"), d.get("brief")
    return {"handoff": hand.strip()[:3000] if isinstance(hand, str) and hand.strip() else "",
            "brief": brief.strip()[:6000] if isinstance(brief, str) and brief.strip() else None,
            "lessons": _lessons(d.get("lessons") if isinstance(d.get("lessons"), list) else [])}


def review(cfg: dict, item: dict) -> dict:
    """One model call per closed session: better handoff, updated brief, pending lessons."""
    ep = store.read(item["episode"]) if item.get("episode") else None
    hist = history.load(item["history"]) if item.get("history") else None
    if not ep and not hist:
        raise ValueError("nothing to review")
    profile = (ep or {}).get("profile") or (hist or {}).get("profile") or "default"
    project = (ep or {}).get("project") or (hist or {}).get("project") or ""
    old = store.latest("brief", profile, project) if project else None
    record = "\n\n".join(x for x in [
        f"PROJECT BRIEF:\n{old['body'] if old else '(none yet)'}",
        f"SESSION SUMMARY:\n{ep['body'][:8000]}" if ep else "",
        f"CONVERSATION:\n{render_transcript(hist.get('transcript') or [])}" if hist else ""] if x)
    r = parse_review(chat(cfg, profile, [{"role": "system", "content": review_prompt(cfg)},
                                         {"role": "user", "content": record}]))
    # fact check: model pass (optional), then the hard rule against the full record
    if cfg["lessons"].get("verify", True) and (r["handoff"] or r["brief"] or r["lessons"]):
        r = verify(cfg, profile, record, r)
    full = "\n".join([(old or {}).get("body", ""), (ep or {}).get("body", ""),
                      *(m.get("text", "") for m in (hist or {}).get("transcript") or []),
                      *(e.get("args", "") for e in (hist or {}).get("events") or [])])
    r["handoff"] = ground(r["handoff"], full) if r["handoff"] else r["handoff"]
    r["brief"] = ground(r["brief"], full) or None if r["brief"] else r["brief"]
    r["lessons"] = [x for x in r["lessons"] if ground(x["text"], full) == x["text"]
                    and not generic(x["text"], cfg["lessons"].get("strictness", "balanced"))]
    if cfg["lessons"].get("strictness") == "very strict":
        r["lessons"] = r["lessons"][:1]
    by, source = f"{profile}@model", (ep or {}).get("id")
    # a newer session may have closed while this one waited in the queue: its notes win
    newer = bool(item.get("history")) and any(
        p.name > Path(item["history"]).name for p in history.hist_dir(profile, project).glob("*.json.gz"))
    if newer:
        r["handoff"] = r["brief"] = None
    if project and r["handoff"]:
        store.write(r["handoff"], "handoff", "profile/local", profile, project, source=source, created_by=by)
    if project and r["brief"] and r["brief"] != (old or {}).get("body"):
        store.write(r["brief"], "brief", "profile/local", profile, project, source=source, created_by=by)
    # already known (approved, pending or rejected, any scope): don't ask the user again
    known, norm = store.known(profile, project), store.norm
    r["lessons"] = [x for x in r["lessons"] if norm(x["text"]) not in known and not known.add(norm(x["text"]))]
    for les in r["lessons"]:
        scope = les["scope"]
        if scope.endswith("/local") and not project:
            scope = scope.replace("/local", "/global")
        if cfg["review"].get("track_sources", True) and scope.endswith("/local"):
            from . import care  # late: care is not needed by the CLI paths that import lessons
            les["tags"] = les["tags"] + care.source_tags(les["text"], project)
        store.write(les["text"], les["type"], scope, profile, project, status="pending",
                    importance=les["importance"], tags=les["tags"], source=source, created_by=f"{profile}@lessons")
    return r
