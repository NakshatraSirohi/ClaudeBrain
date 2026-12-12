# ClaudeBrain — Specification v0.3

Long-term memory for **Claude Code** (CLI and the Claude Desktop Code tab, tested on 2.1.327) plus memory tools for the Claude Desktop Chat tab. Memory improves Claude's work over time without retraining.
It works with Claude only (Claude Code, Claude Desktop, the `claude` CLI): no other agent, no other or local model.
Companion pages: [index.html](index.html) (overview) · [walkthrough.html](walkthrough.html) (simulated session) · [README.md](README.md) (install and commands).

**Status:** Claude Code hooks, MCP, Chat tab bridge and `claude -p` background jobs built and tested live in a sandbox and installed for real (§2, §14). The offline test suite passes. Chat tab bridge tested inside Claude Desktop; the Windows and macOS installers are written but not yet run on real machines.

**What it is:** a memory and safety layer (hooks + a local sidecar daemon + an MCP server + a CLI), not a new agent and not a wrapper. Claude Code keeps running the agent loop.

---

## 1. Goals and non-goals

**Goals**
- Persistent memory for Claude Code per project, plus memory shared across projects.
- Continuity: a new session knows the project and where the last one stopped (brief, handoff, open tasks).
- A very large "virtual context": a small summary always in the prompt, the full history searchable on demand.
- Learning through lessons that you approve, not through weight changes.
- Undo of Claude's file changes without git.
- Works with a Claude Pro login: no API key needed for any part.
- Claude only: one Python package `claudebrain`, its own home `~/.claudebrain` and port 47812.

**Non-goals**
- Any other agent or model, local or remote: Claude does everything, background jobs included.
- Non-chat models (e.g. video generators such as Wan 2.2).
- A full GUI app (a small local memory page, `claudebrain ui`, is enough).
- Self-scoring by the model (usage stats and `memory_feedback` cover ranking).

---

## 2. Verified Claude Code facts (tested live on Claude Code 2.1.327)

| Need | Claude Code mechanism |
|---|---|
| Hooks | `hooks.<Event>[{matcher?, hooks: [{type: "command", command, timeout}]}]` in `~/.claude/settings.json`; the hook gets JSON on stdin |
| Fields we use | all: `hook_event_name`, `session_id`, `cwd`, `transcript_path`. UserPromptSubmit: `prompt`. Pre/PostToolUse: `tool_name`, `tool_input` (`file_path`, `notebook_path`, `command`), `tool_use_id`, `tool_response`. PostToolUseFailure: `error`. Stop: `last_assistant_message` |
| Model name | **not** in any hook payload; the transcript JSONL has `message.model` on assistant lines (`<synthetic>` on some, skipped) |
| Inject memory | stdout `{"hookSpecificOutput": {"hookEventName", "additionalContext"}}` from SessionStart, UserPromptSubmit, PostToolUse(Failure) |
| Failed tool | PostToolUse fires only on success; failures fire **PostToolUseFailure** with `error` |
| Compaction | `/compact` fires PreCompact, then SessionStart (`source: "compact"`) again: the memory block is re-added |
| MCP (Code) | `claude mcp add -s user -t http claudebrain <url> -H "Authorization: Bearer …"`; tools appear as `mcp__claudebrain__<tool>` |
| MCP not up at start | the server shows failed, but the first tool call reconnects once the daemon is up |
| MCP (Chat tab) | `claude_desktop_config.json` `mcpServers.<name> = {command, args}` (stdio only for local servers); no hooks |
| Slash commands | `~/.claude/commands/*.md`; `` !`cmd` `` runs only for tools listed in `allowed-tools` |
| Headless call | `claude -p --output-format text --tools "" --strict-mcp-config --setting-sources "" --no-session-persistence --system-prompt …`: uses the CLI login (Pro works), no tools, no hooks, nothing saved |
| Test without touching your setup | `claude -p --setting-sources project --settings <file> --mcp-config <file> --strict-mcp-config` |

---

## 3. Components

```
┌──────── Claude Code (CLI / Desktop Code tab) ────────┐
│  agent loop · tools · permissions                      │
│  hooks → claudebrain-hook (claudebrain/claudecode.py)     │
│    SessionStart / UserPromptSubmit → POST /api/context │
│    PreToolUse → /api/checkpoint  PostToolUse → /api/event
│    Stop → /api/context   PreCompact/SessionEnd → /api/end
│  commands: /brain /review /remember (shell → CLI)      │
│  MCP (http) ───────────┐                               │
└────────────────────────┼───────────────────────────────┘
Claude Desktop Chat tab  │        HTTP 127.0.0.1:47812 + token
  MCP (stdio) → claudebrain-mcp ─► /mcp/global
                         ▼
     claudebrain daemon (Python stdlib, one process) ──► background jobs:
       /mcp, /mcp/global → recall, remember, …          `claude -p` (your login)
       /api  → context, event, checkpoint, end, …
       files (truth) + SQLite FTS5 cache · background thread · activity indicator
                         │
                         ▼
        ~/.claudebrain/  ⇄  pendrive
```

- The daemon listens on `127.0.0.1:47812` only. Every call except `GET /api/health` needs `Authorization: Bearer <token>` (token in `~/.claudebrain/run/token`, mode 0600), and the `Host` header must be `127.0.0.1`/`localhost` (blocks browser DNS rebinding).
- The SessionStart and UserPromptSubmit hooks, and the Chat tab bridge, start the daemon if it isn't running. The daemon stops itself after `idle_timeout_minutes` with no requests, no open sessions and nothing running.
- Why one daemon instead of a stdio MCP server per client: the hooks must reach the same memory on every prompt, and one process also loads the embedding model once.
- **Install:** the package `claudebrain` lives in its own venv (`~/.claudebrain/venv`); the wrappers in `~/.claudebrain/bin/` set `CLAUDEBRAIN_HOME=~/.claudebrain` and run Python with `-P` (never imports from the current folder).

### HTTP API

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/health` | liveness (no auth, no data) |
| GET | `/api/status` | current profile/project, open sessions, queue, memory counts |
| GET | `/api/activity` | the activity indicator (§10) |
| POST | `/api/context` | `{model, model_hint, session, cwd, query, transcript_from, transcript, plan}` → `{text, profile, project, copy_of}` |
| POST | `/api/event` | `{session, call, tool, args, ok, error}` → `{hint}` (known fixes, file notes) |
| POST | `/api/checkpoint` | `{session, call, tool, args, cwd}`: undo copies before a tool runs |
| POST | `/api/end` | `{session?}` close that session (default: this project's open sessions) |
| POST | `/api/sync` | pendrive sync now |
| POST | `/api/process` | `{wait}` run queued model jobs now |
| POST | `/api/flush` | `{wait}` close sessions + run model jobs + sync |
| POST | `/mcp` | MCP over streamable HTTP (JSON responses only); tools use the current project |
| POST | `/mcp/global` | same, but tools see global memory only (Chat tab: no project folder) |

---

## 4. Configuration

### 4.1 `~/.claudebrain/config.toml` (see [config.example.toml](config.example.toml))
```toml
# Claude models get a profile per family (opus, sonnet, haiku, …). [profiles.<name>] match = ["<model id>"] overrides that

[agents]
per_version = false   # true: one profile per version (opus-5-5); `claudebrain agents version|family`

[recall]
budget_tokens = 12000
preferences_tokens = 1500
brief_tokens = 2000
handoff_tokens = 1500
shares = { "profile/local" = 0.35, "shared/local" = 0.25, "profile/global" = 0.20, "shared/global" = 0.20 }

[sync]
interval_minutes = 5
drive_marker = ".claudebrain-root"
drive_dirs = []

[daemon]
port = 47812
idle_timeout_minutes = 30
notify = true

[lessons]
idle_seconds = 120
verify = true        # second call fact-checks the draft
claude_cli = true    # run jobs with `claude -p` (your login)
model = ""           # empty: the model your latest session ran
```
A Claude model matching no profile uses its family name, or its version with `[agents] per_version` (§4.3); an id that is not `claude-<family>…`, or none known yet, uses `default`. Profile names are sanitized for use as folder names.

### 4.2 Claude Code and Claude Desktop config
`install-claude.sh` (Linux, macOS) and `install-claude.ps1` (Windows) set up the venv and wrappers (`.cmd` files on Windows), stop a running daemon, then run `claudebrain.setup_claude`, which writes:
- `claude mcp add -s user -t http claudebrain http://127.0.0.1:47812/mcp -H "Authorization: Bearer <token>"` (the token is stored by Claude Code in `~/.claude.json`, like any MCP header);
- hooks for SessionStart, UserPromptSubmit, PreToolUse (matcher `Edit|Write|MultiEdit|NotebookEdit|Bash|mcp__claudebrain__.*`), PostToolUse, PostToolUseFailure, Stop, PreCompact, SessionEnd in `~/.claude/settings.json`, merged (existing hooks kept, run twice = no duplicates; backup first);
- `/brain`, `/review`, `/remember` from `commands/*.md`, with `allowed-tools: Bash(<wrapper>:*)`;
- `mcpServers.claudebrain = {command: ~/.claudebrain/bin/claudebrain-mcp}` in `claude_desktop_config.json` if Claude Desktop is installed (backup first). Windows: `{command: <venv python.exe>, args: [-P, -m, claudebrain.mcp_stdio], env: {CLAUDEBRAIN_HOME}}`. Config folder: `~/.config/Claude`, `~/Library/Application Support/Claude`, `%APPDATA%\Claude`.
- Windows: hook and command paths use forward slashes (Claude Code runs them through Git Bash).

**Safety:** ClaudeBrain changes no Claude Code permission. Hooks only add context; they never approve or block a tool. A hook error is printed to stderr and the hook exits 0, so Claude Code is never blocked.

### 4.3 Agents and the three memories

An **agent** is a profile. For Claude, `profile_for` maps the model id to its family (`claude-opus-5-5` → `opus`) unless `[profiles]` matches it first; a `[1m]` tag is dropped before any matching; other unknown models use `default`.

| Memory | Scope on disk | Who sees it |
|---|---|---|
| **Local** | `profile/local` | one agent (Claude model), this project: its handoff, brief, history, lessons |
| **Global** | `profile/global` | one agent, every project: how this model should work |
| **Shared** | `shared/local` (this project), `shared/global` (you) | every agent: project facts, fixes, tasks, your preferences |

- The hooks send the model on every call, read from the last 256 KB of the transcript (`message.model` of the newest assistant line). Before the first reply of a new session there is none: SessionStart sends `model_hint` from `claude --model` (Linux: `/proc/$CLAUDE_PID/cmdline`; macOS: `ps`; Windows: not read), else the daemon uses the profile of the last context call (`run/current.json`, survives restarts).
- Claude Code writes the transcript only at the end of a turn, so the first model is known at Stop. If it maps to another profile than the session's memory block was built for, the daemon rebuilds the block for that profile and returns it once, with the next UserPromptSubmit (or PostToolUse) output, headed `(Memory for agent X; it replaces the earlier memory block.)`.
- A `/brain`, `/review` or `/remember` prompt (installed or typed) sets `run/cmd-<session>`; PostToolUse and Stop skip the turn while it exists; the next normal prompt removes it.
- Profile names: `[profiles.<name>] match` first; else the family (`claude-opus-5-5` → `opus`), or with `[agents] per_version = true` the version (`opus-5-5`; a `-YYYYMMDD` suffix is dropped). `claudebrain agents family|version` edits that line; the daemon re-reads `[agents]` on each context call.
- The episode, handoff, history and lessons of a session go to the profile of its latest turn. MCP tools act for the agent and project of the latest hook call; PreToolUse on `mcp__claudebrain__*` makes that the calling session, so two sessions at once (other projects, other agents) don't cross. A daemon binds its port before closing leftover sessions, so a second one started in a race exits without touching live sessions.

---

## 5. Storage layout

```
~/.claudebrain/
  config.toml
  profiles/<profile>/global/{episodic,semantic,procedural,lessons}/
  profiles/<profile>/local/<project-key>/
      {episodic,semantic,procedural,lessons}/
      brief/      <ULID>.md        project brief (latest wins)
      handoff/    <ULID>.md        last-session note (latest wins)
      history/    <ULID>.json.gz   full session archive
  shared/global/{semantic,preferences,lessons}/
  shared/local/<project-key>/{semantic,procedural,lessons}/
  cache/brain.sqlite               rebuildable, never synced
  index.json                       project key → {id, name, paths}
  sync-state.json                  per drive: path → hash at last sync
  run/  token · daemon.json · current.json · activity.json · lesson-queue.json · sessions/*.json
  logs/YYYY-MM-DD.jsonl
  venv/                            installed by install-claude.sh
  bin/  claudebrain · claudebrain-hook · claudebrain-mcp   (wrappers that set CLAUDEBRAIN_HOME)
```

### 5.1 Memory file
One memory = one Markdown file `<ULID>.md`; front-matter values are JSON:
```markdown
---
id: "01JF6Z3K8Q2W7XN4R9T5V0BMCA"
type: "lesson"           # episode | fact | procedure | preference | lesson | brief | handoff
status: "approved"       # pending | approved | rejected
scope: "shared/local"    # profile/global | profile/local | shared/global | shared/local
profile: ""              # set for profile/* scopes
project: "p1-9f3a2c71b0e4d58a"   # set for */local scopes
importance: 0.7
tags: ["pytest", "ci"]
source: "01JF6Y…"        # episode it came from, if any
supersedes: null         # id of the version this replaces
created_by: "cyberstrike-35b@lessons"
---
Run `pytest -x` before declaring a fix done; CI uses strict mode.
```
- Files are **never modified in place**. A change (edit, approve, reject, rescope) writes a new file with `supersedes:` and tombstones the old one (`<ULID>.deleted`, empty, synced).
- ULID time orders files; it never resolves conflicts.

### 5.2 History archive
Gzip JSON per closed session: `{session, profile, project, started, last, transcript: [{role, text}], events: [{tool, args, ok, error}]}`. Messages are capped at 20,000 chars each and 5,000 per session. Written once.

### 5.3 SQLite cache
`mem(path, mtime, id, type, status, scope, profile, project, importance, created, dead)` + `fts(path, body, tags)` + `vec(path, mtime, v)` (phase 6: normalized float32 embeddings); `hfile(path, mtime, profile, project, started)` + `hfts(path, idx, role, text)` (long messages indexed in 2,000-char chunks). Refreshed from files by mtime; safe to delete (`claudebrain rebuild`).

---

## 6. Project identity

1. On first use, create `<project>/.claudebrain-id` = `{"id": <128-bit hex>, "key": "<name>-<16 hex of sha256(id)>"}`.
2. The **key is stored in the file**, so the same folder on another OS, a git clone, or a renamed copy keeps the same memory.
3. Name part: lowercase, `[a-z0-9._-]` only, ≤ 40 chars, `_` prefix for Windows reserved names (`con`, `nul`, `com1`…).
4. Project root = nearest ancestor with `.claudebrain-id`, else the git root, else the working directory.

| Case | Behavior |
|---|---|
| ID file missing | treated as new; `/brain relink` lists memories, `/brain relink <key>` reattaches |
| Same ID in two existing folders (copied) | `/brain status` warns; `/brain same` shares memory, `/brain fork` gives a new key and copies memory |
| Old path gone | treated as a move; `index.json` updated |

---

## 7. Recall (what goes into every prompt)

The daemon builds one block **per session, once** (SessionStart adds it as context; after `/compact` the same bytes are added again). A fixed block keeps the prompt cache valid.
```
<memory>
## Project brief                       ← this profile's latest brief for this project (≤ brief_tokens)
## Last session                        ← this profile's latest handoff (≤ handoff_tokens)
## Latest plan                         ← saved plan, if < 14 days old (from Claude Code plan mode)
## Open tasks                          ← the project's task board (shared by all models)
(Older sessions are archived: use the search_history tool for details.)
## Preferences                         ← shared/global preferences (≤ preferences_tokens)
## Relevant memories                   ← FTS5 search over 4 layers
- [fact · shared/local · id 3KQ7ZX] …
</memory>
```
- Layers searched in order: profile/local, shared/local, profile/global, shared/global. Only `fact`, `procedure`, `lesson`, `fix`; only approved, live files.
- **Later messages:** the UserPromptSubmit hook asks for a *delta*: memories relevant to the new prompt that the block lacks (≤ delta_tokens), added as context to that prompt only.
- **Hybrid search (phase 6, optional):** with `pip install fastembed` the daemon loads a local CPU embedding model (`[embed] model`, default `BAAI/bge-small-en-v1.5`, ~70 MB, downloaded once to `cache/models`) in a background thread and embeds new memories every 30 s. Recall then merges keyword hits and meaning hits (cosine ≥ `min_similarity`, 0.6) by reciprocal rank fusion, so "connection hangs" finds "socket timeout". Brute-force cosine in numpy (fine to ~50k memories). Without fastembed, or while the model loads, recall is keyword-only as before. File and fix lookups stay keyword-only (exact names).
- Ranking: relevance (BM25, or the fused rank in hybrid mode) × (0.5 + importance) × recency (half weight after ~30 days) × **usage**. Usage is local (`run/stats.json`, not synced): `shown`, `used` (the reply repeats ≥ 3 of the memory's distinctive words), and `useful` / `wrong` from the model's `memory_feedback` tool. Usage factor = (1 + used + 2·useful) / (1 + 0.2·shown) × 0.3^wrong.
- **Fading:** a memory leaves *automatic* recall only when it is older than `fade_after_days` (30), was shown ≥ 5 times and never used or marked useful. Nothing is deleted; the `recall` tool still finds faded ones. Tokens ≈ chars ÷ 4.
- **Code-aware recall:** when a tool call names a file (Claude Code's `file_path`/`notebook_path`, mapped to `filePath` by the hook), the daemon searches summary notes only (fact, procedure, lesson, fix; never raw history; not handoff/plan, whose newest copy is already in the session block and older copies are stale) for that file name and returns up to 3 as PostToolUse context, once per file per session.
- **Failure memory:** a failed Bash call (PostToolUseFailure) gets known fixes as context: `fix` memories with the same program name and similar error words. A fix is recorded automatically when a later command with the same program succeeds in the same session (`Command X failed with: … / Fix that worked: Y`), as shared/local, approved.

---

## 8. Sessions, episodes, lessons

- **During a session:** each context call adds the query and any new transcript messages to `run/sessions/<session>.json`; each tool call adds `{tool, args≤500 chars, ok, error}`. File contents are never sent.
- **Session close** happens on: SessionEnd, PreCompact (the session continues as a new episode), `/brain end`, `/brain flush`, idle timeout, a new session in the same project when the old one has been idle > 5 min (so parallel subagent sessions don't close each other), or daemon restart.
- **On close** (no model needed):
  1. history archive written (§5.2);
  2. a mechanical **handoff** written: request, follow-ups, files touched, errors, last reply;
  3. an **episode** memory written (importance rises with errors);
  4. a job `{episode, history}` added to `run/lesson-queue.json`.
- **Model job** (`lessons.review`), one call per closed session, via `claude -p`: input = current brief + episode + transcript (first 5k + last 25k chars); output = `{handoff, brief|null, lessons[0..3]}`, validated (bad JSON → nothing saved; bad scopes → profile scope; importance clamped). Saves a better handoff, a new brief if changed, and lessons as **pending**.
- **Fact check** before saving: (1) the model checks its own draft against the record (`lessons.verify = true`, one extra call) and removes unsupported claims; (2) a hard rule then drops every sentence that names a command (`` `…` ``) or file the full record (old brief, transcript, tool log) never mentions.
- **Plan mode:** when you accept a plan (`ExitPlanMode` succeeds), PostToolUse saves it as the profile's `plan` (profile/local); `/brain plan` shows it. **Task board:** `task_add` / `task_done` / `task_list` MCP tools and `claudebrain tasks`; one file per task under shared/local, so it syncs without conflicts.
- **Undo checkpoints** (`checkpoints.py`): the PreToolUse hook posts Edit/Write/MultiEdit/NotebookEdit/Bash calls to `/api/checkpoint` (call id = `tool_use_id`); the daemon copies every path the call may change into `checkpoints/<session>/blobs/<sha256>` (dedup) with a manifest step. PostToolUse records each path's state after the call. Undo restores a path only if it differs from before; if it also differs from the after-state (changed later by you or another step) it is skipped unless `--force`. Paths the tool created are removed (created directories only with `--force`). Restored directories get back every saved file; files added inside later are kept. Bash parsing covers `rm unlink rmdir shred truncate touch chmod mv cp install ln rsync tee sed -i perl -i dd of=` and `>`/`>>`; variables, substitutions, xargs, `find -delete/-exec`, git and running programs/scripts are listed as warnings in the step. Limits: 20 MB per file, 50 MB / 2000 files per directory. Local only (never synced), pruned after 14 days.
- **Background model:** with `[lessons] claude_cli = true` (default), `lessons.chat` runs `claude -p` (flags in §2) in an empty temp folder with `CLAUDEBRAIN_NO_HOOKS=1`, so the call is never recorded; system messages become `--system-prompt`, the rest stdin. Model: `[lessons] model`, else the model of the latest session (read from the transcript by the Stop hook, kept in daemon memory). Failure or timeout keeps the job queued.
- **Noise control:** prompts starting with `/brain`, `/review`, `/remember` are not sent to the daemon, so they never become queries, transcript, handoffs or lessons. Lessons and `remember` calls whose normalized text matches any existing fact/lesson/procedure/preference/fix (approved, pending or rejected) are dropped. The memory block starts with a fixed rule line: notes can be stale, read files before stating their content, claim no action a tool did not do.
- **Robustness:** model answers are read from the first valid JSON value after `</think>` (chatter or braces around it are ignored; an answer cut off inside `<think>` counts as empty). A failed or timed-out `claude -p` keeps the job queued. The daemon answers 400 to a body that is not a JSON object or has a bad `Content-Length`. The model's `remember` can only save fact/procedure/preference/lesson. Directory snapshots stop counting at the file limit, so `rm -rf ~` is checked fast. CLI input errors print one line, not a traceback.
- **Procedures (phase 7):** the session review may return items with `"type": "procedure"`: numbered steps that worked for a repeatable task (deploy, release, migration). Saved pending like lessons (up to 1,500 chars), recalled like facts.
- **Consolidation (phase 7):** when idle and the lesson queue is empty, at most every `[consolidate] every_hours` (24), the daemon finds pairs of approved memories with the same type, scope, profile and project that are near-duplicates (cosine ≥ 0.9, or word overlap ≥ 0.9 without embeddings), up to `max_pairs` (5), and asks the model to merge each pair. The merged note passes the same hard rule as lessons (no command or file the originals don't name) and is saved **pending** with `source: "merge:<id>,<id>"`. Approving it (CLI, `/review` or the page) tombstones both originals; rejecting it keeps them. A pair is never proposed twice. `claudebrain consolidate [--wait]` runs it now.
- **Memory page (phase 7):** `claudebrain ui` opens `http://127.0.0.1:<port>/ui#<token>`. The page itself holds no data; it reads the token from the URL fragment (never sent to a server), removes it from the address bar, and calls `/api/memories` (list/search by status) and `/api/review` (approve, reject, edit, move scope) with the token. Same Host check as the API.
- Jobs run automatically once you've been idle `idle_seconds`, or immediately with `/brain process` / `/brain flush`. One job at a time. `claude` missing or failing → job stays queued.
- **`/review`** lists pending items and sync conflicts; approve / reject / edit / rescope. Only approved memories are recalled. Brief and handoff need no approval but can be edited (`claudebrain brief|handoff --edit`).

---

## 9. Continuity across sessions and models

- Each Claude model family is its own agent (§4.3): switching from Opus to Haiku switches Local and Global memory; Shared memory stays.
- The hooks append to the session transcript as it happens (prompt, one line per tool call, reply); `transcript_from` is null, so a resumed session appends instead of overwriting.
- A session with no reply and no tool use (failed or aborted) is archived but writes no handoff.
- Jobs run oldest session first, and a job never overwrites the handoff or brief of a newer session.
- Claude can dig into the archive with MCP `search_history(query)` and `read_session(session_id, offset)` (8,000-char pages).

---

## 10. Activity indicator and run-now commands

The daemon tracks running work (`sync`, `model`) and publishes it at `GET /api/activity` and `~/.claudebrain/run/activity.json`:
```json
{"busy": true, "model_busy": true, "tasks": {"model": {"detail": "summarizing a finished session (2 in queue)", "since": 1797000000.0, "model": true}},
 "queue": 2, "open_sessions": 0, "last_sync": {...}}
```
Nothing running **and** `queue` 0 = safe to shut down.

| Where | Indicator |
|---|---|
| Terminal | `claudebrain watch` (live line), `claudebrain activity [--json]` |
| Claude Code | `/brain activity` |
| Desktop | popup when model work starts and ends (`notify-send` on Linux, `osascript` on macOS, tray balloon on Windows; `notify = false` to disable) |

Run now: `/brain process` (queued model jobs), `/brain flush` (close sessions + jobs + sync), `/brain end`, `/brain sync`. CLI versions accept `--wait`.

---

## 11. Pendrive sync

Each OS keeps its own full copy; the pendrive is a bridge.

- **Drive detection:** `drive_dirs`, then mount points (`/media/$USER/*`, `/run/media/$USER/*`, `/media/*`, `/mnt/*`, `/Volumes/*`; Windows: `D:`–`Z:`) containing `.claudebrain-root` (`{"id": …}`). Set up once with `claudebrain init-drive <path>`.
- **Drive layout:** `<drive>/.claudebrain-sync/` mirrors `profiles/` and `shared/` (memories, briefs, handoffs, history), plus `manifest.json` (`{format, files: {path: sha256}}`), `lock`, `quarantine/`.
- **Triggers:** daemon start, every `interval_minutes`, `/brain sync`, `/brain flush`, daemon exit. No drive → skip silently.
- **Decision per file** (local hash L, drive hash D, last-synced hash B): equal → nothing; missing locally → pull; missing on drive or B = D → push; B = L → pull; otherwise conflict → keep local, pull the drive copy as `<name>.conflict-<hash8>` and push it back too, so both machines get it; flag in `/review`. Pulls run before pushes, so the drive copy is read before the local one replaces it.
- **Copy:** read, check hash, write temp, fsync, rename. A drive file whose hash doesn't match the manifest is moved to `quarantine/` and the local copy is pushed again.
- **Lock:** an OS file lock (`flock` / `msvcrt`) held for the whole sync; the drive is in one machine at a time, so this only stops two processes on the same machine.
- **Space:** free ≥ bytes to push + 10 MB, else stop with `drive-full`.
- Clocks are never used (dual-boot clocks disagree). The SQLite cache is never synced.

**Export / import:** `/brain export [dir]` → zip with manifest + sha256 per file. `/brain import <zip> [--dry-run]` verifies checksums, rejects unsafe paths (`..`, absolute, drive letters, anything outside `profiles/`/`shared/`), never overwrites (differences become `.conflict-*`), refuses newer formats.

---

## 12. Commands

| Slash command (Claude Code) | CLI (`claudebrain`) | Does |
|---|---|---|
| `/brain activity` | `claudebrain activity`, `claudebrain watch` | is a background job running? |
| `/brain process` | `claudebrain process [--wait]` | run queued model jobs now |
| `/brain flush` | `claudebrain flush [--wait]` | close sessions + run jobs + sync |
| `/brain status` | `claudebrain status` | profile, project, counts, daemon, drive, `claude` CLI |
| `/brain end` | `claudebrain end` | close this project's open session |
| `/review` | `claudebrain review` (interactive) | pending items and conflicts |
| `/brain approve <id>` / `reject <id>` | same | `--scope` to move it |
| `/remember <text>` | `claudebrain remember …` | save your own memory (approved) |
| `/brain brief`, `/brain handoff` | `--edit` in a terminal | show / edit continuity notes |
| `/brain history <words>` | `--session <id> [--offset n]` | search / read past sessions |
| `/brain relink [key]`, `same`, `fork` | same | project identity |
| `/brain undo [--list\|--all\|--dry-run\|--force]` | same | put back Claude's file changes |
| `/brain tasks [add TEXT\|done ID]` | same | task board |
| `/brain sync [--status]` | same | pendrive |
| `/brain export`, `/brain import` | same | backups |
| — | `claudebrain ui [--print]` | memory page in the browser: search, approve, edit |
| — | `claudebrain consolidate [--wait]` | merge near-duplicate memories now (pending) |
| — | `claudebrain init-drive`, `serve`, `token`, `rebuild` | setup and maintenance (`rebuild` also embeds) |

Model tools (MCP): `recall(query, scope?)`, `remember(text, type?, scope?)` (always pending), `search_history(query)`, `read_session(session_id, offset?)`, `memory_feedback(id, verdict)`, `task_add`, `task_done`, `task_list`. In the Chat tab (`/mcp/global`) they see global memory only; task tools need a project and report that.

---

## 13. Platforms and dependencies

- Claude Code with a logged-in `claude` CLI (Pro plan is enough). Installers for Linux, macOS and Windows; only Linux tested on a real machine.
- Python ≥ 3.11, **standard library only** (MCP and ULIDs are implemented in the package). Optional: `pip install fastembed` (or `pip install -e .[embed]`) for phase 6 meaning search; it brings numpy and onnxruntime. No sqlite-vec: brute-force cosine is enough at this size.
- All paths via `pathlib`. The daemon shells out only for desktop notifications and `claude -p`.
- Platform branches: daemon start (Windows: detached, no window), `--model` detection (Linux `/proc`, macOS `ps`), popups (`notify-send`, `osascript`, tray balloon), pendrive scan (mount points, `/Volumes`, drive letters), sync lock (`fcntl`, `msvcrt`), undo maps Git Bash paths `/c/x` to `C:/x` on Windows, `claude` CLI lookup (PATH, `~/.local/bin`, Homebrew, npm).

---

## 14. Build phases

| # | Phase | State |
|---|---|---|
| 1 | Daemon, config, project ID, profiles, status | built, unit-tested |
| 2 | Events, sessions, episodes | built, unit-tested |
| 3 | Recall | built, unit-tested |
| 4 | Lessons + review | built; **live via `claude -p`** |
| 4a | Continuity: brief, handoff, history | built, unit-tested (model-written summaries untested) |
| 4b | Activity indicator, process / flush | built; jobs run live with `process --wait`; popup via `notify-send` confirmed on screen |
| 5 | Sync, export / import | built; **live on a FAT32 pendrive**: two-machine round trip, conflict (both edits kept), corrupt-file quarantine, export/import |
| 6 | Embeddings + hybrid ranking | built; **live with fastembed 0.9.1** + `bge-small-en-v1.5`: "connection hangs" finds a "socket timeout" memory that keyword search misses |
| 7 | Consolidation, procedures, memory page (`claudebrain ui`) | built, unit-tested; page and its API checked live; consolidation ran live (0 near-duplicate pairs yet, so no merge made) |
| 8 | Claude Code: hooks, MCP, commands, installer | built; 8 hooks + undo + recall tested live in a sandbox |
| 9 | Claude Desktop Chat tab: stdio bridge, `/mcp/global` | built; **tested in Claude Desktop** (recall called from a chat) |
| 10 | Background jobs via `claude -p` (Pro plan, no API key) | built, tested live |
| 11 | Agents per model: wrong-start correction, command turns skipped, home-folder guard, `agents family|version` | built, unit-tested; correction and skipping tested live with Haiku, Sonnet, Opus |
| 12 | Plan-mode plans saved as memories | built, unit-tested; live Haiku run through the real install |
| 13 | Live test round: fastembed installed, pendrive sync, popups, jobs; installer stops a running daemon so hooks and daemon never run different versions | built, tested live |
| 14 | macOS + Windows: `install-claude.ps1`, shared `setup_claude` step, portable daemon start, `--model` via `ps`, macOS popups, Git Bash paths in undo | built, unit-tested; ps1 parsed with pwsh; Linux re-install unchanged; not run on macOS or Windows yet |

Tests: `python3 -m unittest discover -s tests` (never calls Claude, never touches a real pendrive: tests use the marker `.claudebrain-root-test`).

---

## 15. Open questions and next steps

1. Pro usage: background jobs cost about 1–2 calls per finished session plus daily merges; turn off with `claude_cli = false` if limits bite.
2. Run the macOS and Windows installers on real machines (written and unit-tested, not yet run there).
