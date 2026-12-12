# ClaudeBrain

Long-term memory for **Claude Code** (the CLI and the Code tab of Claude Desktop), and memory tools for the
Claude Desktop Chat tab. Claude remembers your projects, preferences and past mistakes across sessions, learns
lessons you approve, and can undo its own file changes without git.

It works with Claude only: Claude Code, Claude Desktop and the `claude` CLI. No other agent or model.
Guide: [HOW_TO_USE.md](HOW_TO_USE.md) · design: [SPEC.md](SPEC.md) · visual overview: [index.html](index.html) · simulated session: [walkthrough.html](walkthrough.html).

## What it is

Not a new agent and not a wrapper: Claude Code keeps running the loop. ClaudeBrain adds:
- **hooks** (`claudebrain/claudecode.py`): Claude Code runs them on each session start, prompt, tool call, reply and compaction;
- a **daemon** (`claudebrain serve`): a local service on `127.0.0.1:47812` with a token; it stores memory, builds recall,
  keeps undo copies and runs background jobs. It talks HTTP to the hooks and MCP to Claude;
- an **MCP server** `claudebrain`: tools for Claude (`recall`, `remember`, `search_history`, `read_session`, tasks);
- a **CLI** `claudebrain`, the `/brain`, `/review`, `/remember` commands and a memory page (`claudebrain ui`).

**Why use it:**
- **Memory across sessions:** each session starts with the project brief, the last session's handoff, open tasks,
  your preferences and relevant memories; no re-explaining.
- **Lessons you approve:** after a session, Claude reviews it and proposes 0–3 lessons; nothing is recalled until you approve it.
- **Undo without git:** `/brain undo` puts back Claude's file changes, even ones made through bash.
- **Fact check:** a draft handoff or lesson loses any claim the session record does not back.
- **Private:** memory stays on your machine (optional pendrive sync). Background jobs go to Claude with your own login.

**Weak spot:** memory is only as good as the summaries; the fact check and your review reduce mistakes but do not remove them.

## Three memories, one per agent

Each Claude model is its own **agent** (profile by family: `opus`, `sonnet`, `haiku`, `fable`, `mythos`, … — any
`claude-<family>-…` id is picked up on its own; a version upgrade keeps the memory; a `[1m]` long-context tag is ignored). Every agent has its own Local and Global memory; Shared memory is common to all agents, so several agents
working in one project see the same project facts, fixes and tasks.

| Memory | Scope on disk | Who sees it |
|---|---|---|
| **Local** | `profile/local` | one agent (Claude model), this project: its handoff, brief, history, lessons |
| **Global** | `profile/global` | one agent, every project: how this model should work |
| **Shared** | `shared/local` (this project), `shared/global` (you) | every agent: project facts, fixes, tasks, your preferences |

Recall searches all of them: this agent's Local, Shared (project), this agent's Global, Shared (you). The hooks read
the model from the session transcript. A brand-new session has no reply yet: the agent comes from `claude --model`
(Linux, macOS), else the agent last seen. If Claude's first reply shows another model, the memory for the right agent is sent
with your next prompt and replaces the first block. Rule of thumb for lessons: facts about the project or you go to Shared; how a model behaves, to its profile.
`[profiles]` in config.toml can map models elsewhere (e.g. one profile for two families).
All versions of a family share one agent (Opus 4.8 and 5.5 → `opus`), so an upgrade keeps its memory. To split them,
run `claudebrain agents version` (or `/brain agents version`): agents become `opus-4-8`, `opus-5-5`, …; `family`
switches back. Memory already saved stays in the folder it was written to.

## Requirements

- Python 3.11+ (standard library only; `fastembed` is optional for meaning search)
- Claude Code with the `claude` CLI logged in (a Pro plan is enough; no API key)
- Optional: Claude Desktop, for the Chat tab tools
- Windows: Git for Windows (Claude Code needs it)

## Quick start

```bash
git clone https://github.com/NakshatraSirohi/ClaudeBrain.git
cd ClaudeBrain
bash install-claude.sh          # Linux, macOS (Windows: see below)
claude                          # start Claude Code in any project; memory is on
```
Inside Claude Code, try `/brain status`, `/remember <a fact>` and `/review`.
Extra download (optional): meaning search needs `~/.claudebrain/venv/bin/pip install fastembed`, then
`claudebrain rebuild`; the first run downloads a ~70 MB embedding model into `~/.claudebrain/cache/models`.

## Install (Linux, macOS, Windows)

```bash
# Linux, macOS
bash install-claude.sh
```
```powershell
# Windows (PowerShell; Claude Code on Windows needs Git for Windows)
powershell -ExecutionPolicy Bypass -File install-claude.ps1
```
On macOS, if `python3` is older than 3.11: `brew install python@3.12`, then `PYTHON=python3.12 bash install-claude.sh`.
On Windows, get Python from python.org (tick "Add to PATH") or `winget install Python.Python.3.12`.
Needs Python 3.11+ and the `claude` CLI logged in (a Pro plan is enough; no API key). It installs:

| What | Where |
|---|---|
| venv + memory | `~/.claudebrain/` |
| daemon | `127.0.0.1:47812`, started by the hooks, stops itself when idle |
| CLI wrappers | `~/.claudebrain/bin/claudebrain` (CLI), `claudebrain-hook`, `claudebrain-mcp` |
| MCP server `claudebrain` | Claude Code, user scope (HTTP + token) |
| hooks | `~/.claude/settings.json` (backup: `settings.json.bak-claudebrain`; your other hooks are kept) |
| commands | `/brain`, `/review`, `/remember` in `~/.claude/commands/` |
| Chat tab | `claudebrain` in `claude_desktop_config.json` (backup `.bak-claudebrain`); restart Claude Desktop |

Uninstall: remove the `claudebrain-hook` entries from `~/.claude/settings.json` (or restore the backup),
`claude mcp remove -s user claudebrain`, delete the three command files and the `claudebrain` entry in
`claude_desktop_config.json`. Memory stays in `~/.claudebrain/` until you delete it.

Add `~/.claudebrain/bin` to your `PATH` to type `claudebrain …`; otherwise use the full path.

## Where it works

| Place | What you get |
|---|---|
| Claude Code CLI, Claude Desktop **Code** tab | everything: memory at start, recording, lessons, handoffs, undo, MCP tools, commands |
| Claude Desktop **Chat** tab | MCP tools only (`recall`, `remember`, history search), **global memory only**; Claude is told to recall at the start of a chat. Chats are not recorded (the Chat tab runs no hooks), so they give no lessons or handoffs |

Hooks (all one script, `claudebrain/claudecode.py`; each calls the daemon's HTTP API and never blocks Claude Code):

| Hook | Does |
|---|---|
| SessionStart | starts the daemon if needed; adds the memory block (`/api/context`) |
| UserPromptSubmit | records your prompt; adds memories new for it. A `/brain`, `/review` or `/remember` turn is left out entirely (prompt, tool calls, reply) |
| PreToolUse (Edit, Write, MultiEdit, NotebookEdit, Bash) | undo copy of what the call may change (`/api/checkpoint`) |
| PostToolUse / PostToolUseFailure | logs the call (`/api/event`); known fixes for the error and notes about the file go back to Claude |
| Stop | records the reply and which Claude model ran |
| PreCompact, SessionEnd | closes the episode (`/api/end`): handoff note, history archive, queued lesson job |

## Background jobs (Claude only, no API key)

Session reviews (better handoff, project brief, lessons), merging duplicate memories and the fact check need a model.
They run `claude -p` with your Claude login: a Pro plan works, and each job counts toward its usage limits (about one
call per finished session, two with the fact check, plus an occasional merge). These calls get no tools, no MCP
servers, no settings and no saved session, so the hooks never record them.

- Model: the one your latest session ran, unless `[lessons] model` in `~/.claudebrain/config.toml` pins one.
- `claude_cli = false` turns it off: memory, recall, search, undo and the plain handoff note still work; jobs wait in a queue.

There is no second model and no non-chat model.

## Commands

In Claude Code (Code tab or CLI): `/brain status`, `/review`, `/brain approve <id>`, `/brain reject <id>`
(also works on an approved memory: the short id recall shows), `/remember <text>`, `/brain end`.
Continuity: `/brain brief`, `/brain handoff`, `/brain plan` (the last plan you accepted in plan mode), `/brain history <words>`, `/brain history --session <id>`.
Tasks: `/brain tasks`, `/brain tasks add <text>`, `/brain tasks done <id>` (Claude has `task_add` / `task_done` too).
Agents: `/brain agents` (show), `/brain agents version` (one agent per model version), `/brain agents family` (default).
Project identity: `/brain relink [key]`, `/brain same`, `/brain fork`. Backups: `/brain sync`, `/brain export`, `/brain import <zip> --dry-run`.

Undo (no git needed): `/brain undo` puts back Claude's last file change, `--all` the whole session, `--list` shows
steps, `--dry-run` previews. Copies live in `~/.claudebrain/checkpoints/` (local, kept 14 days). Covers
Edit/Write/MultiEdit/NotebookEdit and, best effort, bash `rm mv cp sed -i truncate tee > >>`. Not covered (shown as
warnings): scripts and programs (`python x.py`, `make`), variables / `$(...)`, `find -delete`, `xargs`, git commands,
files > 20 MB, directories > 50 MB / 2000 files. A file you changed after Claude's step is skipped unless `--force`.

In a terminal: `claudebrain review` (interactive), `claudebrain brief --edit`, `claudebrain handoff --edit`, and the
same commands as above. Memory page: `claudebrain ui` (search, approve, reject, edit, re-scope).
Meaning search (optional): `~/.claudebrain/venv/bin/pip install fastembed` (Windows: `%USERPROFILE%\.claudebrain\venv\Scripts\pip.exe install fastembed`), then `claudebrain rebuild`.
Merging duplicates: proposed when idle (once a day); `claudebrain consolidate` runs it now.
Pendrive, once: `claudebrain init-drive <DRIVE>` (Linux `/run/media/$USER/<NAME>`, macOS `/Volumes/<NAME>`, Windows `E:\`). One FAT32/exFAT drive works across all three.
Windows CLI: `%USERPROFILE%\.claudebrain\bin\claudebrain.cmd`. Full per-system guide: [HOW_TO_USE.md](HOW_TO_USE.md#1-install).

## Is something running? / do it now

| Command | What it does |
|---|---|
| `claudebrain watch` | live line in a spare terminal: `[BUSY …] summarizing a finished session (42s)` / `[idle]` |
| `/brain activity` · `claudebrain activity [--json]` | one-shot check |
| `/brain process` · `claudebrain process [--wait]` | run queued background jobs now instead of waiting until you are idle |
| `/brain flush` · `claudebrain flush [--wait]` | close open sessions + run all jobs + sync the pendrive, now |
| `/brain end`, `/brain sync` | close the current session / sync now |

Also: a desktop popup when a background job starts and ends (`notify = false` in config.toml turns it off), and
`~/.claudebrain/run/activity.json` for status bars.

## Layout

```
claudebrain/            Python daemon + CLI (stdlib only, Python 3.11+)
  claudecode.py      Claude Code hooks (one script, all events)
  mcp_stdio.py       stdio MCP bridge for the Claude Desktop Chat tab (global memory only)
  server.py          local HTTP API for the hooks + MCP endpoints (/mcp, /mcp/global)
  lessons.py         background jobs: handoff + brief + lessons (pending); via `claude -p`
  store.py           immutable Markdown memory files
  cache.py           SQLite FTS5 + vector cache (rebuildable)
  embed.py           optional local embeddings: meaning search (pip install fastembed)
  consolidate.py     merge near-duplicate memories (pending until approved)
  ui.html            memory page served by the daemon (claudebrain ui)
  recall.py          4-layer recall within a token budget
  episodes.py        session events -> episode memories + handoff on close
  history.py         full conversation archive, searchable by Claude
  checkpoints.py     undo copies
  project.py         .claudebrain-id project identity, relink / fork
  sync.py            pendrive bridge
  archive.py         export / import
  cli.py             `claudebrain ...` commands
install-claude.sh    installer for Linux and macOS
install-claude.ps1   installer for Windows (both call claudebrain/setup_claude.py for hooks, commands, Desktop)
commands/            /brain /review /remember templates (the installer copies them to ~/.claude/commands)
tests/               offline tests
```

| Top-level file | Purpose |
|---|---|
| `install-claude.sh`, `install-claude.ps1` | installers (Linux/macOS, Windows) |
| `pyproject.toml` | package metadata; `claudebrain` console script |
| `config.example.toml` | every setting with its default; copy to `~/.claudebrain/config.toml` to change one |
| `HOW_TO_USE.md` | per-system guide |
| `SPEC.md` | design and decisions |
| `index.html`, `walkthrough.html` | visual overview and a simulated session (open in a browser) |
| `LICENSE` | MIT |

## Tests (offline)

```bash
python3 -m unittest discover -s tests
```
They never touch a real pendrive (they look for the marker `.claudebrain-root-test`). They never call Claude: `tests/test_claudecode.py` starts a real daemon in a temp folder and runs every
hook as Claude Code does, plus the Chat tab bridge and the `claude -p` route (with a fake `claude`).

## Status

Tested live on Linux with Claude Code 2.1.327: every hook, recall, undo, background jobs through `claude -p`,
meaning search with fastembed, pendrive sync (round trip, conflicts, quarantine), export/import, and the Claude
Desktop Chat tab. The macOS and Windows installers are written and unit-tested but not yet run on real machines.

## Not supported

- Windows: the agent can't be read from `--model` at start, so the first prompt uses the agent seen last; Claude's first reply corrects it.
- Windows: a space in your user folder name may break the `/brain` command (hooks and MCP still work).

## Not in this repo (git-ignored)

Python caches and build output (`__pycache__/`, `*.egg-info/`, `build/`, `dist/`), virtual environments, the
per-project `.claudebrain-id` marker and pendrive markers, logs, archives (`*.zip`, `*.tgz`), and editor/OS files.
Your memory, the venv, the downloaded model, logs and run state all live in `~/.claudebrain/`, outside the repo.

## License

MIT, see [LICENSE](LICENSE).
