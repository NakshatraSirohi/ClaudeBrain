"""Undo checkpoints: copy what a tool is about to change, so `claudebrain undo` can put it back. No git needed.

Layout (local only, never synced): checkpoints/<session>/manifest.json + blobs/<sha256>
manifest = {"session", "project", "cwd", "steps": [{"call", "tool", "t", "undone", "entries", "warnings"}]}
entry    = {"path", "kind": file|dir|link|missing, "blob"|"tree"|"target", "mode", "before", "after"}

Safety rules:
- restore only what differs; if the path changed after the tool ran (you or another tool edited it),
  skip it unless --force, so undo never destroys newer work.
- bash is parsed best effort (rm, mv, cp, sed -i, truncate, tee, >, >> ...). Anything it can't see
  (variables, $(...), find -delete, xargs, scripts, git) is recorded as a warning, not silently missed.
"""
import glob
import hashlib
import itertools
import json
import os
import re
import shlex
import shutil
import stat
import time
from pathlib import Path

from . import config
from .util import atomic_write

MAX_FILE = 20 * 2**20       # bigger files are not copied (warning)
MAX_TREE = 50 * 2**20       # per directory snapshot
MAX_TREE_FILES = 2000
KEEP_DAYS = 14
EMPTY_TREE = "tree:" + hashlib.sha256().hexdigest()  # state() of a dir with no files
EDIT_TOOLS = {"edit", "write", "multiedit", "patch", "apply_patch"}
WRITERS = {"rm": "all", "mkdir": "all", "unlink": "all", "rmdir": "all", "shred": "all", "truncate": "all", "touch": "all",
           "chmod": "all", "mv": "mv", "cp": "dest", "install": "dest", "ln": "dest", "rsync": "dest",
           "tee": "all", "sed": "sed", "perl": "sed", "dd": "dd"}
BLIND = re.compile(r"\$\(|`|\$\{?\w|\beval\b|\bxargs\b|-delete\b|-exec\b|\bgit\s+(checkout|restore|clean|reset|stash|rm|mv)\b")
SHELLS = {"sh", "bash", "zsh", "dash", "python", "python3", "node", "perl", "ruby", "make", "npm", "pip"}


def root() -> Path:
    return config.home() / "checkpoints"


def _sdir(session: str) -> Path:
    return root() / re.sub(r"[^A-Za-z0-9_.-]", "_", session)[:80]


def _load(session: str) -> dict | None:
    p = _sdir(session) / "manifest.json"
    return json.loads(p.read_text()) if p.exists() else None


def _save(m: dict) -> None:
    atomic_write(_sdir(m["session"]) / "manifest.json", json.dumps(m).encode())


def _sha(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def state(p: Path) -> str | None:
    """Content identity of a path now: file hash, link target, tree hash; None if missing."""
    if p.is_symlink():
        return "link:" + os.readlink(p)
    if p.is_file():
        return _sha(p)
    if p.is_dir():
        h = hashlib.sha256()
        for f in sorted(x for x in p.rglob("*") if x.is_file() and not x.is_symlink()):
            h.update(f"{f.relative_to(p).as_posix()}:{_sha(f)}\n".encode())
        return "tree:" + h.hexdigest()
    return None


def _blob(session: str, f: Path) -> str:
    h = _sha(f)
    dst = _sdir(session) / "blobs" / h
    if not dst.exists():
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(f, dst)
    return h


def snap(session: str, p: Path, warn: list) -> dict | None:
    """Copy one path before it changes."""
    e = {"path": str(p), "before": None, "after": None}
    try:
        if p.is_symlink():
            return e | {"kind": "link", "target": os.readlink(p), "before": state(p)}
        if p.is_file():
            if p.stat().st_size > MAX_FILE:
                warn.append(f"{p}: larger than {MAX_FILE >> 20} MB, not saved")
                return None
            return e | {"kind": "file", "blob": _blob(session, p), "mode": stat.S_IMODE(p.stat().st_mode),
                        "before": _sha(p)}
        if p.is_dir():
            # stop at the limit: `rm -rf ~` must not walk millions of files first
            files = list(itertools.islice((x for x in p.rglob("*") if x.is_file() and not x.is_symlink()),
                                          MAX_TREE_FILES + 1))
            if len(files) > MAX_TREE_FILES or sum(x.stat().st_size for x in files) > MAX_TREE:
                warn.append(f"{p}: directory too big to save (over {MAX_TREE_FILES} files or {MAX_TREE >> 20} MB)")
                return None
            tree = {x.relative_to(p).as_posix(): [_blob(session, x), stat.S_IMODE(x.stat().st_mode)] for x in files}
            dirs = [x.relative_to(p).as_posix() for x in p.rglob("*") if x.is_dir()]
            return e | {"kind": "dir", "tree": tree, "dirs": dirs, "before": state(p)}
        return e | {"kind": "missing"}  # the tool will create it: undo removes it
    except OSError as err:
        warn.append(f"{p}: not saved ({err})")
        return None


# ---- which paths will a tool call touch? ----
def _patch_paths(text: str) -> list[str]:
    return re.findall(r"^\*\*\* (?:Add File|Update File|Delete File|Move to): (.+?)\s*$", text or "", re.M)


def _drive_path(word: str, nt: bool = os.name == "nt") -> str:
    """Git Bash (Claude Code's shell on Windows) writes C:\\x as /c/x."""
    m = re.match(r"^/([a-zA-Z])(/|$)", word) if nt else None
    return f"{m.group(1).upper()}:/{word[3:]}" if m else word


def _expand(word: str, cwd: Path) -> list[Path]:
    p = Path(os.path.expanduser(_drive_path(word)))
    p = p if p.is_absolute() else cwd / p
    if any(c in word for c in "*?["):
        return [Path(x) for x in glob.glob(str(p))]
    return [p]


def bash_paths(cmd: str, cwd: Path, warn: list) -> list[Path]:
    """Best effort: files a shell command may write or delete."""
    if BLIND.search(cmd):
        warn.append("uses variables, $(...), xargs, find -delete/-exec or git: only plain paths in it were saved")
    try:
        lex = shlex.shlex(cmd, posix=True, punctuation_chars=";&|<>")
        lex.whitespace_split = True
        toks = list(lex)
    except ValueError:
        warn.append("could not parse the command: nothing saved for it")
        return []
    out, seg = [], []
    for t in toks + [";"]:
        if t and set(t) <= set(";&|<>"):
            if ">" in t:
                seg.append(">")
                continue
            out += _segment(seg, cwd, warn)
            seg = []
        else:
            seg.append(t)
    return out


def _segment(seg: list, cwd: Path, warn: list) -> list[Path]:
    out = []
    while ">" in seg:  # redirection: the next word is written
        i = seg.index(">")
        if i + 1 < len(seg):
            if not re.fullmatch(r"&?\d*", seg[i + 1]) and seg[i + 1] != "/dev/null":
                out += _expand(seg[i + 1], cwd)
            del seg[i:i + 2]
        else:
            del seg[i]
    while seg and (seg[0] in ("sudo", "env", "command", "nohup", "time") or re.match(r"^\w+=", seg[0])):
        seg = seg[1:]
    if not seg:
        return out
    prog, rest = os.path.basename(seg[0]), seg[1:]
    how = WRITERS.get(prog)
    if prog in SHELLS or seg[0].startswith("./"):
        warn.append(f"`{prog}` runs a program/script: files it changes are not known, not saved")
    if not how:
        return out
    words = [w for w in rest if not w.startswith("-")]
    if prog == "dd":
        return out + [p for w in rest if w.startswith("of=") for p in _expand(w[3:], cwd)]
    if how == "sed":
        if not any(w == "--in-place" or (w.startswith("-") and not w.startswith("--") and "i" in w) for w in rest):
            return out
        words = words[1:]  # first non-option word is the script
    if how in ("mv", "dest"):
        if len(words) < 2:
            return out
        dest, srcs = _expand(words[-1], cwd)[0], [p for w in words[:-1] for p in _expand(w, cwd)]
        landed = [dest / s.name for s in srcs] if dest.is_dir() else [dest]
        return out + (srcs if how == "mv" else []) + landed
    return out + [p for w in words for p in _expand(w, cwd)]


def targets(tool: str, args: dict, cwd: Path, warn: list) -> list[Path]:
    tool = tool.lower()
    if tool == "bash":
        return bash_paths(str(args.get("command") or ""), Path(args.get("workdir") or cwd), warn)
    if tool in EDIT_TOOLS:
        names = [args[k] for k in ("filePath", "path", "file") if isinstance(args.get(k), str)]
        names += _patch_paths(str(args.get("patchText") or args.get("patch") or ""))
        return [p for n in names for p in _expand(n, cwd)]
    return []


# ---- the API the daemon uses ----
def before(session: str, call: str, tool: str, args: dict, cwd: str, project: str) -> dict:
    cwd_p = Path(cwd or ".")
    warn = []
    paths = list(dict.fromkeys(p if p.is_symlink() else p.resolve() for p in targets(tool, args, cwd_p, warn)))
    if not paths and not warn:
        return {"saved": 0, "warnings": []}
    m = _load(session) or {"session": session, "project": project, "cwd": str(cwd_p), "steps": []}
    entries = [e for p in paths if (e := snap(session, p, warn))]
    m["steps"].append({"call": call, "tool": tool, "t": time.time(), "undone": False, "done": False,
                       "entries": entries, "warnings": warn,
                       "summary": str(args.get("command") or args.get("filePath") or "")[:200]})
    _save(m)
    return {"saved": len(entries), "warnings": warn}


def after(session: str, call: str) -> None:
    """Record the paths right after the tool: a later difference means someone else changed them."""
    m = _load(session)
    if not m:
        return
    for st in m["steps"]:
        if st["call"] == call:
            for e in st["entries"]:
                try:
                    e["after"] = state(Path(e["path"]))
                except OSError:
                    e["after"] = None
            st["done"] = True
    _save(m)


def _restore(session: str, e: dict) -> None:
    p = Path(e["path"])
    if p.is_symlink() or p.is_file():
        p.unlink()
    elif p.is_dir() and e["kind"] != "dir":
        shutil.rmtree(p)
    if e["kind"] == "missing":
        return
    p.parent.mkdir(parents=True, exist_ok=True)
    if e["kind"] == "link":
        os.symlink(e["target"], p)
    elif e["kind"] == "file":
        shutil.copyfile(_sdir(session) / "blobs" / e["blob"], p)
        os.chmod(p, e["mode"])
    else:  # dir: put back every saved file; files added later inside it stay (never deleted)
        p.mkdir(parents=True, exist_ok=True)
        for d in e.get("dirs", []):
            (p / d).mkdir(parents=True, exist_ok=True)
        for rel, (blob, mode) in e["tree"].items():
            f = p / rel
            if f.is_dir() and not f.is_symlink():
                shutil.rmtree(f)
            elif f.exists() or f.is_symlink():
                f.unlink()
            f.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(_sdir(session) / "blobs" / blob, f)
            os.chmod(f, mode)


def undo(session: str, all_steps: bool = False, force: bool = False, dry_run: bool = False) -> list[str]:
    m = _load(session)
    if not m:
        return ["no checkpoints for that session"]
    out, sim = [], {}  # sim: path -> state a dry run would have left, so later steps see it
    for st in reversed(m["steps"]):
        if st["undone"]:
            continue
        out.append(f"step: {st['tool']} {st['summary']}")
        out += [f"  ! not covered: {w}" for w in st["warnings"]]
        # deepest paths first, so a dir and a file inside it don't fight
        for e in sorted(st["entries"], key=lambda e: -len(e["path"])):
            p = Path(e["path"])
            now = sim[str(p)] if str(p) in sim else state(p)
            if now == e["before"]:
                out.append(f"  = {p} (already as before)")
                continue
            if st.get("done") and now != e["after"] and not force:
                out.append(f"  ? {p} changed again after this step: skipped (--force to overwrite)")
                continue
            # a created dir holding no files loses nothing when removed (mkdir); one with files needs --force
            if e["kind"] == "missing" and (now or "").startswith("tree:") and now != EMPTY_TREE and not force:
                out.append(f"  ? {p} is a directory the tool created and is not empty: left in place (--force to delete)")
                continue
            if dry_run:
                sim[str(p)] = e["before"]
                out.append(f"  would {'remove' if e['kind'] == 'missing' else 'restore'} {p}")
                continue
            try:
                _restore(session, e)
                out.append(f"  {'removed' if e['kind'] == 'missing' else 'restored'} {p}")
            except OSError as err:
                out.append(f"  ! {p}: {err}")
        if not dry_run:
            st["undone"] = True
        if not all_steps:
            break
    if not dry_run:
        _save(m)
    return out or ["nothing left to undo in that session"]


def sessions(project: str | None = None) -> list[dict]:
    """Newest first: [{session, last, steps, open}]."""
    out = []
    for p in root().glob("*/manifest.json") if root().is_dir() else []:
        try:
            m = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        if project is None or m.get("project") == project:
            out.append({"session": m["session"], "last": max((s["t"] for s in m["steps"]), default=0),
                        "steps": len(m["steps"]), "open": sum(not s["undone"] for s in m["steps"])})
    return sorted(out, key=lambda x: -x["last"])


def listing(session: str) -> list[str]:
    m = _load(session) or {"steps": []}
    return [f"{i + 1:3} {'(undone) ' if s['undone'] else ''}{time.strftime('%m-%d %H:%M:%S', time.localtime(s['t']))} "
            f"{s['tool']} {s['summary']}" + "".join(f"\n      ! {w}" for w in s["warnings"])
            for i, s in enumerate(m["steps"])]


def prune(days: int = KEEP_DAYS) -> int:
    n = 0
    for s in sessions():
        if s["last"] and time.time() - s["last"] > days * 86400:
            shutil.rmtree(_sdir(s["session"]), ignore_errors=True)
            n += 1
    return n
