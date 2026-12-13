#!/usr/bin/env bash
# Installs ClaudeBrain for Claude Code (CLI + desktop app) on Linux and macOS (Windows: install-claude.ps1):
# venv + memory in ~/.claudebrain, daemon on 127.0.0.1:47812.
# Adds: MCP server "claudebrain" (user scope), hooks in ~/.claude/settings.json, /brain /review /remember.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
BRAIN="${CLAUDEBRAIN_HOME:-$HOME/.claudebrain}"
PORT="${CLAUDEBRAIN_PORT:-47812}"
CC="${CLAUDE_CONFIG_DIR:-$HOME/.claude}"

PYTHON="${PYTHON:-python3}"  # e.g. PYTHON=python3.12 bash install-claude.sh
"$PYTHON" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else "Python 3.11+ is required (macOS: brew install python@3.12, then PYTHON=python3.12)")'
command -v claude >/dev/null || { echo "claude (Claude Code CLI) not found on PATH"; exit 1; }
mkdir -p "$BRAIN/bin" && chmod 700 "$BRAIN"
[ -d "$BRAIN/venv" ] || "$PYTHON" -m venv "$BRAIN/venv"
"$BRAIN/venv/bin/pip" install -q -e "$HERE"
PY="$BRAIN/venv/bin/python"

# optional meaning search: CLAUDEBRAIN_EMBED=yes|no skips the question; no terminal means no
EMBED="${CLAUDEBRAIN_EMBED:-}"
if "$PY" -c 'import fastembed' 2>/dev/null; then
  EMBED=installed
elif [ -z "$EMBED" ] && [ -t 0 ]; then
  printf 'Install meaning search (fastembed, ~250 MB with its model; finds "connection hangs" for "socket timeout")? [y/N] '
  read -r EMBED || EMBED=no
fi
case "$EMBED" in
  [yY]*) "$BRAIN/venv/bin/pip" install -q fastembed && EMBED=yes || { echo "fastembed install failed: keyword search only"; EMBED=no; } ;;
  installed) ;;
  *) EMBED=no ;;
esac

# optional tray icon (opens the memory page, on/off): CLAUDEBRAIN_TRAY=yes|no skips the question
TRAY="${CLAUDEBRAIN_TRAY:-}"
if "$PY" -c 'import pystray, PIL' 2>/dev/null; then
  TRAY=installed
elif [ -z "$TRAY" ] && [ -t 0 ]; then
  printf 'Install the tray icon (pystray + pillow, ~10 MB; starts at login; GNOME needs the AppIndicator extension)? [y/N] '
  read -r TRAY || TRAY=no
fi
case "$TRAY" in
  [yY]*) "$BRAIN/venv/bin/pip" install -q pystray pillow && TRAY=yes || { echo "tray install failed: skipped"; TRAY=no; } ;;
  installed) ;;
  *) TRAY=no ;;
esac

# a daemon still running the old code would get requests from the new hooks: stop it, the next hook starts the new one
OLD="$("$PY" -c 'import json,sys; print(json.load(open(sys.argv[1]))["pid"])' "$BRAIN/run/daemon.json" 2>/dev/null || true)"
if [ -n "$OLD" ] && ps -p "$OLD" -o command= 2>/dev/null | grep -q claudebrain; then
  kill "$OLD" && echo "stopped the running claudebrain daemon (pid $OLD); the next Claude Code prompt starts the new one"
fi

if [ ! -f "$BRAIN/config.toml" ]; then
  sed "s|^port = [0-9]*|port = $PORT|" "$HERE/config.example.toml" > "$BRAIN/config.toml"
fi

# wrappers pin CLAUDEBRAIN_HOME; -P: never import from the current folder
printf '#!/bin/sh\nCLAUDEBRAIN_HOME="%s" exec "%s" -P -m claudebrain "$@"\n' "$BRAIN" "$PY" > "$BRAIN/bin/claudebrain"
printf '#!/bin/sh\nCLAUDEBRAIN_HOME="%s" exec "%s" -P -m claudebrain.claudecode\n' "$BRAIN" "$PY" > "$BRAIN/bin/claudebrain-hook"
printf '#!/bin/sh\nCLAUDEBRAIN_HOME="%s" exec "%s" -P -m claudebrain.mcp_stdio\n' "$BRAIN" "$PY" > "$BRAIN/bin/claudebrain-mcp"
chmod 755 "$BRAIN/bin/claudebrain" "$BRAIN/bin/claudebrain-hook" "$BRAIN/bin/claudebrain-mcp"

TOKEN="$("$BRAIN/bin/claudebrain" token)"
claude mcp remove -s user claudebrain >/dev/null 2>&1 || true
claude mcp add -s user -t http claudebrain "http://127.0.0.1:$PORT/mcp" -H "Authorization: Bearer $TOKEN"

"$PY" -m claudebrain.setup_claude --cc "$CC" --cli "$BRAIN/bin/claudebrain" --hook "$BRAIN/bin/claudebrain-hook" \
  --desktop-command "$BRAIN/bin/claudebrain-mcp"

if [ "$EMBED" = yes ]; then
  echo "downloading the embedding model (once)..."
  "$BRAIN/bin/claudebrain" rebuild || echo "model download failed: run \`$BRAIN/bin/claudebrain rebuild\` later"
fi

if [ "$TRAY" = yes ] || [ "$TRAY" = installed ]; then
  "$BRAIN/bin/claudebrain" tray --install || echo "tray setup failed: run \`$BRAIN/bin/claudebrain tray --install\` later"
fi

cat <<EOF
Installed ClaudeBrain for Claude Code.
  memory + venv : $BRAIN   (daemon on 127.0.0.1:$PORT)
  CLI           : $BRAIN/bin/claudebrain   
  MCP server    : claudebrain (user scope)   hooks: $CC/settings.json (backup: settings.json.bak-claudebrain)
  commands      : /brain /review /remember
  tray icon     : $TRAY   (later: $BRAIN/venv/bin/pip install pystray pillow && $BRAIN/bin/claudebrain tray --install)
  meaning search: $EMBED   (later: $BRAIN/venv/bin/pip install fastembed && $BRAIN/bin/claudebrain rebuild)

Background model (lessons, consolidation, review): Claude through the \`claude\` CLI and your Claude login
(Pro plan works, counts toward its usage limits). No API key needed.
EOF
