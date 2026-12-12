# How to use ClaudeBrain

ClaudeBrain gives Claude a long-term memory. It works with **Claude Code** (the `claude` CLI and the Code tab of
Claude Desktop) and gives memory tools to the **Claude Desktop Chat tab**. It works with Claude only.

Most of it runs by itself. You only need the commands below when you want to look at the memory, correct it,
undo a change, or move memory between machines.

- [1. Install](#1-install)
- [2. What happens on its own](#2-what-happens-on-its-own)
- [3. How memory is organised](#3-how-memory-is-organised)
- [4. Slash commands inside Claude Code](#4-slash-commands-inside-claude-code)
- [5. Every command, by task](#5-every-command-by-task)
- [6. Tools Claude can call](#6-tools-claude-can-call)
- [7. Claude Desktop Chat tab](#7-claude-desktop-chat-tab)
- [8. Settings](#8-settings)
- [9. Everyday recipes](#9-everyday-recipes)
- [10. Troubleshooting](#10-troubleshooting)

---

## 1. Install

You need Python 3.11+ and the `claude` CLI, logged in (`claude auth login`; a Pro plan is enough, no API key).
Run the installer from the ClaudeBrain folder. Run it again at any time to update: it stops a running daemon,
so the next prompt starts the new code. Restart Claude Desktop afterwards so it sees the memory tools.

### Linux

```bash
bash install-claude.sh
export PATH="$HOME/.claudebrain/bin:$PATH"   # optional: type `claudebrain` instead of the full path (add to ~/.bashrc or ~/.zshrc)
```

### macOS

macOS's own `python3` is often too old. Check it, and install a newer one with Homebrew if needed:

```bash
python3 --version                        # needs 3.11 or newer
brew install python@3.12                 # only if it is older
PYTHON=python3.12 bash install-claude.sh # or plain `bash install-claude.sh` when python3 is new enough
echo 'export PATH="$HOME/.claudebrain/bin:$PATH"' >> ~/.zshrc   # optional, then open a new terminal
```

### Windows

Claude Code on Windows needs **Git for Windows** (it runs hooks and commands through Git Bash).
Install Python 3.11+ from python.org (tick "Add python.exe to PATH") or with winget, then run the installer in PowerShell:

```powershell
winget install Python.Python.3.12        # only if you don't have Python 3.11+
powershell -ExecutionPolicy Bypass -File install-claude.ps1
```

Optional, so `claudebrain` works in any new terminal:

```powershell
[Environment]::SetEnvironmentVariable("Path", "$env:USERPROFILE\.claudebrain\bin;" + [Environment]::GetEnvironmentVariable("Path", "User"), "User")
```

### What gets installed

| What | Linux / macOS | Windows |
|---|---|---|
| Memory, settings, venv | `~/.claudebrain/` (readable only by you) | `%USERPROFILE%\.claudebrain\` |
| CLI | `~/.claudebrain/bin/claudebrain` | `%USERPROFILE%\.claudebrain\bin\claudebrain.cmd` |
| Hooks | `~/.claude/settings.json` | `%USERPROFILE%\.claude\settings.json` |
| Slash commands | `~/.claude/commands/` | `%USERPROFILE%\.claude\commands\` |
| Claude Desktop config | Linux `~/.config/Claude/`, macOS `~/Library/Application Support/Claude/` | `%APPDATA%\Claude\` |
| Daemon | `127.0.0.1:47812`, token-protected | same |

Your existing hooks and settings are kept, and each settings file is backed up once (`*.bak-claudebrain`) before the
first change. The memory tools are registered in Claude Code (user scope) and, if installed, in Claude Desktop.
The daemon is started by the hooks and stops itself after 30 idle minutes.

### Differences between systems

| | Linux | macOS | Windows |
|---|---|---|---|
| Agent known before Claude's first reply | yes, from `--model` | yes, from `--model` | no: the agent seen last; the first reply corrects it |
| Desktop popups | `notify-send` | Notification Center | tray balloon |
| Pendrive found in | `/media/$USER`, `/run/media/$USER`, `/mnt` | `/Volumes` | drive letters `D:`–`Z:` |
| Undo of shell commands | yes | yes | yes (Git Bash paths like `/c/Users/...` are understood) |
| File permissions | memory readable only by you | same | your user folder's normal protection |
| Tested on a real machine | yes | not yet | not yet |

In this guide, `claudebrain <command>` means the CLI from the table above. On Windows without PATH set up, type
`%USERPROFILE%\.claudebrain\bin\claudebrain.cmd <command>` in cmd, or `& "$env:USERPROFILE\.claudebrain\bin\claudebrain.cmd" <command>` in PowerShell.
`/brain`, `/review` and `/remember` work the same everywhere.

---

## 2. What happens on its own

You don't have to do anything for these.

| When | What ClaudeBrain does | What you get |
|---|---|---|
| A session starts | Adds a `<memory>` block: project brief, last session's handoff, latest plan, open tasks, your preferences, relevant memories | Claude knows the project and where you stopped last time |
| You send a prompt | Adds memories relevant to this prompt that aren't in the block yet | Facts surface when they matter, not all at once |
| Claude edits a file or runs a shell command | Copies what may change first | `/brain undo` can put it back, even without git |
| A tool call names a file | Adds short notes about that file | Claude remembers decisions about that file |
| A command fails | Adds fixes that worked for the same error before | The same mistake is fixed faster |
| A failed command later succeeds | Saves the fix | Next time it's known |
| You accept a plan in plan mode | Saves it as this agent's plan | `/brain plan` shows it; the next session sees it |
| `/compact` or the session ends | Writes a handoff note and archives the session | The next session can continue from it |
| You are idle for 2 minutes | Runs a background `claude -p` job: a better handoff, an updated project brief, up to 3 lessons | Lessons wait for your approval |
| Once a day, when idle | Proposes merges of near-duplicate memories | Memory stays tidy; merges also wait for approval |
| Every 5 minutes | Syncs with a pendrive, if one is set up | Same memory on other machines |

**Background jobs** use your Claude login and count toward your usage limits: about 1–2 calls per finished session.
They get no tools, no MCP and no settings, so they are never recorded themselves.

**Not recorded:** turns that run `/brain`, `/review` or `/remember`, so commands never become memories.

---

## 3. How memory is organised

### Agents
Each Claude model family is its own **agent**: `opus`, `sonnet`, `haiku`, `fable`, `mythos`, … Every version of a
family shares one agent, so an upgrade keeps the memory. The `[1m]` long-context tag is ignored.
Want each version separate (`opus-4-8`, `opus-5-5`)? Run `/brain agents version`. Switch back with `/brain agents family`.

The agent is picked from your `--model` flag at start (Linux, macOS; on Windows the agent seen last), then confirmed from Claude's first reply. If the guess was wrong,
the right memory replaces it on your next prompt.

### Projects
A project is the folder with a `.claudebrain-id` file, else the nearest folder with `.git`, else the current folder.
The ID file is created for you. Your home folder, `/` and the temp folder never swallow the folders under them.

### Four scopes

| Scope | Belongs to | Use it for |
|---|---|---|
| `profile/local` | one agent, one project | its handoff, brief, plan, history, its own habits in this project |
| `profile/global` | one agent, all projects | its habits and mistakes everywhere |
| `shared/local` | all agents, one project | project facts: build commands, layout, conventions, fixes, tasks |
| `shared/global` | all agents, all projects | facts about you: preferences, style, tools you use |

So with Opus and Sonnet in the same project, both see the `shared/*` memories, and each keeps its own
`profile/*` handoff, brief and lessons.

### Memory types
`fact`, `procedure` (numbered steps that worked), `preference`, `lesson`, `fix`, plus `brief`, `handoff`, `plan`,
`episode` and `task`.

### Status
- **pending**: written by Claude or a background job; *not used* until you approve it.
- **approved**: used in recall.
- **rejected**: kept so it isn't suggested again.

Memories you write yourself (`/remember`) are approved at once.

---

## 4. Slash commands inside Claude Code

| Command | What it does | When to use it |
|---|---|---|
| `/remember <text>` | Saves your own memory, approved, for this project (all agents) | You want Claude to always know something: `/remember tests run with make test` |
| `/review` | Lists memories waiting for approval | After a few sessions, to find the good lessons |
| `/brain <command>` | Runs any CLI command from section 5 | e.g. `/brain status`, `/brain undo`, `/brain approve 3KQ7ZX` |

Examples:
```
/brain status
/brain undo --list
/brain approve 3KQ7ZX
/brain tasks add update the README after the API change
/brain history login bug
/brain agents version
```

`/review` only lists. To approve, reject, edit or change scope interactively, run `claudebrain review` in a terminal,
or use `/brain approve ID`, `/brain reject ID`, or the memory page (`claudebrain ui`).

---

## 5. Every command, by task

Each command works as `claudebrain <command>` in a terminal and as `/brain <command>` in Claude Code
(interactive ones, `review` and `--edit`, need a terminal).
Add `--profile NAME` before the command to act for another agent (default: the agent your last session used).

### See what's going on

| Command | Shows | When |
|---|---|---|
| `status` | agent, project, memory counts, daemon, pendrive, `claude` CLI | First check when something seems off |
| `activity` (`--json`) | running background work and queue length | Is Claude working in the background? |
| `watch` | the same as a live line (Ctrl+C quits) | Keep it open in a side terminal |
| `ui` (`--print`) | opens the memory page in your browser: list, search, approve, edit | Easiest way to browse and clean memory |

### Review and correct memory

| Command | Does | When |
|---|---|---|
| `review` | Interactive: approve, reject, edit, change scope, one by one. `--list` only lists | After sessions, to accept lessons |
| `approve ID` (`--scope S`) | Approve one memory (optionally moving it to scope S) | You saw an ID in `/review` |
| `reject ID` | Reject one | A lesson is wrong or useless |
| `remember TEXT` (`--type T --scope S`) | Save your own memory, approved. Default scope: `shared/local` in a project, `shared/global` outside one | Teach a fact, a preference (`--type preference --scope shared/global`) or steps (`--type procedure`) |
| `consolidate` (`--wait`) | Ask Claude to merge near-duplicates now (results are pending) | Memory feels repetitive |

IDs are the short codes shown in brackets, like `[3KQ7ZX]`. The end of the ID is enough.

### Continuity between sessions

| Command | Shows | When |
|---|---|---|
| `brief` (`--edit`) | this agent's project brief: what the project is, stack, how to build and test | Check or fix what Claude believes about the project |
| `handoff` (`--edit`) | the note from the last session: done, unfinished, next step | Before you continue yesterday's work |
| `plan` (`--edit`) | the last plan you accepted in plan mode | Continue a plan in a new session |
| `history WORDS` | searches past sessions of this project | "When did we fix the login bug?" |
| `history --session ID` (`--offset N`) | reads one past session | Read the details of a found session |
| `tasks` · `tasks add TEXT` · `tasks done ID` | the project's task board, shared by all agents | Keep a to-do list Claude sees at every start |

`--edit` opens your `$EDITOR` (default: `nano` on Linux and macOS, Notepad on Windows). Brief and handoff need no approval.

### Undo Claude's changes

| Command | Does |
|---|---|
| `undo` | Undo the last step (one tool call) of this project's latest session |
| `undo --list` | Show the steps that can be undone |
| `undo --dry-run` | Show what would happen, change nothing |
| `undo --all` | Undo the whole session |
| `undo --force` | Also overwrite files that changed after that step |
| `undo --session ID` | Undo in another session |

Covers Edit, Write, MultiEdit, NotebookEdit and shell commands that change files (`rm`, `mv`, `cp`, `sed -i`, `>`, …).
Files changed after that step are skipped unless `--force`. Copies stay for 14 days, on this machine only.
Commands it can't follow (scripts, `git`, `find -delete`, …) are listed as warnings in `undo --list`: use git for those.

### Background jobs

| Command | Does | When |
|---|---|---|
| `process` (`--wait`) | Run queued jobs now instead of waiting for idle | You want lessons and the brief right away |
| `flush` (`--wait`) | Close open sessions + run all jobs + sync | Before shutting down or switching machines |
| `end` | Close this project's open session now | Mark the end of a piece of work |

### Agents

| Command | Does |
|---|---|
| `agents` | Show the current mode |
| `agents family` | One agent per family (default) |
| `agents version` | One agent per version |

Takes effect at once, no restart. Switching does not move existing memories.

### Copied or moved folders

| Command | Does | When |
|---|---|---|
| `same` | This copied folder shares memory with the original | You copied a project and want one memory |
| `fork` | This copied folder gets its own memory | The copy will go its own way |
| `relink` | Lists known project memories | You moved a project or lost its `.claudebrain-id` |
| `relink KEY` | Attaches this folder to that memory | After `relink` showed the right key |

`status` warns you when a folder looks like a copy.

### Move memory between machines

| Command | Does |
|---|---|
| `init-drive PATH` | Mark a pendrive as the sync bridge (once). PATH is the drive: `/run/media/you/SANDISK`, `/Volumes/SANDISK`, `E:\` |
| `sync` (`--status`) | Sync now (memory, briefs, handoffs, history; never undo copies) |
| `export [DIR]` | Write a zip of all memory (into DIR, or the current folder) |
| `import ZIP` (`--dry-run`) | Add memories from a zip; existing ones are kept, conflicts reported |

With a pendrive marked, sync runs every 5 minutes on its own. If both sides changed a file, the other copy is kept as
`.conflict-*` and listed in `review`.

FAT32 and exFAT drives work on all three systems, so one pendrive can carry memory between Linux, macOS and Windows.
Undo copies stay on each machine.

### Maintenance

| Command | Does |
|---|---|
| `serve` | Run the daemon in the foreground (normally the hooks start it) |
| `token` | Print the daemon token (for setting up the MCP server by hand) |
| `rebuild` | Rebuild the search cache from the memory files |

---

## 6. Tools Claude can call

Claude sees these through the `claudebrain` MCP server and uses them on its own. You can also ask for them,
e.g. "remember that…" or "search your memory for…".

| Tool | Does |
|---|---|
| `recall` | Search memory (optionally one scope), including faded memories |
| `remember` | Save a fact, procedure, preference or lesson; **pending** until you approve |
| `search_history` | Search past sessions of this project |
| `read_session` | Read one past session |
| `memory_feedback` | Mark a recalled memory useful or wrong (changes its ranking) |
| `task_add` / `task_done` / `task_list` | The project task board |

---

## 7. Claude Desktop Chat tab

The Chat tab has no hooks and no project folder, so it only gets the MCP tools, working on **global** memory:
`recall`, `remember` (saved global and pending), `search_history`, and so on. Ask Claude to use them
("check your memory for my preferences"). Restart Claude Desktop after installing.

---

## 8. Settings

`~/.claudebrain/config.toml`, on Windows `%USERPROFILE%\.claudebrain\config.toml` (all keys: [config.example.toml](config.example.toml)). The most useful:

| Setting | Default | Change it when |
|---|---|---|
| `[agents] per_version` | `false` | Use `claudebrain agents version` instead of editing |
| `[profiles.NAME] match = ["claude-opus-5-5", …]` | — | You want several models to share one agent |
| `[lessons] claude_cli` | `true` | `false` stops background jobs (saves usage); memory, recall and undo still work |
| `[lessons] model` | `""` (model of your last session) | Pin a cheaper model for background jobs, e.g. `"claude-haiku-5-5"` |
| `[lessons] idle_seconds` | `120` | Wait longer before background jobs run |
| `[lessons] verify` | `true` | `false` skips the fact-check call (less usage, more mistakes) |
| `[recall] budget_tokens` | `12000` | Make the memory block smaller or larger |
| `[daemon] notify` | `true` | `false` turns off desktop popups |
| `[sync] drive_dirs` | `[]` | Your pendrive mounts somewhere unusual |
| `[consolidate] enabled` | `true` | Stop the daily merge proposals |

Optional meaning search (finds "connection hangs" for "socket timeout"):
```bash
~/.claudebrain/venv/bin/pip install fastembed                       # Linux, macOS
```
```powershell
& "$env:USERPROFILE\.claudebrain\venv\Scripts\pip.exe" install fastembed   # Windows
```
Then run `claudebrain rebuild`. The model (~65 MB) downloads once, on first use.

---

## 9. Everyday recipes

**Start the day:** open Claude Code in the project. The handoff is already in context. Ask "where did we stop?",
or read it yourself with `/brain handoff`.

**Teach a project fact once:** `/remember deploy with ./scripts/deploy.sh staging, never to prod from a laptop`

**Teach a personal preference for every project:**
`claudebrain remember --type preference --scope shared/global "answer briefly, show commands in code blocks"`

**Claude broke something:** `/brain undo --list`, then `/brain undo` (one step) or `/brain undo --all`.

**Accept what Claude learned:** run `claudebrain review` in a terminal and approve or reject each item.

**Claude believes something wrong about the project:** `claudebrain brief --edit` and fix it. For a wrong memory,
find it with `claudebrain ui` and reject or edit it.

**Before shutting down or switching machines:** `claudebrain flush --wait`.

**Moved the project folder:** `claudebrain relink`, then `claudebrain relink KEY` in the new folder.

---

## 10. Troubleshooting

| Symptom | Fix |
|---|---|
| `daemon: not running` | Normal when idle; the next Claude Code session starts it. Or run `claudebrain serve` |
| MCP server shows failed at start | The first tool call reconnects once the daemon is up |
| Queue never empties | Check `claudebrain status` (is `claude` found?) and your login: `claude auth login` |
| Wrong agent at start | It is corrected on your next prompt; `--model` at start makes the first guess right |
| Two folders share memory by mistake | `claudebrain fork` in the copy |
| Undo skipped a file | It changed after that step: `undo --force`, or restore it by hand |
| Search seems stale | `claudebrain rebuild` |
| macOS: "Python 3.11+ is required" | `brew install python@3.12`, then `PYTHON=python3.12 bash install-claude.sh` |
| macOS: no popups | System Settings → Notifications → allow notifications for Script Editor (osascript) |
| Windows: "running scripts is disabled" | Start the installer with `powershell -ExecutionPolicy Bypass -File install-claude.ps1` |
| Windows: `py` / `python` not found | Install Python 3.11+ and tick "Add python.exe to PATH", then open a new PowerShell |
| Windows: hooks do nothing | Install Git for Windows (Claude Code needs it), then restart Claude Code |
| Windows: `/brain` fails, hooks work | Your user folder name has a space; use the CLI from a terminal instead |
| Popups appear on another system but not here | `[daemon] notify = true` in config.toml, and the system allows notifications |

Tests (offline, never call Claude): `python3 -m unittest discover -s tests`.
