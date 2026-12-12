"""Config: ~/.claudebrain/config.toml merged over defaults."""
import copy
import re
import os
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
        "shares": {"profile/local": 0.35, "shared/local": 0.25, "profile/global": 0.20, "shared/global": 0.20},
    },
    "sync": {"interval_minutes": 5, "drive_marker": ".claudebrain-root", "drive_dirs": []},
    "daemon": {"port": 47812, "idle_timeout_minutes": 30, "notify": True},
    "lessons": {"idle_seconds": 120, "model": "", "verify": True,
                "claude_cli": True},  # background jobs ask Claude through the `claude` CLI (your login)
    # meaning search: used only if `fastembed` is installed; otherwise recall stays keyword-only
    "embed": {"enabled": True, "model": "BAAI/bge-small-en-v1.5", "min_similarity": 0.6},
    # merge near-duplicate memories (model call, result pending until you approve)
    "consolidate": {"enabled": True, "every_hours": 24, "similarity": 0.9, "max_pairs": 5},
    # doubtful approved memories go back to review (pending), never deleted
    "review": {"wrong_limit": 3, "sweep_minutes": 60},
    # dated export zip every N days (0 = off); keep the newest `keep` zips (0 = all); dir "" = ~/.claudebrain/backups
    "backup": {"every_days": 7, "keep": 8, "dir": ""},
}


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


def set_per_version(on: bool) -> None:
    """Flip [agents] per_version in config.toml, keeping the rest of the file as written."""
    p = home() / "config.toml"
    s = p.read_text() if p.exists() else ""
    line = f"per_version = {'true' if on else 'false'}"
    if re.search(r"(?m)^\s*per_version\s*=.*$", s):
        s = re.sub(r"(?m)^\s*per_version\s*=.*$", line, s, count=1)
    elif re.search(r"(?m)^\[agents\]", s):
        s = re.sub(r"(?m)^\[agents\].*$", lambda m: m.group(0) + "\n" + line, s, count=1)
    else:
        s = s.rstrip("\n") + f"\n\n[agents]\n{line}\n"
    p.write_text(s)


def model_name(cfg: dict, profile: str) -> str:
    # last_model: the chat model the latest session used (set by the daemon, never written to disk)
    return (cfg["profiles"].get(profile, {}).get("model") or cfg["lessons"]["model"]
            or cfg["lessons"].get("last_model") or profile)
