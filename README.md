# ClaudeBrain

Long-term memory for **Claude Code** (the CLI and the Code tab of Claude Desktop), plus memory tools for the
Claude Desktop Chat tab. Claude remembers your projects, preferences and past mistakes across sessions, learns
lessons you approve, and can undo its own file changes without git.

Claude only: no other agent or model, and no API key (your Claude login is used). For a visual tour with a
step-by-step simulated session, open [OVERVIEW.html](OVERVIEW.html) in a browser.

**Contents:** [Features](#features) · [Install](#install) · [What happens on its own](#what-happens-on-its-own) ·
[Memory](#how-memory-is-organised) · [Commands](#commands) · [MCP tools](#tools-claude-can-call) ·
[Settings](#settings) · [Recipes](#everyday-recipes) · [Troubleshooting](#troubleshooting) ·
[How it works](#how-it-works) · [Development](#development)

## Features

- **Memory across sessions:** each session starts with the project brief, the last session's handoff, open tasks,
  your preferences and relevant memories.
- **Lessons you approve:** after a session Claude proposes up to 3 lessons; nothing is recalled until you approve it.
- **Fact check:** a draft handoff or lesson loses any claim the session record does not back.
- **Fewer, better memories:** a small start block (the rest on demand), one line per memory, unused memories leave
  the block, strict lesson extraction, memories tied to the files they describe, contradiction warnings, rules shown
  just before Claude touches their file, and a Stats tab that shows whether memory helps.
- **Undo without git:** `/brain undo` puts back Claude's file changes, including ones made through shell commands.
- **Memory that stays true:** memories that expire, go unused or that Claude marks wrong go back to your review with
  the reason; similar memories are shown side by side so contradictions get caught. Nothing is deleted without you.
- **Saved prompts:** keep prompts you reuse (a code audit, release notes) on the Prompts tab and run them with
  `/brain prompt --use <title or a few words>`; if several fit, Claude asks which. Kept apart from memory, synced with it.
- **On/Off:** the page header, the tray or `/brain off 2h` pauses ClaudeBrain for a while or until you turn it back
  on; Settings > On/Off picks what keeps running meanwhile (undo copies by default).
- **Pick projects:** run it everywhere, only in chosen projects, or in all but some (Projects tab, `/brain project off`).
- **Desktop chat memory:** Claude Desktop's Chat tab has its own memory and tab, with read-only views across to
  Claude Code and back, and "Copy to Claude Code" (lands in Review).
- **Tray icon (optional):** open the memory page, switch on/off, pause the last project, sync; Linux, macOS, Windows.
- **Easy to manage:** a memory manager page, `claudebrain doctor` to check the setup, weekly backups, and approved
  lessons can go straight into `CLAUDE.md`.
- **Private:** memory stays on your machine; optional sync through any folder (a pendrive, an external disk, or a
  partition shared by dual-boot systems) carries it between computers.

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

The installer asks once whether to add **meaning search** (fastembed, ~250 MB with its model; finds "connection hangs"
for "socket timeout"). `CLAUDEBRAIN_EMBED=yes` or `no` skips the question (PowerShell: `$env:CLAUDEBRAIN_EMBED="yes"`).

It also asks about the **tray icon** (pystray and pillow, about 10 MB); `CLAUDEBRAIN_TRAY=yes` or `no` skips the
question. Later: `pip install pystray pillow` into the venv, then `claudebrain tray --install` (starts it at every
login). On Linux the icon needs a desktop with a tray (KDE, XFCE, Cinnamon; plain GNOME needs the AppIndicator
extension). Start-at-login file: Linux `~/.config/autostart/claudebrain-tray.desktop`, macOS
`~/Library/LaunchAgents/com.claudebrain-tray.plist`, Windows `Startup\claudebrain-tray.cmd`; delete it to stop.

Then start `claude` in any project; memory is on. Restart Claude Desktop so it sees the memory tools (open Claude
Desktop once before installing, or its Chat tab is skipped). Run `claudebrain doctor` to check the setup.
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

**Add meaning search later:** install `fastembed` into the venv, then run `claudebrain rebuild` (downloads the model).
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
| A session starts | Adds a small `<memory>` block (about 3,000 tokens): project brief, last handoff, latest plan, open tasks, preferences, the most relevant memories, one line each. Claude fetches more with `recall` |
| You send a prompt | Adds memories relevant to it that aren't in the block yet |
| Claude edits a file or runs a shell command | Copies what may change, so `/brain undo` can put it back; shows an approved rule about that file or command, once per session |
| A tool call names a file | Adds short notes about that file |
| A command fails | Adds fixes that worked for the same error before; saves a new fix when a retry succeeds |
| You accept a plan in plan mode | Saves it; the next session sees it |
| `/compact` or the session ends | Writes a handoff (Goal, Done, Verified, Not done, Next) and archives the session |
| You are idle for 2 minutes | Background `claude -p` job: better handoff, updated brief, up to 3 lessons (pending) |
| Once a day, when idle | Proposes merges of near-duplicate memories (pending) |
| Every 5 minutes | Syncs with your sync folder, if one is set up |
| Every hour | Sends approved memories back to review if they expired, were marked wrong 3 times, or were shown often but never used |
| Every week | Writes a backup zip to `~/.claudebrain/backups` (keeps the newest 8) and a digest: new, back in review, possible contradictions, ready for CLAUDE.md |
| ClaudeBrain's code changes | The daemon restarts itself when idle; open sessions stay open |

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
An approved memory that expired, was marked wrong 3 times, or was shown 5+ times in 30 days and never used goes back
to *pending* with its reason; approve it again to keep it. Rejected memories and older versions stay on disk.

### Fewer, better memories

| Feature | What it does | Setting (Settings tab) |
|---|---|---|
| Is memory helping? | Stats tab: share of shown memories that got used, sessions, start-block size, suggestions with a button to the setting | — |
| Compare with and without | N in every M sessions start with no memory; Stats compares errors, corrections and wrong marks | Measure & adapt (off by default) |
| Small start | `core`: small block, the rest through `recall`; `full`: everything relevant up front | Memory & recall |
| Adapt to usage | A memory shown 8 times and never used leaves the start block; low use shrinks the block | Measure & adapt |
| One line per memory | Long memories are cut to one line; `recall` with the id gives the full text | Memory & recall |
| Lesson strictness | relaxed, balanced, strict, very strict or your own rules; general advice is dropped before review | Lesson quality |
| Memories tied to files | A memory naming a file goes back to review when the file is gone or changed | Lesson quality |
| Contradictions | A memory disagreeing with an approved one is flagged in Claude's reply and on the Review card | Lesson quality |
| Just-in-time rules | A short rule ("never", "must", "don't") naming a file, folder or command is shown right before Claude touches it; a note, never a block | Memory & recall |
| Proven memories | Used 10+ times, never wrong: offered for CLAUDE.md; Promote writes it there and takes it out of recall | Lesson quality |

## Commands

Inside Claude Code: `/remember <text>` saves your own memory, `/review` lists what waits for approval, and
`/brain <command>` runs any command below. In a terminal, use `claudebrain <command>` (interactive ones, `review`
and `--edit`, need a terminal). `--profile NAME` before the command acts for another agent.

| Task | Commands |
|---|---|
| See what's going on | `status` · `activity [--json]` · `watch` (live line) · `brief --all` (every project) · `ui` (memory manager) · `doctor` |
| Review memory | `review` (interactive; `--list`) · `approve ID [--scope S] [--claude-md]` · `reject ID` · `consolidate [--wait]` |
| Save memory | `remember TEXT [--type T --scope S --expires 30d]` (default scope: `shared/local` in a project, else `shared/global`) |
| Continuity | `brief [--edit]` · `handoff [--edit]` · `plan [--edit]` · `history WORDS` · `history --session ID [--offset N]` |
| Task board | `tasks` · `tasks add TEXT` · `tasks done ID` |
| On/Off | `off` (until `on`) · `off 30m\|2h\|1d` · `on` · `project on\|off` (this project) · `tray [--install]` |
| Saved prompts | `prompt --list` · `prompt --use TITLE-OR-WORDS [-- extra text]` |
| Undo | `undo` (last step) · `--list` · `--dry-run` · `--all` (whole session) · `--force` · `--session ID` |
| Background jobs | `process [--wait]` (run now) · `flush [--wait]` (close sessions, run jobs, sync) · `end` |
| Agents | `agents` · `agents family` · `agents version` (takes effect at once) |
| Copied or moved folders | `same` (share memory with the original) · `fork` (own memory) · `relink` · `relink KEY` |
| Other machines | `sync --use FOLDER [--new NAME]` · `sync --auto` · `init-drive PATH` · `sync [--status]` · `export [DIR]` · `import ZIP [--dry-run]` |
| Maintenance | `serve` (daemon in the foreground) · `token` · `rebuild` · `backup [--list]` |

IDs are the short codes in brackets, like `[3KQ7ZX]`. `--edit` opens `$EDITOR` (default `nano`, Notepad on Windows).

**Memory manager** (`claudebrain ui`, opens your browser; `--print` prints the address, which contains your token):
- **Review:** new memories and ones sent back, with the reason and any nearly identical approved memory. Approve,
  reject, edit, "Approve + CLAUDE.md", bulk actions. Keys: `j`/`k` move, `a` approve, `c` + CLAUDE.md, `r` reject,
  `e` edit, `x` select, `/` search.
- **Memories:** filter by status, type, project and scope; sort by date, use or importance; search by words or meaning;
  usage stats; change type, scope, importance or expiry.
- **Prompts:** add, edit and delete saved prompts (title, when to use it, the text), and copy the
  `/brain prompt --use` command for each. Titles must differ, ignoring case.
- **Desktop:** Claude Desktop's chat memory: add, delete, "Copy to Claude Code", and its switches.
- **Projects** (each with a "ClaudeBrain on here" switch), **Tasks**, **Stats** (overview with suggestions, and every measure in detail) and **Health** (the
  `doctor` checks, back up now, check memories now).
- **Settings:** every setting by category (Memory & recall, Measure & adapt, Lesson quality, Review & cleanup, Background jobs, Search, Sync & backup,
  Notifications & daemon, Advanced), with its default, range and "Reset to default". Saving checks the values,
  keeps your comments in `config.toml` and takes effect at once. **Danger zone:** "Delete all memories" or "Reset
  ClaudeBrain", each behind typing DELETE, with a backup zip first.

The page works on a phone or tablet and has Auto / Light / Dark themes.

**Turn it off, or use it only in some projects.** `/brain off` (until `/brain on`) or `/brain off 2h` (30m, 2h, 1d;
back on by itself), or the **On / Off** header button or the tray. While off, Claude gets no memory block, no
memories with messages, no known fixes and no just-in-time rules, nothing is recorded, and the memory tools say
ClaudeBrain is paused. **Settings > On/Off** picks which parts keep running; undo copies do by default, and a separate
switch turns undo off entirely. To keep it out of scratch folders, use the Projects tab switch or `/brain project off`,
and set the mode in Settings > On/Off > Projects: **all** (default), **except** (all but those switched off) or
**only** (just those switched on; new projects start off). Outside chosen projects nothing is recorded and no
`.claudebrain-id` is created; global memories made in a switched-off project stay out of recall elsewhere (older
globals have no project and stay visible).

**Saved prompts.** Inside Claude Code:

```
/brain prompt --list                                  # every saved prompt, with when to use it
/brain prompt --use code audit                        # by title (case ignored)
/brain prompt --use review a module for security      # or a few words about what you want
/brain prompt --use code audit -- focus on src/api    # text after -- is added for this run only
```

`--use` tries an exact title first, then compares your words with each prompt's title and "when to use" (by meaning
too, with fastembed). One clear match: Claude carries it out at once. Several close matches: Claude shows them and
asks which; answer with `/brain prompt --use "<exact title>"`. Prompts live in `~/.claudebrain/prompts/`, one file
each, apart from memory: recall never shows them and "Delete all memories" keeps them. They travel with sync and
export/import; a deleted prompt leaves a marker so sync doesn't bring it back. Unlike other `/brain` commands, a
`/brain prompt --use` turn is recorded like any request (undo, known fixes and lessons all work).

**Undo** covers Edit, Write, MultiEdit, NotebookEdit and shell commands that change files (`rm`, `mv`, `cp`, `sed -i`,
`>`, …). A file changed after Claude's step is skipped unless `--force`. Scripts, `git`, `find -delete`, `xargs` and
variables can't be followed and are listed as warnings; so are files over 20 MB and folders over 50 MB / 2000 files.
Copies stay on this machine for 14 days.

**Sync between machines or OSes.** Choose a folder in `claudebrain ui` > Settings > Sync & backup > **Choose folder…**
(it lists drives and partitions, shows free space and checks the folder), or run `claudebrain sync --use FOLDER
[--new ClaudeBrain]`. Do the same on each machine or OS. A whole pendrive also works: mark it once with
`claudebrain init-drive <drive>` (e.g. `/run/media/you/STICK`, `/Volumes/STICK`, `E:\`) and it is found on its own.
FAT32/exFAT works across Linux, macOS and Windows.

| You have | Choose |
|---|---|
| One or more pendrives | nothing: every marked drive is found (or choose one folder to use only that) |
| An external disk | a folder on it, e.g. `E:\ClaudeBrain` |
| Dual boot on one machine | a folder on a partition every OS can write (exFAT or NTFS), chosen in each OS |
| One OS, a second copy | a folder on another disk; or only set the backup folder |

Sync runs every 5 minutes and carries memory, briefs, handoffs, history, saved prompts and Desktop chat memory (never undo copies). If both sides changed
a file, the other copy is kept as `.conflict-*` and listed in `review`. An unplugged drive is waited for, never
written into; a changed drive letter or mount name is found again; a different drive at the same path is refused.
A Windows partition is read-only on Linux after Fast Startup or hibernate: shut Windows down fully.

## Tools Claude can call

Through the `claudebrain` MCP server; Claude uses them on its own, or ask ("search your memory for…").

| Tool | Does |
|---|---|
| `recall` | Search memory (optionally one scope), including faded memories; with an `id`, one memory's full text |
| `remember` | Save a fact, procedure, preference or lesson; pending until you approve. Optional `expires` |
| `search_history` · `read_session` | Search and read past sessions of this project |
| `memory_feedback` | Mark a recalled memory useful, wrong (ranked down; after 3, back to review) or outdated (back to review) |
| `task_add` · `task_done` · `task_list` | The project task board |

**Claude Desktop Chat tab:** no hooks and no project folder, so it only gets these tools, on **its own memory** in
`~/.claudebrain/desktop/`: `remember` saves there (approved at once; delete anything wrong on the **Desktop** tab).
Chats are not recorded, so they give no lessons or handoffs. The Desktop tab has three switches: Desktop chat memory
on/off, "Desktop can read Claude Code memories" and "Claude Code can read Desktop memories" (both read-only).
"Copy to Claude Code" puts a pending global copy in Review. Desktop memory travels with sync and export/import.

## Settings

`~/.claudebrain/config.toml` (Windows: `%USERPROFILE%\.claudebrain\config.toml`). All keys with defaults are in
[config.example.toml](config.example.toml). Easiest: the Settings tab of `claudebrain ui`. The most useful:

| Setting | Default | Change it when |
|---|---|---|
| `[lessons] claude_cli` | `true` | `false` stops background jobs; memory, recall and undo still work |
| `[lessons] model` | `""` (your last session's model) | Pin a cheaper model for background jobs |
| `[lessons] idle_seconds` | `120` | Wait longer before background jobs run |
| `[lessons] verify` | `true` | `false` skips the fact-check call (less usage, more mistakes) |
| `[recall] mode` | `"core"` | `"full"` puts everything relevant in the start block (more tokens, fewer `recall` calls) |
| `[recall] budget_tokens` | `12000` | Make the memory block smaller or larger |
| `[lessons] strictness` | `"balanced"` | `"strict"` or `"very strict"` if review fills with generic advice |
| `[measure] ab_enabled` | `false` | `true` to compare sessions with and without memory on the Stats tab |
| `[profiles.NAME] match` | — | Let several models share one agent |
| `[daemon] notify` | `true` | `false` turns off desktop popups |
| `[sync] folder` | `""` (auto-detect marked drives) | Sync with a folder on any drive or partition |
| `[consolidate] enabled` | `true` | Stop the daily merge proposals |
| `[switch] undo` | `true` | `false` turns undo copies off completely |
| `[switch] keep_start` … `keep_tools`, `keep_undo` | `false` (`keep_undo` `true`) | Parts that keep running while ClaudeBrain is off |
| `[switch] mode` / `projects` | `"all"` / `[]` | `"only"` or `"except"` with project keys (easier: the Projects tab switch) |
| `[review] wrong_limit` | `3` | How many "wrong" marks send a memory back to review |
| `[recall] fade_after_days` | `30` | How long an unused memory waits before going back to review |
| `[backup] every_days` / `keep` / `dir` | `7` / `8` / `~/.claudebrain/backups` | Back up more often, keep more, or use another disk (`0` = off) |

## Everyday recipes

- **Continue yesterday's work:** open Claude Code; the handoff is already in context. `/brain handoff` shows it.
- **Teach a project fact once:** `/remember deploy with ./scripts/deploy.sh staging`
- **Teach a preference for every project:** `claudebrain remember --type preference --scope shared/global "answer briefly"`
- **Claude broke something:** `/brain undo --list`, then `/brain undo` or `/brain undo --all`.
- **Accept what Claude learned:** `claudebrain review` in a terminal.
- **Is memory helping?** Open the Stats tab; for a real test turn on Compare with and without (e.g. 1 in 5 sessions).
- **A rule about one file keeps being forgotten:** `/remember never write into vendor/legacy/`; it is shown right
  before Claude touches that folder.
- **Claude believes something wrong:** `claudebrain brief --edit`, or find the memory with `claudebrain ui` and reject it.
- **Before shutting down or switching machines:** `claudebrain flush --wait`.
- **A fact that will stop being true:** `/remember staging is down until Friday --expires 3d`.
- **Make a lesson permanent:** `claudebrain approve ID --claude-md` adds it to the project's `CLAUDE.md`.
- **Morning overview:** `claudebrain brief --all`.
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
| Claude seems to miss things it used to know | Raise Settings > Memory & recall > Core block size, or set Session start to `full` |
| A rule note appears before an unrelated command | Make the memory more specific, or turn off Just-in-time rules |
| A contradiction warning is wrong | It's a word-level check: approve to keep both, or turn off Warn about contradictions |
| Sync says the folder is not found | Plug in and mount the drive, or choose a folder again |
| Anything else seems off | `claudebrain doctor` lists what's wrong and how to fix it |
| Memory page says "unauthorized" | Open it with `claudebrain ui`, not a bookmark: the token is part of the address |
| A memory disappeared from recall | It went back to review (expired, unused or marked wrong): `claudebrain review` shows why |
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
- **CLI** `claudebrain`, the three slash commands, and the memory manager (`claudebrain ui`).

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
  cache/ · checkpoints/ · backups/ · run/ · logs/ · venv/ · bin/
```

**Recall.** The memory block is built once per session, so every call sends the same bytes and Claude's prompt
cache keeps hitting; later prompts get only a small delta. Search covers approved facts, procedures, lessons and
fixes in four layers (profile/local, shared/local, profile/global, shared/global). Ranking combines relevance
(BM25, fused with meaning search when `fastembed` is installed), importance, recency and use: memories Claude
actually uses or marks useful rise; ones marked wrong sink. Age counts from the last use. An hourly sweep sends stale
memories back to review (tagged `review:<reason>`); review shows approved memories sharing 60 % of the words (or
cosine ≥ 0.85 with fastembed) so contradictions are caught.

**Upkeep.** The daemon notes a fingerprint of its code at start; when the files change and nothing runs, it stops and
the next hook starts the new code, keeping open sessions. Weekly backups are export zips; only old backup zips are
ever removed, never memory.

**Session review.** When a session closes, the daemon writes a plain handoff, the history archive and an episode
memory, and queues a job. When you are idle, the job runs `claude -p` (in an empty temp folder, hooks off) and
returns a better handoff, a brief and up to 3 lessons or procedures. A second call checks the draft against the
record, and a hard rule drops any sentence that names a command or file the record never mentions. A failed call
keeps the job queued. Duplicate merging works the same way and its results are also pending.

**Undo.** Before a tool runs, every path it may change is copied to `checkpoints/<session>/` (deduplicated by hash);
after it runs, the new state is recorded. Undo restores a path only if it still matches that state, unless `--force`.

**Sync.** Each machine keeps a full copy; the sync folder is a bridge, recognised by a marker id. Decisions
use content hashes against the last synced state, never clocks (dual-boot clocks disagree). Changed on both sides →
both kept. A drive file that doesn't match the manifest is quarantined; a half-written manifest stops the sync with
`drive-corrupt`. Copies are hash-checked, written to a temp file, fsynced and renamed. `export` / `import` use a zip
with per-file checksums; import rejects unsafe paths and never overwrites. Each sync leaves a token on the drive, so
a drive copied to another drive is recognised as a branch: nothing is rolled back and differing files keep both versions.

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
  sync.py, archive.py folder sync, export / import
  setup_claude.py     shared installer step: hooks, commands, Claude Desktop
  cli.py              `claudebrain` commands
  tray.py             optional tray icon (pystray + pillow) and its start-at-login files
  prompts.py          saved prompts (~/.claudebrain/prompts/, apart from memory), title/intent matching
  care.py             review sweep, similar memories, doctor, CLAUDE.md export, backups, self-restart
  ui.html             memory manager served by the daemon
commands/             /brain /review /remember (copied to ~/.claude/commands)
tests/                offline tests
install-claude.sh     installer for Linux and macOS
install-claude.ps1    installer for Windows
config.example.toml   every setting with its default
OVERVIEW.html         visual overview and interactive walkthrough
```

Run the tests with `python3 -m unittest discover -s tests`. They never call Claude and never touch a real
pendrive: `tests/test_claudecode.py` starts a real daemon in a temp folder and runs every hook as Claude Code does.

## License

MIT, see [LICENSE](LICENSE).
