"""Installer step shared by install-claude.sh (Linux, macOS) and install-claude.ps1 (Windows):
slash commands, hooks in Claude Code's settings.json, and the MCP server in Claude Desktop's config.
Existing settings are kept; each file is backed up once, before the first change.

python -m claudebrain.setup_claude --cc DIR --cli CMD --hook CMD --desktop-command CMD [--desktop-home DIR]
--desktop-home: the command is python itself (Windows); run claudebrain.mcp_stdio with CLAUDEBRAIN_HOME=DIR.
No JSON arguments: Windows PowerShell 5.1 strips the quotes inside them.
"""
import argparse
import json
import os
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent  # the source folder (the installers use an editable install)
EVENTS = ("SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "PostToolUseFailure",
          "Stop", "PreCompact", "SessionEnd")
MATCHER = "Edit|Write|MultiEdit|NotebookEdit|Bash|mcp__claudebrain__.*"  # undo copies; our MCP tools name the session


def _backup(p: Path) -> None:
    b = p.with_name(p.name + ".bak-claudebrain")
    if p.exists() and not b.exists():  # first install only
        shutil.copy2(p, b)


def _load(p: Path) -> dict:
    text = p.read_text(encoding="utf-8") if p.exists() else ""
    return json.loads(text) if text.strip() else {}


def _save(p: Path, s: dict) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(s, indent=2) + "\n", encoding="utf-8")


def commands(cc: Path, cli: str) -> None:
    """/brain /review /remember. Claude Code runs !`...` only for tools the command allows."""
    (cc / "commands").mkdir(parents=True, exist_ok=True)
    for f in sorted((HERE / "commands").glob("*.md")):
        text = f.read_text(encoding="utf-8").replace('"{{PY}}" -m claudebrain', cli)
        text = text.replace("---\n", f"---\nallowed-tools: Bash({cli}:*)\n", 1)
        (cc / "commands" / f.name).write_text(text, encoding="utf-8")


def settings(cc: Path, hook: str) -> None:
    p = cc / "settings.json"
    _backup(p)
    s = _load(p)
    hooks = s.setdefault("hooks", {})
    for ev in EVENTS:
        entry = {"hooks": [{"type": "command", "command": hook, "timeout": 60}]}
        if ev == "PreToolUse":
            entry["matcher"] = MATCHER
        ours = [e for e in hooks.get(ev, []) if any(h.get("command") == hook for h in e.get("hooks", []))]
        if not ours:
            hooks.setdefault(ev, []).append(entry)
        elif "matcher" in entry:
            ours[0]["matcher"] = MATCHER  # re-install brings an older matcher up to date
    _save(p, s)


def desktop_dir() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library/Application Support/Claude"
    if os.name == "nt":
        return Path(os.environ.get("APPDATA") or Path.home() / "AppData/Roaming") / "Claude"
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "Claude"


def desktop(command: str, args: list, env: dict, where: Path | None = None) -> Path | None:
    """Claude Desktop's Chat tab: no hooks there, only a stdio MCP server (global memory)."""
    d = where or desktop_dir()
    if not d.is_dir():
        return None
    p = d / "claude_desktop_config.json"
    _backup(p)
    s = _load(p)
    s.setdefault("mcpServers", {})["claudebrain"] = {"command": command, "args": args} | ({"env": env} if env else {})
    _save(p, s)
    return p


def main(argv=None) -> None:
    a = argparse.ArgumentParser(prog="claudebrain.setup_claude")
    a.add_argument("--cc", type=Path, required=True)
    a.add_argument("--cli", required=True)
    a.add_argument("--hook", required=True)
    a.add_argument("--desktop-command", required=True)
    a.add_argument("--desktop-home")
    o = a.parse_args(argv)
    commands(o.cc, o.cli)
    settings(o.cc, o.hook)
    py = ["-P", "-m", "claudebrain.mcp_stdio"] if o.desktop_home else []
    p = desktop(o.desktop_command, py, {"CLAUDEBRAIN_HOME": o.desktop_home} if o.desktop_home else {})
    print(f"Claude Desktop Chat tab: MCP server claudebrain added to {p} (restart Claude Desktop)" if p
          else "Claude Desktop not found (or never opened): skipped the Chat tab; open it once, then run the installer again")


if __name__ == "__main__":
    main()
