"""Config: ~/.claudebrain/config.toml merged over defaults."""
import copy
import json
import re
import os
import time
import tomllib
from pathlib import Path


def home() -> Path:
    return Path(os.environ.get("CLAUDEBRAIN_HOME") or Path.home() / ".claudebrain")


DEFAULTS = {
    "profiles": {},
    "agents": {"per_version": False},  # true: opus-4-8 and opus-5-5 are separate agents (`claudebrain agents version`)
    "recall": {
        "budget_tokens": 12000,
        "preferences_tokens": 1500,
        "brief_tokens": 2000,
        "handoff_tokens": 1500,
        "plan_tokens": 1500,
        "delta_tokens": 1500,      # memories added to a later message (the session block stays fixed)
        "fade_after_days": 30,     # never-used memories leave automatic recall only after this
        "mode": "core",            # core: a small block at session start, the rest fetched with the recall tool
        "core_tokens": 3000,
        "compact": True,           # one line per memory in the block; full text via recall(id=...)
        "compact_chars": 160,
        "shares": {"profile/local": 0.35, "shared/local": 0.25, "profile/global": 0.20, "shared/global": 0.20},
    },
    # folder "" = auto-detect marked drives; else this exact folder (set it with the page or `claudebrain sync --use`)
    "sync": {"enabled": True, "interval_minutes": 5, "drive_marker": ".claudebrain-root", "drive_dirs": [], "folder": "", "folder_id": ""},
    "daemon": {"port": 47812, "idle_timeout_minutes": 30, "notify": True},
    "lessons": {"idle_seconds": 120, "model": "", "verify": True, "strictness": "balanced", "custom_prompt": "",
                "claude_cli": True},  # background jobs ask Claude through the `claude` CLI (your login)
    # used only if `fastembed` is installed; otherwise recall stays keyword-only
    "embed": {"enabled": True, "model": "BAAI/bge-small-en-v1.5", "min_similarity": 0.6},
    # merge near-duplicate memories (model call, result pending until you approve)
    "consolidate": {"enabled": True, "every_hours": 24, "similarity": 0.9, "max_pairs": 5},
    # doubtful approved memories go back to review (pending), never deleted
    "review": {"wrong_limit": 3, "sweep_minutes": 60, "track_sources": True, "check_contradictions": True},
    # measure: some sessions run without recall, to compare (off by default)
    "measure": {"ab_enabled": False, "ab_off": 1, "ab_of": 5},
    # adapt: memories shown often but never used leave the start block; low use shrinks the block
    "adapt": {"enabled": True, "demote_after_shown": 8, "target_use_rate": 0.2, "min_tokens": 1000},
    # just-in-time: a rule about a file or command is shown right before a tool call touches it
    "jit": {"enabled": True, "max_per_call": 2, "skip_in_block": False},
    # promote: a memory used many times and never wrong is proposed for CLAUDE.md
    "promote": {"enabled": True, "after_uses": 10, "retire": True},
    "digest": {"enabled": True, "every_days": 7},
    # dated export zip every N days (0 = off); keep the newest `keep` zips (0 = all); dir "" = ~/.claudebrain/backups
    "backup": {"every_days": 7, "keep": 8, "dir": ""},
    # on/off: off (until a time, 0 = until turned on) pauses every part except the keep_* ones.
    # projects: mode all | only | except; outside the chosen projects only undo runs (if keep_undo).
    "switch": {"off": False, "until": 0, "undo": True, "mode": "all", "projects": [],
               "keep_start": False, "keep_prompt": False, "keep_fixes": False, "keep_jit": False,
               "keep_record": False, "keep_tools": False, "keep_undo": True},
    # Claude Desktop chat: its own memory (~/.claudebrain/desktop), and two read-only views across
    "desktop": {"enabled": True, "reads_code": False, "code_reads": False},
}

PARTS = ("start", "prompt", "fixes", "jit", "record", "tools", "undo")


def paused(cfg: dict) -> bool:
    sw = cfg["switch"]
    return bool(sw["off"]) and (not sw["until"] or time.time() < float(sw["until"]))


def project_on(cfg: dict, key: str) -> bool:
    """Is ClaudeBrain active in this project (Projects mode)? "" = no project known yet."""
    sw = cfg["switch"]
    return sw["mode"] == "all" or (key in sw["projects"]) == (sw["mode"] == "only")


def active(cfg: dict, part: str, key: str | None = None) -> bool:
    """One part (PARTS) right now: the main switch, then the project choice (key None = not project-bound)."""
    sw = cfg["switch"]
    if part == "undo" and not sw["undo"]:
        return False
    if paused(cfg) and not sw[f"keep_{part}"]:
        return False
    return key is None or project_on(cfg, key) or (part == "undo" and sw["keep_undo"])


def load() -> dict:
    cfg = copy.deepcopy(DEFAULTS)
    p = home() / "config.toml"
    if p.exists():
        with open(p, "rb") as f:
            for k, v in tomllib.load(f).items():
                cfg[k] = {**cfg.get(k, {}), **v} if isinstance(v, dict) else v
    return cfg


def profile_for(cfg: dict, model: str) -> str:
    """Map a Claude model id to a profile (= one agent: its own local + global memory; shared/* is common).
    One profile per family (opus, sonnet, haiku, …), so a version upgrade keeps the memory.
    An id that isn't claude-<family>… gets 'default'."""
    model = model.split("[")[0]  # claude-opus-5-5[1m]: the long-context tag is not part of the agent
    for name, p in cfg["profiles"].items():
        if model in p.get("match", []) or f"claude/{model}" in p.get("match", []) or model == name:
            return name
    # family: claude-opus-5-5 -> opus; per version: -> opus-5-5 (a date suffix like -20260101 is dropped)
    pat = r"claude-([a-z]+(?:-\d{1,2}(?!\d))*)" if cfg.get("agents", {}).get("per_version") else r"claude-([a-z]+)"
    fam = re.match(pat, model)
    return fam.group(1) if fam else "default"


def set_switch(off: bool, minutes: float = 0) -> dict:
    """The main switch (header, tray, `claudebrain off 2h`): off for `minutes`, 0 = until turned back on."""
    set_value("switch", "off", bool(off))
    set_value("switch", "until", round(time.time() + minutes * 60) if off and minutes > 0 else 0)
    return switch_state()


def set_project(key: str, on: bool) -> None:
    """Switch ClaudeBrain on or off for one project. In mode all, switching one off moves to mode except."""
    sw = load()["switch"]
    mode = "except" if sw["mode"] == "all" and not on else sw["mode"]
    chosen = set(sw["projects"])
    # only: the list is what's on; except: the list is what's off
    (chosen.add if on == (mode == "only") else chosen.discard)(key)
    save_settings([{"section": "switch", "key": "mode", "value": mode},
                   {"section": "switch", "key": "projects", "value": sorted(chosen)}])


def switch_state(cfg: dict | None = None) -> dict:
    cfg = cfg or load()
    return {"off": paused(cfg), "until": cfg["switch"]["until"] if paused(cfg) else 0}


def set_per_version(on: bool) -> None:
    set_value("agents", "per_version", on)


# What the memory page lets you change: (category, section, key, kind, label, help, limits).
# kind: bool | int | float | str | list (of strings) | choice. Anything else stays config.toml-only.
SETTINGS = [
    ("On/Off", "switch", "undo", "bool", "Undo copies",
     "Copy files before Claude edits them, so /brain undo can put them back. Off: no copies at all.", None),
    ("On/Off", "switch", "keep_undo", "bool", "While off: keep undo copies",
     "Also applies outside the projects you chose.", None),
    ("On/Off", "switch", "keep_start", "bool", "While off: keep the memory block at session start", "", None),
    ("On/Off", "switch", "keep_prompt", "bool", "While off: keep memories added to each message", "", None),
    ("On/Off", "switch", "keep_fixes", "bool", "While off: keep known fixes after a failed command", "", None),
    ("On/Off", "switch", "keep_jit", "bool", "While off: keep just-in-time rules", "", None),
    ("On/Off", "switch", "keep_record", "bool", "While off: keep recording sessions (lessons, history)", "", None),
    ("On/Off", "switch", "keep_tools", "bool", "While off: keep the memory tools",
     "Off: recall, remember and the other tools answer that ClaudeBrain is paused.", None),
    ("On/Off", "switch", "mode", "choice", "Projects",
     "all: every project. only: just the projects switched on in the Projects tab. "
     "except: every project but the ones switched off there.", ("all", "only", "except")),
    ("On/Off", "switch", "projects", "list", "Chosen projects (keys)",
     "Set from the Projects tab. Global memories made in other projects stay out of recall.", None),
    ("Desktop chat", "desktop", "enabled", "bool", "Desktop chat memory",
     "Claude Desktop's chat tab gets its own memory. Off: its memory tools answer that it is off.", None),
    ("Desktop chat", "desktop", "reads_code", "bool", "Desktop can read Claude Code memories",
     "Read-only: Desktop's recall also searches Claude Code's approved memories.", None),
    ("Desktop chat", "desktop", "code_reads", "bool", "Claude Code can read Desktop memories",
     "Read-only: Desktop memories can show up in Claude Code's recall.", None),
    ("Memory & recall", "recall", "budget_tokens", "int", "Memory block size (tokens)",
     "How much memory goes into each session start. Bigger = more context, more usage.", (1000, 100000)),
    ("Memory & recall", "recall", "preferences_tokens", "int", "Preferences budget (tokens)",
     "Room for your preferences inside the memory block.", (0, 20000)),
    ("Memory & recall", "recall", "delta_tokens", "int", "Memories added per prompt (tokens)",
     "New relevant memories added to a later prompt.", (0, 20000)),
    ("Memory & recall", "agents", "per_version", "bool", "One agent per model version",
     "Off: opus, sonnet, haiku each have one memory. On: opus-4-8 and opus-5-5 are separate.", None),
    ("Memory & recall", "recall", "mode", "choice", "Session start",
     "core: a small block (rules, handoff, top memories); Claude fetches more with the recall tool when needed. "
     "full: everything relevant up front (uses more tokens).", ["core", "full"]),
    ("Memory & recall", "recall", "core_tokens", "int", "Core block size (tokens)",
     "Used when session start is core.", (500, 20000)),
    ("Memory & recall", "recall", "compact", "bool", "One line per memory",
     "Long memories are cut to one line in the block; Claude reads the full text with recall(id).", None),
    ("Memory & recall", "recall", "compact_chars", "int", "One-line length (characters)", "", (60, 1000)),
    ("Memory & recall", "jit", "enabled", "bool", "Just-in-time rules",
     "Right before a tool call touches a file or runs a command a memory is about, show that memory. Never blocks anything.", None),
    ("Memory & recall", "jit", "max_per_call", "int", "Just-in-time notes per tool call", "", (1, 5)),
    ("Memory & recall", "jit", "skip_in_block", "bool", "Leave just-in-time rules out of the start block",
     "Saves tokens: rules about a file or command only appear when it is touched.", None),
    ("Measure & adapt", "measure", "ab_enabled", "bool", "Compare with and without memory",
     "Some sessions start with no memory at all, chosen at random; Health compares errors and corrections.", None),
    ("Measure & adapt", "measure", "ab_off", "int", "Sessions without memory (N)", "N in every M sessions.", (1, 100)),
    ("Measure & adapt", "measure", "ab_of", "int", "Out of (M)", "", (2, 100)),
    ("Measure & adapt", "adapt", "enabled", "bool", "Adapt to usage",
     "Memories shown often but never used leave the start block, and the block shrinks when little of it gets used.", None),
    ("Measure & adapt", "adapt", "demote_after_shown", "int", "Leave the start block after shown (times, never used)",
     "Still found by the recall tool and per-prompt updates.", (2, 1000)),
    ("Measure & adapt", "adapt", "target_use_rate", "float", "Target use rate",
     "Below this share of shown memories being used (last 30 days), the block shrinks.", (0.01, 1.0)),
    ("Measure & adapt", "adapt", "min_tokens", "int", "Smallest block (tokens)", "", (200, 20000)),
    ("Lesson quality", "lessons", "strictness", "choice", "How picky lesson extraction is",
     "Below: the rules Claude gets for each level (read-only). Pick custom to write your own.",
     ["relaxed", "balanced", "strict", "very strict", "custom"]),
    ("Lesson quality", "lessons", "custom_prompt", "text", "Your lesson rules (custom)",
     "Used when the level above is custom; empty falls back to balanced. Keep the JSON answer format the prompt asks for.", None),
    ("Lesson quality", "review", "check_contradictions", "bool", "Warn about contradictions",
     "When a new memory seems to contradict an approved one, say so at once.", None),
    ("Lesson quality", "review", "track_sources", "bool", "Tie memories to their files",
     "A memory that names a file or identifier goes back to review when that file is gone or no longer has it.", None),
    ("Lesson quality", "promote", "enabled", "bool", "Propose CLAUDE.md for proven memories",
     "A memory used many times and never marked wrong is offered for CLAUDE.md.", None),
    ("Lesson quality", "promote", "after_uses", "int", "Proven after (uses)", "", (2, 1000)),
    ("Lesson quality", "promote", "retire", "bool", "Leave recall once in CLAUDE.md",
     "CLAUDE.md already loads it every session, so recall stops repeating it.", None),
    ("Notifications & daemon", "digest", "enabled", "bool", "Weekly review digest",
     "A short summary (new, stale, contradictions, proven) on the Review tab and as a popup.", None),
    ("Notifications & daemon", "digest", "every_days", "int", "Digest every (days)", "", (1, 60)),
    ("Review & cleanup", "review", "wrong_limit", "int", "Wrong marks before review",
     "After Claude marks a memory wrong this many times, it goes back to your review.", (1, 100)),
    ("Review & cleanup", "recall", "fade_after_days", "int", "Unused memory goes to review after (days)",
     "A memory shown 5+ times and never used goes back to review after this many days.", (1, 3650)),
    ("Review & cleanup", "review", "sweep_minutes", "int", "Check for stale memories every (minutes)",
     "How often the daemon looks for expired, wrong or unused memories.", (5, 10080)),
    ("Review & cleanup", "consolidate", "enabled", "bool", "Propose merges of near-duplicates",
     "Claude proposes merged memories when idle; merges wait for your approval.", None),
    ("Review & cleanup", "consolidate", "every_hours", "int", "Merge proposals every (hours)", "", (1, 720)),
    ("Background jobs", "lessons", "claude_cli", "bool", "Use Claude for background jobs",
     "Handoffs, project briefs and lessons via `claude -p` and your login. Off saves usage.", None),
    ("Background jobs", "lessons", "model", "str", "Model for background jobs",
     "Empty = the model of your last session. E.g. claude-haiku-5-5 to save usage.", None),
    ("Background jobs", "lessons", "idle_seconds", "int", "Wait after your last activity (seconds)",
     "Background jobs only run when you are idle this long.", (10, 86400)),
    ("Background jobs", "lessons", "verify", "bool", "Fact-check summaries",
     "A second call removes claims the session does not back. Off = less usage, more mistakes.", None),
    ("Search", "embed", "enabled", "bool", "Meaning search",
     "Uses fastembed if installed (finds \"connection hangs\" for \"socket timeout\").", None),
    ("Search", "embed", "min_similarity", "float", "Meaning search strictness",
     "0.5 finds more, 0.8 finds only close matches.", (0.1, 0.99)),
    ("Sync & backup", "sync", "interval_minutes", "int", "Pendrive sync every (minutes)", "", (1, 1440)),
    ("Sync & backup", "sync", "enabled", "bool", "Sync on",
     "Off: memory stays on this machine. Turned off by a reset; turning it on pulls memories from the sync folder.", None),
    ("Sync & backup", "sync", "drive_dirs", "list", "Extra places to look (auto mode)",
     "Only when no sync folder is chosen above: more folders to check for a sync marker, one per line.", None),
    ("Sync & backup", "backup", "every_days", "int", "Backup every (days)", "0 turns automatic backups off.", (0, 365)),
    ("Sync & backup", "backup", "keep", "int", "Backups to keep", "0 keeps all of them.", (0, 1000)),
    ("Sync & backup", "backup", "dir", "str", "Backup folder", "Empty = ~/.claudebrain/backups.", None),
    ("Notifications & daemon", "daemon", "notify", "bool", "Desktop popups",
     "A popup when a background job starts and ends, and when memories go back to review.", None),
    ("Notifications & daemon", "daemon", "idle_timeout_minutes", "int", "Stop the daemon after idle (minutes)",
     "The next Claude Code prompt starts it again.", (1, 1440)),
    ("Advanced", "recall", "brief_tokens", "int", "Project brief size (tokens)", "", (0, 20000)),
    ("Advanced", "recall", "handoff_tokens", "int", "Last-session note size (tokens)", "", (0, 20000)),
    ("Advanced", "recall", "plan_tokens", "int", "Saved plan size (tokens)", "", (0, 20000)),
    ("Advanced", "consolidate", "similarity", "float", "Merge similarity threshold",
     "How alike two memories must be before a merge is proposed.", (0.5, 0.999)),
    ("Advanced", "consolidate", "max_pairs", "int", "Merges proposed per run", "", (1, 100)),
    ("Advanced", "embed", "model", "str", "Embedding model",
     "A fastembed model name. Changing it re-embeds every memory.", None),
    ("Advanced", "sync", "drive_marker", "str", "Pendrive marker file",
     "The file that marks a drive as the sync bridge. Change only if you know why.", None),
]


def check_value(kind: str, value, limits):
    """The value converted to `kind`, or ValueError. Strings stay on one line so config.toml stays valid."""
    if kind == "bool":
        if not isinstance(value, bool):
            raise ValueError("must be true or false")
        return value
    if kind in ("int", "float"):
        try:
            v = int(value) if kind == "int" and float(value) == int(float(value)) else float(value)
        except (TypeError, ValueError):
            raise ValueError("must be a number") from None
        if kind == "int" and not isinstance(v, int):
            raise ValueError("must be a whole number")
        if limits and not limits[0] <= v <= limits[1]:
            raise ValueError(f"must be between {limits[0]} and {limits[1]}")
        return v
    if kind == "choice":
        if value not in (limits or []):
            raise ValueError("must be one of: " + ", ".join(limits or []))
        return value
    if kind == "text":  # multi-line (a prompt); JSON-escaped in config.toml, so the file stays valid
        v = str(value if value is not None else "").strip()
        if len(v) > 8000:
            raise ValueError("at most 8000 characters")
        return v
    if kind == "list":
        items = value if isinstance(value, list) else str(value or "").splitlines()
        return [check_value("str", x, None) for x in items if str(x).strip()]
    v = str(value if value is not None else "").strip()
    if "\n" in v or "\r" in v or len(v) > 500:
        raise ValueError("must be one line")
    return v


def _toml(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    return json.dumps(v, ensure_ascii=False)  # str and list of str: JSON strings are valid TOML basic strings


def set_value(section: str, key: str, value) -> None:
    """Set one key in config.toml, keeping the rest of the file (comments too) as written."""
    p = home() / "config.toml"
    s = p.read_text(encoding="utf-8") if p.exists() else ""
    line = f"{key} = {_toml(value)}"
    head = re.search(rf"(?m)^\[{re.escape(section)}\][ \t]*(#.*)?$", s)
    if not head:
        s = s.rstrip("\n") + ("\n\n" if s.strip() else "") + f"[{section}]\n{line}\n"
    else:
        nxt = re.search(r"(?m)^\[", s[head.end():])
        end = head.end() + (nxt.start() if nxt else len(s) - head.end())
        body = s[head.end():end]
        pat = rf"(?m)^[ \t]*{re.escape(key)}[ \t]*=.*$"
        body = re.sub(pat, lambda m: line, body, count=1) if re.search(pat, body) else "\n" + line + body
        s = s[:head.end()] + body + s[end:]
    tomllib.loads(s)  # never write a file the daemon could not read
    home().mkdir(parents=True, exist_ok=True)
    p.write_text(s, encoding="utf-8")


def settings_view() -> dict:
    cfg = load()
    return {"settings": [{"category": c, "section": sec, "key": k, "kind": kind, "label": lab, "help": h,
                          "limits": lim, "value": cfg[sec][k], "default": DEFAULTS[sec][k]}
                         for c, sec, k, kind, lab, h, lim in SETTINGS],
            "file": str(home() / "config.toml"), "port": cfg["daemon"]["port"],
            "previews": {"lessons.strictness": __import__("claudebrain.lessons", fromlist=["x"]).STRICTNESS}}


def save_settings(changes: list) -> dict:
    """[{section, key, value}] -> written to config.toml after every value checks out (all or nothing)."""
    known = {(sec, k): (kind, lim) for _, sec, k, kind, _, _, lim in SETTINGS}
    done = []
    for ch in changes:
        sk = (str(ch.get("section")), str(ch.get("key")))
        if sk not in known:
            raise ValueError(f"{sk[0]}.{sk[1]} can't be changed here")
        try:
            done.append((*sk, check_value(*known[sk][:1], ch.get("value"), known[sk][1])))
        except ValueError as e:
            raise ValueError(f"{sk[1]}: {e}") from None
    for sec, k, v in done:
        set_value(sec, k, v)
    return {sec: {k: v for s2, k, v in done if s2 == sec} for sec in {d[0] for d in done}}


def model_name(cfg: dict, profile: str) -> str:
    # last_model: the chat model the latest session used (set by the daemon, never written to disk)
    return (cfg["profiles"].get(profile, {}).get("model") or cfg["lessons"]["model"]
            or cfg["lessons"].get("last_model") or profile)
