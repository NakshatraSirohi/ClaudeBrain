# ClaudeBrain

Long-term memory for **Claude Code** (the CLI and the Code tab of Claude Desktop), plus memory tools for the
Claude Desktop Chat tab. Claude remembers your projects, preferences and past mistakes across sessions, learns
lessons you approve, and can undo its own file changes without git.

Claude only: no other agent or model, and no API key (your Claude login is used). For a visual tour with a
step-by-step simulated session, open [overview.html](overview.html) in a browser.

**Contents:** [Features](#features) · [Install](#install) · [What happens on its own](#what-happens-on-its-own) ·
[Memory](#how-memory-is-organised) · [Commands](#commands) · [MCP tools](#tools-claude-can-call) ·
[Settings](#settings) · [Recipes](#everyday-recipes) · [Troubleshooting](#troubleshooting) ·
[How it works](#how-it-works) · [Development](#development)

## Features

- **Memory across sessions:** each session starts with the project brief, the last session's handoff, open tasks,
  your preferences and relevant memories.
- **Lessons you approve:** after a session Claude proposes up to 3 lessons; nothing is recalled until you approve it.
- **Fact check:** a draft handoff or lesson loses any claim the session record does not back.
- **Undo without git:** `/brain undo` puts back Claude's file changes, including ones made through shell commands.
- **Private:** memory stays on your machine; an optional pendrive carries it between computers.

Memory is only as good as the summaries: the fact check and your review reduce mistakes but don't remove them.

## Install

Needs Python 3.11+ and the `claude` CLI, logged in (`claude auth login`; a Pro plan is enough).
Windows also needs **Git for Windows** (Claude Code runs hooks through Git Bash).

```bash
git clone https://github.com/NakshatraSirohi/ClaudeBrain.git
cd ClaudeBrain
```

**Linux**
```bash
bash install-claude.sh
export PATH="$HOME/.claudebrain/bin:$PATH"   # optional; add to ~/.bashrc or ~/.zshrc
```

**macOS** (the system `python3` is often too old)
```bash
python3 --version                          # needs 3.11+
brew install python@3.12                   # only if older
PYTHON=python3.12 bash install-claude.sh   # or plain `bash install-claude.sh`
```

**Windows** (PowerShell)
```powershell
winget install Python.Python.3.12          # only if you don't have Python 3.11+
powershell -ExecutionPolicy Bypass -File install-claude.ps1
```

Then start `claude` in any project; memory is on. Restart Claude Desktop so it sees the memory tools.
Run the installer again at any time to update.

| What | Linux / macOS | Windows |
|---|---|---|
| Memory, settings, venv | `~/.claudebrain/` (readable only by you) | `%USERPROFILE%\.claudebrain\` |
| CLI | `~/.claudebrain/bin/claudebrain` | `%USERPROFILE%\.claudebrain\bin\claudebrain.cmd` |
| Hooks | `~/.claude/settings.json` | `%USERPROFILE%\.claude\settings.json` |
| Slash commands | `~/.claude/commands/` | `%USERPROFILE%\.claude\commands\` |
| Claude Desktop config | `~/.config/Claude/`, macOS `~/Library/Application Support/Claude/` | `%APPDATA%\Claude\` |
| Daemon | `127.0.0.1:47812`, token-protected | same |

Your existing hooks and settings are kept; each settings file is backed up once (`*.bak-claudebrain`) first.
The daemon is started by the hooks and stops itself after 30 idle minutes.

**Optional meaning search** (finds "connection hangs" for "socket timeout"): install `fastembed` into the venv,
then run `claudebrain rebuild`. A ~70 MB model downloads once.
```bash
~/.claudebrain/venv/bin/pip install fastembed                                 # Linux, macOS
& "$env:USERPROFILE\.claudebrain\venv\Scripts\pip.exe" install fastembed      # Windows PowerShell
```

**Uninstall:** remove the `claudebrain-hook` entries from `~/.claude/settings.json` (or restore the backup), run
`claude mcp remove -s user claudebrain`, delete the three command files and the `claudebrain` entry in
`claude_desktop_config.json`. Memory stays in `~/.claudebrain/` until you delete it.

## What happens on its own

| When | What ClaudeBrain does |
|---|---|
| A session starts | Adds a `<memory>` block: project brief, last handoff, latest plan, open tasks, preferences, relevant memories |
| You send a prompt | Adds memories relevant to it that aren't in the block yet |
| Claude edits a file or runs a shell command | Copies what may change, so `/brain undo` can put it back |
| A tool call names a file | Adds short notes about that file |
| A command fails | Adds fixes that worked for the same error before; saves a new fix when a retry succeeds |
| You accept a plan in plan mode | Saves it; the next session sees it |
| `/compact` or the session ends | Writes a handoff note and archives the session |
| You are idle for 2 minutes | Background `claude -p` job: better handoff, updated brief, up to 3 lessons (pending) |
| Once a day, when idle | Proposes merges of near-duplicate memories (pending) |
| Every 5 minutes | Syncs with a pendrive, if one is set up |

Background jobs use your Claude login and count toward its usage limits: about 1–2 calls per finished session.
They run with no tools, no MCP and no settings, so they are never recorded. Turns that run `/brain`, `/review` or
`/remember` are not recorded either.

## How memory is organised

**Agents.** Each Claude model family is its own agent (`opus`, `sonnet`, `haiku`, …). All versions of a family
share one agent, so an upgrade keeps the memory; the `[1m]` tag is ignored. `/brain agents version` gives each
version its own agent (`opus-5-5`); `/brain agents family` switches back. The agent is taken from `--model` at start
(on Windows: the agent seen last) and confirmed from Claude's first reply; a wrong guess is corrected on your next prompt.

**Projects.** A project is the folder with a `.claudebrain-id` file (created for you), else the nearest folder with
`.git`, else the current folder. The ID file keeps the memory when the folder is moved, renamed or cloned.

**Scopes.**

| Scope | Belongs to | Holds |
|---|---|---|
| `profile/local` | one agent, one project | its handoff, brief, plan, history, habits in this project |
| `profile/global` | one agent, all projects | its habits and mistakes everywhere |
| `shared/local` | all agents, one project | project facts: build commands, conventions, fixes, tasks |
| `shared/global` | all agents, all projects | facts about you: preferences, style, tools |

**Types:** `fact`, `procedure` (steps that worked), `preference`, `lesson`, `fix`, plus `brief`, `handoff`, `plan`,
`episode` and `task`.

**Status:** *pending* memories (written by Claude or a background job) are not used until you approve them;
*approved* ones are recalled; *rejected* ones are kept so they aren't suggested again. `/remember` saves approved.

## Commands

Inside Claude Code: `/remember <text>` saves your own memory, `/review` lists what waits for approval, and
`/brain <command>` runs any command below. In a terminal, use `claudebrain <command>` (interactive ones, `review`
and `--edit`, need a terminal). `--profile NAME` before the command acts for another agent.

| Task | Commands |
|---|---|
| See what's going on | `status` · `activity [--json]` · `watch` (live line) · `ui` (memory page: browse, search, approve, edit) |
| Review memory | `review` (interactive; `--list`) · `approve ID [--scope S]` · `reject ID` · `consolidate [--wait]` |
| Save memory | `remember TEXT [--type T --scope S]` (default scope: `shared/local` in a project, else `shared/global`) |
| Continuity | `brief [--edit]` · `handoff [--edit]` · `plan [--edit]` · `history WORDS` · `history --session ID [--offset N]` |
| Task board | `tasks` · `tasks add TEXT` · `tasks done ID` |
| Undo | `undo` (last step) · `--list` · `--dry-run` · `--all` (whole session) · `--force` · `--session ID` |
| Background jobs | `process [--wait]` (run now) · `flush [--wait]` (close sessions, run jobs, sync) · `end` |
| Agents | `agents` · `agents family` · `agents version` (takes effect at once) |
| Copied or moved folders | `same` (share memory with the original) · `fork` (own memory) · `relink` · `relink KEY` |
| Other machines | `init-drive PATH` · `sync [--status]` · `export [DIR]` · `import ZIP [--dry-run]` |
| Maintenance | `serve` (daemon in the foreground) · `token` · `rebuild` |

IDs are the short codes in brackets, like `[3KQ7ZX]`. `--edit` opens `$EDITOR` (default `nano`, Notepad on Windows).

**Undo** covers Edit, Write, MultiEdit, NotebookEdit and shell commands that change files (`rm`, `mv`, `cp`, `sed -i`,
`>`, …). A file changed after Claude's step is skipped unless `--force`. Scripts, `git`, `find -delete`, `xargs` and
variables can't be followed and are listed as warnings; so are files over 20 MB and folders over 50 MB / 2000 files.
Copies stay on this machine for 14 days.

**Pendrive sync:** mark a FAT32/exFAT drive once with `claudebrain init-drive <drive>` (e.g. `/run/media/you/STICK`,
`/Volumes/STICK`, `E:\`). Sync then runs every 5 minutes and carries memory, briefs, handoffs and history (never undo
copies). If both sides changed a file, the other copy is kept as `.conflict-*` and listed in `review`.

## Tools Claude can call

Through the `claudebrain` MCP server; Claude uses them on its own, or ask ("search your memory for…").

| Tool | Does |
|---|---|
| `recall` | Search memory (optionally one scope), including faded memories |
| `remember` | Save a fact, procedure, preference or lesson; pending until you approve |
| `search_history` · `read_session` | Search and read past sessions of this project |
| `memory_feedback` | Mark a recalled memory useful or wrong (changes its ranking) |
| `task_add` · `task_done` · `task_list` | The project task board |

**Claude Desktop Chat tab:** no hooks and no project folder, so it only gets these tools, on global memory. Chats
are not recorded, so they give no lessons or handoffs.

## Settings

`~/.claudebrain/config.toml` (Windows: `%USERPROFILE%\.claudebrain\config.toml`). All keys with defaults are in
[config.example.toml](config.example.toml). The most useful:

| Setting | Default | Change it when |
|---|---|---|
| `[lessons] claude_cli` | `true` | `false` stops background jobs; memory, recall and undo still work |
| `[lessons] model` | `""` (your last session's model) | Pin a cheaper model for background jobs |
| `[lessons] idle_seconds` | `120` | Wait longer before background jobs run |
| `[lessons] verify` | `true` | `false` skips the fact-check call (less usage, more mistakes) |
| `[recall] budget_tokens` | `12000` | Make the memory block smaller or larger |
| `[profiles.NAME] match` | — | Let several models share one agent |
| `[daemon] notify` | `true` | `false` turns off desktop popups |
| `[sync] drive_dirs` | `[]` | Your pendrive mounts somewhere unusual |
| `[consolidate] enabled` | `true` | Stop the daily merge proposals |

## Everyday recipes

- **Continue yesterday's work:** open Claude Code; the handoff is already in context. `/brain handoff` shows it.
- **Teach a project fact once:** `/remember deploy with ./scripts/deploy.sh staging`
- **Teach a preference for every project:** `claudebrain remember --type preference --scope shared/global "answer briefly"`
- **Claude broke something:** `/brain undo --list`, then `/brain undo` or `/brain undo --all`.
- **Accept what Claude learned:** `claudebrain review` in a terminal.
- **Claude believes something wrong:** `claudebrain brief --edit`, or find the memory with `claudebrain ui` and reject it.
- **Before shutting down or switching machines:** `claudebrain flush --wait`.
- **Moved the project folder:** `claudebrain relink`, then `claudebrain relink KEY` in the new folder.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `daemon: not running` | Normal when idle; the next session starts it (or `claudebrain serve`) |
| MCP server shows failed at start | The first tool call reconnects once the daemon is up |
| Queue never empties | `claudebrain status` (is `claude` found?), then `claude auth login` |
| Wrong agent at start | Corrected on your next prompt; `--model` at start avoids it |
| Two folders share memory by mistake | `claudebrain fork` in the copy |
| Undo skipped a file | It changed after that step: `undo --force`, or restore it by hand |
| Search seems stale | `claudebrain rebuild` |
| macOS: no popups | System Settings → Notifications → allow Script Editor |
| Windows: "running scripts is disabled" | `powershell -ExecutionPolicy Bypass -File install-claude.ps1` |
| Windows: hooks do nothing | Install Git for Windows, then restart Claude Code |
| Windows: `/brain` fails, hooks work | Your user folder name has a space; use the CLI in a terminal |

## How it works

ClaudeBrain is not a new agent or a wrapper: Claude Code keeps running the loop. It adds four parts:

- **Hooks** (`claudebrain/claudecode.py`): Claude Code runs them on session start, each prompt, tool call, reply and
  compaction. Each calls the daemon over HTTP and always exits 0, so Claude Code is never blocked. They never
  approve or block a tool.
- **Daemon** (`claudebrain serve`): one local process on `127.0.0.1:47812`. Every call except `/api/health` needs the
  token in `~/.claudebrain/run/token` (mode 0600) and a local `Host` header. It stores memory, builds recall, keeps
  undo copies and runs background jobs. One process means the hooks and MCP tools share one memory and load the
  embedding model once.
- **MCP server** `claudebrain` (HTTP at `/mcp`; the Chat tab reaches `/mcp/global` through the stdio bridge
  `claudebrain-mcp`).
- **CLI** `claudebrain`, the three slash commands, and a memory page (`claudebrain ui`).

| Hook | Does |
|---|---|
| SessionStart | Starts the daemon if needed; adds the memory block |
| UserPromptSubmit | Records the prompt; adds memories new for it |
| PreToolUse (Edit, Write, MultiEdit, NotebookEdit, Bash, `mcp__claudebrain__*`) | Undo copy; tells the daemon which session calls a memory tool |
| PostToolUse / PostToolUseFailure | Logs the call; returns known fixes and file notes |
| Stop | Records the reply and which model ran |
| PreCompact, SessionEnd | Closes the episode: handoff, history archive, queued review |

**Storage.** One memory is one Markdown file with JSON front matter (`id`, `type`, `status`, `scope`, `profile`,
`project`, `importance`, `tags`, `source`, `supersedes`). Files are never edited in place: a change writes a new
file that supersedes the old one, which gets an empty `.deleted` tombstone. A SQLite FTS5 cache
(`cache/brain.sqlite`) indexes memories and session history; it is rebuildable and never synced.

```
~/.claudebrain/
  config.toml
  profiles/<agent>/global/…              one agent, every project
  profiles/<agent>/local/<project>/…     brief/, handoff/, history/ (*.json.gz), lessons, facts
  shared/global/…                        preferences, facts about you
  shared/local/<project>/…               project facts, fixes, tasks
  cache/ · checkpoints/ · run/ · logs/ · venv/ · bin/
```

**Recall.** The memory block is built once per session, so every call sends the same bytes and Claude's prompt
cache keeps hitting; later prompts get only a small delta. Search covers approved facts, procedures, lessons and
fixes in four layers (profile/local, shared/local, profile/global, shared/global). Ranking combines relevance
(BM25, fused with meaning search when `fastembed` is installed), importance, recency and use: memories Claude
actually uses or marks useful rise; ones marked wrong sink. A memory never used after 30 days and 5 showings leaves
automatic recall but stays searchable; nothing is deleted.

**Session review.** When a session closes, the daemon writes a plain handoff, the history archive and an episode
memory, and queues a job. When you are idle, the job runs `claude -p` (in an empty temp folder, hooks off) and
returns a better handoff, a brief and up to 3 lessons or procedures. A second call checks the draft against the
record, and a hard rule drops any sentence that names a command or file the record never mentions. A failed call
keeps the job queued. Duplicate merging works the same way and its results are also pending.

**Undo.** Before a tool runs, every path it may change is copied to `checkpoints/<session>/` (deduplicated by hash);
after it runs, the new state is recorded. Undo restores a path only if it still matches that state, unless `--force`.

**Pendrive sync.** Each machine keeps a full copy; the drive (`<drive>/.claudebrain-sync/`) is a bridge. Decisions
use content hashes against the last synced state, never clocks (dual-boot clocks disagree). Changed on both sides →
both kept. A drive file that doesn't match the manifest is quarantined; a half-written manifest stops the sync with
`drive-corrupt`. Copies are hash-checked, written to a temp file, fsynced and renamed. `export` / `import` use a zip
with per-file checksums; import rejects unsafe paths and never overwrites.

## Development

```
claudebrain/          Python package, standard library only (fastembed optional)
  claudecode.py       Claude Code hooks (one script, all events)
  server.py           daemon: HTTP API, MCP endpoints, background thread
  mcp_stdio.py        stdio bridge for the Claude Desktop Chat tab
  recall.py           memory block and delta within a token budget
  store.py            Markdown memory files
  cache.py, embed.py  SQLite FTS5 cache, optional embeddings
  episodes.py         sessions → handoff, episode, queued job
  lessons.py          background jobs via `claude -p`, fact check
  consolidate.py      near-duplicate merging
  history.py          session archive and search
  checkpoints.py      undo
  project.py          project identity, relink / fork
  sync.py, archive.py pendrive sync, export / import
  setup_claude.py     shared installer step: hooks, commands, Claude Desktop
  cli.py              `claudebrain` commands
  ui.html             memory page served by the daemon
commands/             /brain /review /remember (copied to ~/.claude/commands)
tests/                offline tests
install-claude.sh     installer for Linux and macOS
install-claude.ps1    installer for Windows
config.example.toml   every setting with its default
overview.html         visual overview and interactive walkthrough
```

Run the tests with `python3 -m unittest discover -s tests`. They never call Claude and never touch a real
pendrive: `tests/test_claudecode.py` starts a real daemon in a temp folder and runs every hook as Claude Code does.

## License

MIT, see [LICENSE](LICENSE).
