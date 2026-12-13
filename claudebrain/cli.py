"""Command line: `claudebrain <command>` (also used by the /brain, /review, /remember commands)."""
import argparse
import json
import re
import urllib.error
import os
import shlex
import subprocess
import sys
import tempfile
import time
import webbrowser
from pathlib import Path

from . import archive, cache, care, checkpoints, config, embed, history, project, prompts, server, store, sync


def _current() -> dict:
    p = config.home() / "run" / "current.json"
    return json.loads(p.read_text()) if p.exists() else {}


def _ctx(args):
    profile = args.profile or _current().get("profile") or "default"
    return profile, project.resolve(os.getcwd())


def _pending(db):
    cache.refresh(db)
    rows = db.execute("SELECT path FROM mem WHERE status='pending' AND dead=0 ORDER BY created").fetchall()
    return [store.read(p) for (p,) in rows]


def _find(db, prefix, approved=False):
    x = prefix.upper()
    if not x.isalnum():  # ids are letters and digits; also keeps % and _ out of LIKE
        sys.exit(f"bad id {prefix!r}")
    hits = [m for m in _pending(db) if m["id"].startswith(x) or m["id"].endswith(x)]
    if not hits and approved:  # e.g. a wrong approved memory, by the short id recall shows
        rows = db.execute("SELECT path FROM mem WHERE status='approved' AND dead=0 AND (id LIKE ? OR id LIKE ?)",
                          (x + "%", "%" + x)).fetchall()
        hits = [store.read(p) for (p,) in rows]
    if len(hits) != 1:
        sys.exit(f"{'no' if not hits else 'more than one'} {'' if approved else 'pending '}memory matches {prefix!r}")
    return hits[0]


def _show(m, db=None):
    where = m["scope"] + (f" · {m['profile']}" if m["profile"] else "") + (f" · {m['project']}" if m["project"] else "")
    exp = care.expires_of(m["tags"])
    print(f"[{m['id'][-8:]}] {m['type']} · {where} · importance {m['importance']}" + (f" · expires {exp}" if exp else "")
          + f"\n    {m['body']}")
    for r in care.reasons(m["tags"]):
        print(f"    back in review: {care.REASONS.get(r, r)}")
    if db is not None and m["status"] == "pending":
        for oid, body, score in care.similar(db, config.load(), m["id"], m["body"]):
            print(f"    similar to approved [{oid[-8:]}] ({score:.0%}): {' '.join(body.split())[:200]}"
                  "  (reject one of them if they disagree)")


def _conflicts():
    h = config.home()
    return [p for r in sync.ROOTS if (h / r).is_dir() for p in (h / r).rglob("*.conflict-*")]


_open_dbs = []


def _db():
    """Cache connection that main() closes after the command (matters when main runs in-process, as in tests)."""
    db = cache.connect()
    _open_dbs.append(db)
    return db


def cmd_review(args):
    db = _db()
    cache.refresh(db)
    moved = care.sweep(db, config.load())
    if moved:
        print("Moved back to review: " + ", ".join(f"{n} {r}" for r, n in moved.items()) + "\n")
    pending = _pending(db)
    conflicts = _conflicts()
    if not pending and not conflicts:
        return print("Nothing to review.")
    if args.list or not sys.stdin.isatty():
        for m in pending:
            _show(m, db)
        for c in conflicts:
            print(f"[conflict] {c}  (compare with the file without the .conflict-* suffix, then delete one)")
        if pending:
            print("\nApprove with `/brain approve <id>` or reject with `/brain reject <id>` "
                  "(`--scope ...` to move it). Run `claudebrain review` in a terminal for the interactive version.")
        return
    profile, proj = _ctx(args)
    for m in pending:
        _show(m, db)
        while True:
            a = input("  [a]pprove  [c] approve + CLAUDE.md  [r]eject  [e]dit  [s]cope  [n]ext  [q]uit > ").strip().lower()
            if a in ("a", "c"):
                new = store.revise(m, profile, proj["key"], **care.approve_changes(m))
                if a == "c":
                    try:
                        print(f"  added to {care.claude_md(new)}")
                    except ValueError as e:
                        print(f"  not added: {e}")
            elif a == "r":
                store.revise(m, profile, proj["key"], status="rejected")
            elif a == "e":
                text = input("  new text > ").strip()
                if not text:
                    continue
                m = store.revise(m, profile, proj["key"], body=text)
                _show(m)
                continue
            elif a == "s":
                s = input(f"  scope {list(store.SCOPES)} > ").strip()
                if s not in store.SCOPES:
                    continue
                m = store.revise(m, profile, proj["key"], scope=s)
                _show(m)
                continue
            elif a == "q":
                return
            elif a != "n":
                continue
            break
    for c in conflicts:
        print(f"[conflict] {c}")


def cmd_approve(args, status="approved"):
    db = _db()
    m = _find(db, args.id, approved=status == "rejected")
    profile, proj = _ctx(args)
    changes = care.approve_changes(m) if status == "approved" else {"status": status}
    if getattr(args, "scope", None):
        changes["scope"] = args.scope
    new = store.revise(m, profile, proj["key"], **changes)
    print(f"{status}: {new['body']}  ({new['scope']})")
    if getattr(args, "claude_md", False):
        print(f"added to {care.claude_md(new)}")


def cmd_remember(args):
    profile, proj = _ctx(args)
    scope = args.scope or ("shared/local" if proj["key"] else "shared/global")
    exp = care.expiry(args.expires)
    m = store.write(" ".join(args.text), args.type, scope, profile, proj["key"], tags=care.with_expiry([], exp),
                    created_by=f"{profile}@user")
    print(f"remembered ({m['scope']}{', until ' + exp if exp else ''}): {m['body']}")
    db = _db()
    cache.refresh(db)
    for oid, body, score in care.similar(db, config.load(), m["id"], m["body"]):
        print(f"  note: similar to [{oid[-8:]}] ({score:.0%}): {' '.join(body.split())[:200]}"
              f"\n        if it is now wrong: claudebrain reject {oid[-8:]}")


def cmd_status(args):
    profile, proj = _ctx(args)
    cfg = config.load()
    db = _db()
    cache.refresh(db)
    print(f"profile : {profile}")
    print(f"project : {proj['key']}  ({proj['root']})")
    if proj["copy_of"]:
        print(f"  ! this folder looks like a copy of {proj['copy_of']}: run `claudebrain same` or `claudebrain fork`")
    for scope, status, n in db.execute("SELECT scope, status, COUNT(*) FROM mem WHERE dead=0 GROUP BY 1, 2"):
        print(f"  {scope:15} {status:9} {n}")
    try:
        d = server.client("/api/status")
        print(f"daemon  : running (pid {d['pid']}), {d['open_sessions']} open session(s), "
              f"{d['lesson_queue']} session(s) queued for the model")
    except OSError:
        print("daemon  : not running")
    found, problem = sync.targets(cfg)
    print(f"sync    : {problem or ', '.join(map(str, found)) or 'no sync folder (optional)'}")
    from .lessons import claude_cli
    print(f"model   : {claude_cli(cfg) or 'no `claude` CLI found'} (background jobs run `claude -p`)")


def cmd_end(args):
    try:
        print(server.client("/api/end", {"session": "*"}))
    except OSError:
        print("daemon not running; nothing open")


def _activity_line(a: dict) -> str:
    if a.get("warning"):
        print("WARNING: " + a["warning"])
    if a["tasks"]:
        now = __import__("time").time()
        work = "; ".join(f"{'MODEL ' if t['model'] else ''}{t['detail']} ({int(now - t['since'])}s)"
                         for t in a["tasks"].values())
        head = "BUSY - Claude is working" if a["model_busy"] else "busy"
        return f"[{head}] {work} | queue {a['queue']}"
    if a["queue"]:
        return f"[waiting] {a['queue']} session(s) queued for Claude; `claudebrain flush` runs them now"
    return f"[idle] nothing running, queue empty, {a['open_sessions']} open session(s)"


def cmd_activity(args):
    try:
        a = server.client("/api/activity")
    except OSError:
        return print("[off] daemon not running: no background work")
    print(json.dumps(a, indent=1) if args.json else _activity_line(a))


def cmd_watch(args):
    import time
    try:
        while True:
            try:
                line = _activity_line(server.client("/api/activity"))
            except OSError:
                line = "[off] daemon not running"
            print("\r\033[K" + time.strftime("%H:%M:%S ") + line, end="", flush=True)
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print()


def _run_now(path, args):
    try:
        res = server.client(path, {"wait": args.wait}, timeout=None if args.wait else 10)
    except OSError as e:
        return print(f"daemon not reachable ({e}); start it with `claudebrain serve` (or open a Claude Code session)")
    print(json.dumps(res, indent=1))
    if not args.wait:
        print("Started in the background. Follow it with `claudebrain watch` or `/brain activity`.")


def cmd_relink(args):
    projects = project.list_projects()
    if not args.key:
        for k, name in projects.items():
            print(f"  {k}   ({name})")
        return print("\nRun `claudebrain relink <key>` in the project folder.")
    project.relink(os.getcwd(), args.key)
    print(f"this folder now uses memory {args.key}")


def cmd_sync(args):
    cfg = config.load()
    if args.use:
        try:
            chk = sync.use_folder(cfg, args.use, args.new or "")
        except ValueError as e:
            sys.exit(f"can't use {args.use}: {e}")
        for w in chk["warnings"]:
            print(f"note: {w}")
        print(f"sync folder: {chk['path']}")
    elif args.auto:
        sync.use_auto(cfg)
        print("sync folder: auto-detect marked drives")
    res = sync.status(cfg) if args.status else sync.sync(cfg)
    if res.get("status") == "no-drive":
        res["error"] = "no marked drive found: plug one in, or choose a folder (claudebrain sync --use FOLDER)"
    print(json.dumps(res, indent=1))
    if res.get("status") not in ("ok", "dry-run", None):
        sys.exit(1)


def cmd_init_drive(args):
    print(f"created {sync.init_drive(config.load(), args.path)}")


def cmd_export(args):
    print(f"exported to {archive.export(args.dest)}")


def cmd_import(args):
    res = archive.import_(args.zip, args.dry_run)
    print(json.dumps({"new": len(res["new"]), "same": res["same"], "conflicts": res["conflicts"],
                      "bad": res["bad"], "dry_run": args.dry_run}, indent=1))


def cmd_note(args):
    """Show or edit this model's project brief / last-session handoff."""
    if getattr(args, "all", False):
        db = _db()
        cache.refresh(db)
        return print(care.overview_text(db))
    profile, proj = _ctx(args)
    m = store.latest(args.kind, profile, proj["key"])
    if not args.edit:
        return print(m["body"] if m else f"No {args.kind} yet for {profile} · {proj['key']}.")
    with tempfile.NamedTemporaryFile("w+", suffix=".md", delete=False, encoding="utf-8") as f:
        f.write(m["body"] if m else "")
        tmp = f.name
    editor = os.environ.get("EDITOR") or ("notepad" if os.name == "nt" else "nano")
    subprocess.run([*shlex.split(editor), tmp], check=False)
    text = Path(tmp).read_text(encoding="utf-8").strip()
    Path(tmp).unlink(missing_ok=True)
    if text and text != (m or {}).get("body"):
        store.write(text, args.kind, "profile/local", profile, proj["key"], created_by=f"{profile}@user")
        print(f"{args.kind} saved")
    else:
        print("unchanged")


def cmd_history(args):
    profile, proj = _ctx(args)
    if args.session:
        return print(history.read_session(profile, proj["key"], args.session, args.offset))
    db = _db()
    cache.refresh(db)
    print(history.search(db, profile, proj["key"], " ".join(args.query)))


def cmd_tasks(args):
    """The project's task board: list, add TEXT, done ID. Needs no model."""
    profile, proj = _ctx(args)
    if args.action == "add" and not args.text:
        sys.exit("usage: claudebrain tasks add TEXT")
    if args.action == "add":
        t = store.write(" ".join(args.text), "task", "shared/local", profile, proj["key"], created_by=f"{profile}@user")
        return print(f"added [{t['id'][-6:]}] {t['body']}")
    if args.action == "done" and args.text:
        return print(server.done_task(proj["key"], args.text[0], profile))
    tasks = store.open_tasks(proj["key"])
    print("\n".join(f"[{t['id'][-6:]}] {t['body']}" for t in tasks) or "No open tasks.")


def _minutes(text: str) -> float:
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(m|min|h|d)?", text.strip().lower())
    if not m:
        raise SystemExit(f"can't read {text!r}: use e.g. 30m, 2h or 1d")
    return float(m.group(1)) * {"h": 60, "d": 1440}.get(m.group(2) or "m", 1)


def _switch(body: dict) -> dict:
    try:  # through the daemon, so it picks the change up at once
        return server.client("/api/switch", body, timeout=10)
    except (OSError, KeyError, ValueError):
        if body.get("project"):
            config.set_project(body["project"], body["on"])
        if "off" in body:
            config.set_switch(body["off"], body.get("minutes", 0))
        cfg = config.load()
        return config.switch_state(cfg) | {"mode": cfg["switch"]["mode"]}


def cmd_off(args):
    st = _switch({"off": True, "minutes": _minutes(args.duration) if args.duration else 0})
    print("ClaudeBrain is off" + (f" until {time.strftime('%H:%M %d %b', time.localtime(st['until']))}"
                                  if st["until"] else " until you run `claudebrain on`")
          + ". What keeps running is set in Settings > On/Off (undo copies stay on by default).")


def cmd_on(args):
    _switch({"off": False})
    print("ClaudeBrain is on.")


def cmd_project(args):
    key = project.resolve(os.getcwd())["key"]
    st = _switch({"project": key, "on": args.state == "on"})
    print(f"ClaudeBrain is {args.state} for this project ({key}). Projects mode: {st['mode']}.")


def cmd_tray(args):
    from . import tray
    tray.install() if args.install else tray.run()


def cmd_prompt(args):
    """Saved prompts: --list, or --use WORDS [-- extra]. Its output is read by the /brain command (commands/brain.md)."""
    if not args.use:
        ps = prompts.all_()
        return print("\n".join(f"- {p['title']}: {p.get('intent') or '-'}" for p in ps)
                     or "No saved prompts yet. Add them in the memory page (claudebrain ui > Prompts).")
    query = " ".join(args.use)
    try:  # the daemon matches by meaning when its embedding model is loaded
        hits = server.client("/api/prompts", {"action": "match", "query": query}, timeout=10)["matches"]
    except (OSError, KeyError, ValueError):
        hits = prompts.match(query)
    if not hits:
        sys.exit(f"No saved prompt matches {query!r}. See them with /brain prompt --list.")
    if len(hits) > 1:
        print(f"PICK PROMPT: {len(hits)} saved prompts match {query!r}:\n")
        print("\n\n".join(prompts.as_text(p) for p in hits))
        return print('\nAsk the user which one to use, then run /brain prompt --use "<exact title>".')
    p = hits[0]
    print(f"USE PROMPT: {p['title']}\n\n{p['body']}")
    if args.extra:
        print(f"\nExtra instructions for this run:\n{' '.join(args.extra)}")


def cmd_undo(args):
    """Put back what the model changed. Default: the last step of this project's latest session."""
    _, proj = _ctx(args)
    sess = args.session or next((x["session"] for x in checkpoints.sessions(proj["key"]) if x["open"]), None)
    if not sess:
        return print("Nothing to undo for this project.")
    if args.list:
        return print(f"session {sess}\n" + "\n".join(checkpoints.listing(sess)))
    print("\n".join(checkpoints.undo(sess, args.all, args.force, args.dry_run)))


def cmd_rebuild(args):
    (config.home() / "cache" / "brain.sqlite").unlink(missing_ok=True)
    db = _db()
    cache.refresh(db)
    cfg = config.load()
    m = embed.get(cfg, wait=True)
    n = embed.update(db, m, cfg["embed"]["model"])
    print("cache rebuilt" + (f", {n} memories embedded" if m else
                             "" if not cfg["embed"]["enabled"] else " (keyword search only: `pip install fastembed` for meaning search)"))


def cmd_doctor(args):
    db = _db()
    cache.refresh(db)
    mark = {"ok": "ok  ", "warn": "WARN", "fail": "FAIL", "info": "--  "}
    checks = care.doctor(config.load(), db)
    for lvl, name, detail in checks:
        print(f"[{mark[lvl]}] {name:24} {detail}")
    if any(lvl == "fail" for lvl, _, _ in checks):
        sys.exit(1)


def cmd_backup(args):
    cfg = config.load()
    if args.list:
        return print("\n".join(str(b) for b in care.backups(cfg)) or "No backups yet.")
    print(f"backup written: {care.backup(cfg, force=True)}")


def cmd_reset(args):
    what = "EVERYTHING (memories, settings, projects, undo copies)" if args.all else "ALL memories"
    print(f"This deletes {what} on this machine." + ("" if args.no_backup else " A backup zip is saved first."))
    print("Sync is turned off afterwards, so the sync folder keeps its copy.")
    if input("Type DELETE to continue: ").strip() != "DELETE":
        sys.exit("cancelled, nothing deleted")
    body = {"confirm": "DELETE", "everything": args.all, "backup": not args.no_backup}
    try:
        res = server.client("/api/reset", body, timeout=600)  # the daemon holds the cache open: let it do the work
    except urllib.error.HTTPError as e:  # the daemon refused (e.g. backup folder missing): nothing was deleted
        sys.exit(f"reset refused: {e.read().decode(errors='replace')[:300]}")
    except OSError:  # no daemon running: do it here
        res = care.reset(config.load(), args.all, not args.no_backup)
    print(f"deleted: {', '.join(res['removed']) or 'nothing'}")
    if res["backup"]:
        print(f"backup: {res['backup']}  (restore: claudebrain import <zip>)")


def cmd_ui(args):
    port = config.load()["daemon"]["port"]
    try:
        server.client("/api/status")
    except OSError as e:
        sys.exit(f"daemon not reachable ({e}); start a Claude Code session or `claudebrain serve` first")
    # token in the #fragment: browsers never send it to a server; the page removes it from the address bar
    url = f"http://127.0.0.1:{port}/ui#{server.token()}"
    if args.print or not webbrowser.open(url):
        print(url)


def cmd_agents(a):
    if a.mode:
        config.set_per_version(a.mode == "version")
    on = config.load()["agents"]["per_version"]
    print(f"agents: one per {'model version (opus-4-8, opus-5-5 …)' if on else 'model family (opus, sonnet …)'}")
    if a.mode:
        print("from the next prompt on; memory already saved stays in its old agent folder")


def main(argv=None):
    os.umask(0o077)  # memory, exports and checkpoints: readable by you only
    p = argparse.ArgumentParser(prog="claudebrain", description="Memory for Claude Code")
    p.add_argument("--profile", help="agent profile (default: the one Claude Code used last)")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve", help="run the daemon").set_defaults(fn=lambda a: server.serve())
    sub.add_parser("token", help="print the daemon token").set_defaults(fn=lambda a: print(server.token()))
    ag = sub.add_parser("agents", help="one agent per model family (default) or per model version")
    ag.add_argument("mode", nargs="?", choices=("family", "version"))
    ag.set_defaults(fn=cmd_agents)
    sub.add_parser("status").set_defaults(fn=cmd_status)
    sub.add_parser("end", help="close this project's open episode now").set_defaults(fn=cmd_end)
    ac = sub.add_parser("activity", help="is anything running?")
    ac.add_argument("--json", action="store_true")
    ac.set_defaults(fn=cmd_activity)
    w = sub.add_parser("watch", help="live activity line (Ctrl+C to quit)")
    w.add_argument("--interval", type=float, default=1.0)
    w.set_defaults(fn=cmd_watch)
    for name, path, help_ in (("process", "/api/process", "run queued model jobs now (no idle wait)"),
                              ("flush", "/api/flush", "close sessions + run model jobs + sync, now"),
                              ("consolidate", "/api/consolidate", "ask the model to merge near-duplicate memories (pending)")):
        c = sub.add_parser(name, help=help_)
        c.add_argument("--wait", action="store_true", help="block until done")
        c.set_defaults(fn=lambda a, path=path: _run_now(path, a))
    r = sub.add_parser("review", help="review pending lessons")
    r.add_argument("--list", action="store_true")
    r.set_defaults(fn=cmd_review)
    for name, st in (("approve", "approved"), ("reject", "rejected")):
        a = sub.add_parser(name)
        a.add_argument("id", help="memory id or its last characters' prefix shown in review")
        a.add_argument("--scope", choices=store.SCOPES)
        if name == "approve":
            a.add_argument("--claude-md", action="store_true", help="also add it to CLAUDE.md (project, or ~/.claude)")
        a.set_defaults(fn=lambda args, st=st: cmd_approve(args, st))
    m = sub.add_parser("remember", help="save a memory you write yourself (approved)")
    m.add_argument("text", nargs="+")
    m.add_argument("--type", default="fact", choices=["fact", "procedure", "preference", "lesson"])
    m.add_argument("--scope", choices=store.SCOPES)
    m.add_argument("--expires", help="send it back to review after this: 30d, 2w or YYYY-MM-DD")
    m.set_defaults(fn=cmd_remember)
    rl = sub.add_parser("relink", help="attach this folder to an existing project memory")
    rl.add_argument("key", nargs="?")
    rl.set_defaults(fn=cmd_relink)
    sub.add_parser("same", help="this copied folder shares memory with the original").set_defaults(
        fn=lambda a: (project.accept_copy(os.getcwd()), print("ok, sharing memory")))
    sub.add_parser("fork", help="this copied folder gets its own memory").set_defaults(
        fn=lambda a: print(f"forked: {project.fork(os.getcwd())}"))
    s = sub.add_parser("sync", help="sync with the pendrive now")
    s.add_argument("--status", action="store_true")
    s.add_argument("--use", metavar="FOLDER", help="sync with this folder (any drive, partition or folder)")
    s.add_argument("--new", metavar="NAME", help="with --use: create this subfolder in FOLDER and use it")
    s.add_argument("--auto", action="store_true", help="back to auto-detecting marked drives")
    s.set_defaults(fn=cmd_sync)
    i = sub.add_parser("init-drive", help="mark a pendrive as the sync bridge")
    i.add_argument("path", type=Path)
    i.set_defaults(fn=cmd_init_drive)
    e = sub.add_parser("export")
    e.add_argument("dest", nargs="?")
    e.set_defaults(fn=cmd_export)
    im = sub.add_parser("import")
    im.add_argument("zip", type=Path)
    im.add_argument("--dry-run", action="store_true")
    im.set_defaults(fn=cmd_import)
    for kind, help_ in (("brief", "this model's project brief"), ("handoff", "this model's last-session note"),
                        ("plan", "this model's latest plan (from plan mode)")):
        b = sub.add_parser(kind, help=f"show or edit {help_}")
        b.add_argument("--edit", action="store_true")
        if kind == "brief":
            b.add_argument("--all", action="store_true", help="every project: open tasks, reviews, last session")
        b.set_defaults(fn=cmd_note, kind=kind)
    hs = sub.add_parser("history", help="search past sessions of this project, or read one")
    hs.add_argument("query", nargs="*")
    hs.add_argument("--session")
    hs.add_argument("--offset", type=int, default=0)
    hs.set_defaults(fn=cmd_history)
    t = sub.add_parser("tasks", help="project task board: tasks | tasks add TEXT | tasks done ID")
    t.add_argument("action", nargs="?", choices=["list", "add", "done"], default="list")
    t.add_argument("text", nargs="*")
    t.set_defaults(fn=cmd_tasks)
    of = sub.add_parser("off", help="pause ClaudeBrain: off [30m | 2h | 1d]; no duration = until `on`")
    of.add_argument("duration", nargs="?")
    of.set_defaults(fn=cmd_off)
    sub.add_parser("on", help="turn ClaudeBrain back on").set_defaults(fn=cmd_on)
    pj = sub.add_parser("project", help="project on | off: use ClaudeBrain in this project or not")
    pj.add_argument("state", choices=("on", "off"))
    pj.set_defaults(fn=cmd_project)
    tr = sub.add_parser("tray", help="tray icon (optional extra); --install: start it at login")
    tr.add_argument("--install", action="store_true")
    tr.set_defaults(fn=cmd_tray)
    pr = sub.add_parser("prompt", help="saved prompts: prompt --list | prompt --use TITLE-OR-WORDS [-- extra text]")
    g = pr.add_mutually_exclusive_group()
    g.add_argument("--list", action="store_true")
    g.add_argument("--use", nargs="+", metavar="WORDS", help="exact title, or words from its title or intent")
    pr.add_argument("extra", nargs="*", help="after --: added to the prompt for this run")
    pr.set_defaults(fn=cmd_prompt)
    u = sub.add_parser("undo", help="undo the model's last file change (--all: whole session)")
    u.add_argument("--all", action="store_true")
    u.add_argument("--list", action="store_true", help="show the steps that can be undone")
    u.add_argument("--dry-run", action="store_true")
    u.add_argument("--force", action="store_true", help="also overwrite files changed after that step")
    u.add_argument("--session")
    u.set_defaults(fn=cmd_undo)
    sub.add_parser("doctor", help="check the whole setup and say what to fix").set_defaults(fn=cmd_doctor)
    bk = sub.add_parser("backup", help="write a backup zip now (the daemon also makes one weekly)")
    bk.add_argument("--list", action="store_true")
    bk.set_defaults(fn=cmd_backup)
    rs = sub.add_parser("reset", help="delete all memories (or --all: also settings) after a backup; asks first")
    rs.add_argument("--all", action="store_true", help="also reset settings, projects and undo copies")
    rs.add_argument("--no-backup", action="store_true")
    rs.set_defaults(fn=cmd_reset)
    sub.add_parser("rebuild", help="rebuild the search cache from the files").set_defaults(fn=cmd_rebuild)
    ui = sub.add_parser("ui", help="open the memory page in your browser (list, search, approve, edit)")
    ui.add_argument("--print", action="store_true", help="print the URL instead of opening it")
    ui.set_defaults(fn=cmd_ui)
    args = p.parse_args(argv)
    try:
        args.fn(args)
    except ValueError as e:  # bad input (empty text, unknown id): a message, not a traceback
        sys.exit(str(e))
    finally:
        while _open_dbs:
            _open_dbs.pop().close()
