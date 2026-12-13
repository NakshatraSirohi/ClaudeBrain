"""Sync bridge: each OS keeps a full local copy; a sync folder carries changes between them.

The sync folder is any folder holding the marker file (.claudebrain-root) and the data (.claudebrain-sync/):
the root of a pendrive, a folder on an external HDD/SSD, a partition shared by dual-boot OSes, or a backup
folder on a single machine. Two ways to find it:
- auto (default): every marked folder at the top of a mounted drive or in drive_dirs; all of them are synced
  (two pendrives = two copies).
- chosen folder ([sync] folder): exactly that folder. If it moved (drive letter, mount name), it is found again
  by its marker id ([sync] folder_id). A chosen folder is never created or marked automatically, so an unplugged
  drive's empty mount point never receives data that should go to the drive.

Decisions use content hashes only, never clocks (dual-boot clocks disagree).
"""
import contextlib
import errno
import json
import os
import secrets
import shutil
import sys
import time
from pathlib import Path

from . import config
from .util import atomic_write, sha256_bytes, sha256_file

FORMAT = 1
SYNC_DIR = ".claudebrain-sync"
ROOTS = ("profiles", "shared", "prompts", "desktop")  # prompts: saved prompt templates; desktop: Desktop chat memory


def _candidates(cfg):
    yield from (Path(p) for p in cfg["sync"]["drive_dirs"])
    if os.name == "nt":
        yield from (Path(f"{d}:\\") for d in "DEFGHIJKLMNOPQRSTUVWXYZ")
        return
    user = os.environ.get("USER", "")
    for base in (Path("/media") / user, Path("/run/media") / user, Path("/media"), Path("/mnt"), Path("/Volumes")):
        try:
            yield from (p for p in base.iterdir() if p.is_dir())
        except OSError:
            pass


def _marker_id(folder: Path, cfg) -> str | None:
    """The folder's sync id, or None when it is not a sync folder (or the drive is gone)."""
    try:
        d = json.loads((folder / cfg["sync"]["drive_marker"]).read_text() or "{}")
        return str(d.get("id", "default")) if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


def targets(cfg) -> tuple[list, str]:
    """(sync folders to use, problem). Problem is '' or a sentence for the user."""
    folder, fid = str(cfg["sync"].get("folder") or "").strip(), str(cfg["sync"].get("folder_id") or "")
    if folder:
        p = Path(folder).expanduser()
        got = _marker_id(p, cfg)
        if got is not None and (not fid or got == fid):
            return [p], ""
        if fid:  # moved: another drive letter or mount name. Look one level down too (E:\ClaudeBrain)
            for c in _candidates(cfg):
                for d in (c, *_subdirs(c)):
                    if _marker_id(d, cfg) == fid:
                        return [d], ""
        if got is not None:
            return [], f"{p} is a different sync folder than the one chosen (its id changed); choose it again"
        return [], f"sync folder {p} not found: is the drive plugged in and mounted?"
    seen, out = set(), []
    for c in _candidates(cfg):
        i = _marker_id(c, cfg)
        if i is not None and i not in seen:  # the same folder can show up twice (/media/x and drive_dirs)
            seen.add(i)
            out.append(c)
    return out, ""


def _subdirs(p: Path) -> list:
    try:
        return [d for d in p.iterdir() if d.is_dir() and not d.name.startswith(("$", "."))][:200]
    except OSError:
        return []


def find_drive(cfg) -> Path | None:
    t, _ = targets(cfg)
    return t[0] if t else None


def init_drive(cfg, path) -> Path:
    marker = Path(path) / cfg["sync"]["drive_marker"]
    if not marker.exists():
        atomic_write(marker, json.dumps({"id": secrets.token_hex(8)}).encode())
    return marker


def _mounted(p: Path) -> bool:
    """False when p is under a removable-media folder but on no mounted drive (an unplugged drive's mount point)."""
    if os.name == "nt":
        return True
    r = p.resolve()
    for base in ("/media", "/run/media", "/mnt", "/Volumes"):
        if r.is_relative_to(base):
            return any(os.path.ismount(a) for a in [r, *r.parents] if a.is_relative_to(base) and a != Path(base))
    return True


def check_folder(path, cfg, for_backup: bool = False) -> dict:
    """Is this folder usable for sync (or backups)? {ok, path, problems, warnings, free, total, marker_id}."""
    out = {"ok": False, "path": "", "problems": [], "warnings": [], "free": None, "total": None, "marker_id": None}
    raw = str(path or "").strip()
    p = Path(raw).expanduser()
    if not raw or not p.is_absolute():
        out["problems"].append("give a full path, e.g. /mnt/shared/ClaudeBrain or E:\\ClaudeBrain")
        return out
    out["path"] = str(p)
    home = config.home().resolve()
    r = p.resolve()
    if r == home or r.is_relative_to(home):
        if not for_backup:
            out["problems"].append("this is inside ClaudeBrain's own folder; pick a folder elsewhere")
    elif home.is_relative_to(r) and not for_backup:
        out["problems"].append("this folder contains ClaudeBrain's own folder; pick a folder of its own")
    if not p.exists():
        out["problems"].append("folder does not exist (create it first, or choose its parent and add a new folder)")
        return out
    if not p.is_dir():
        out["problems"].append("this is a file, not a folder")
        return out
    if not _mounted(p):
        out["problems"].append("this folder is not on a mounted drive (is the drive plugged in?); "
                               "data would land on your internal disk")
    try:
        u = shutil.disk_usage(p)
        out["free"], out["total"] = u.free, u.total
        if u.free < 100 * 2**20:
            out["warnings"].append(f"only {u.free // 2**20} MB free")
    except OSError:
        pass
    try:  # the real test: Windows Fast Startup leaves NTFS read-only on Linux, os.access can't tell
        probe = p / f".claudebrain-write-test-{secrets.token_hex(4)}"
        probe.write_bytes(b"x")
        probe.unlink()
    except OSError as e:
        hint = (". A Windows partition is read-only on Linux when Windows used Fast Startup or hibernate: "
                "shut Windows down fully" if e.errno == errno.EROFS else "")
        out["problems"].append(f"can't write here ({e.strerror or e}){hint}")
    out["marker_id"] = _marker_id(p, cfg)
    if not for_backup:
        if out["marker_id"]:
            out["warnings"].append("already a sync folder: this machine will join it and share its memory")
        try:
            if p.stat().st_dev == home.stat().st_dev:
                out["warnings"].append("same disk as your memory: good for dual boot on one disk, "
                                       "but no protection if this disk fails")
        except OSError:
            pass
        low = str(r).lower()
        if any(x in low for x in ("dropbox", "onedrive", "google drive", "googledrive", "icloud")):
            out["warnings"].append("cloud folders can make \"conflicted copy\" files; prefer a local drive")
    out["ok"] = not out["problems"]
    return out


def drives() -> list:
    """Mounted drives and partitions a user might pick: [{path, label, free, total}]."""
    if os.name == "nt":
        roots = [Path(f"{d}:\\") for d in "CDEFGHIJKLMNOPQRSTUVWXYZ" if Path(f"{d}:\\").exists()]
    elif sys.platform == "darwin":
        roots = [Path("/"), *(_subdirs(Path("/Volumes")))]
    else:
        skip = ("proc", "sysfs", "tmpfs", "devtmpfs", "devpts", "cgroup", "cgroup2", "overlay", "squashfs", "securityfs",
                "debugfs", "tracefs", "pstore", "bpf", "mqueue", "hugetlbfs", "configfs", "fusectl", "autofs",
                "efivarfs", "binfmt_misc", "ramfs", "nsfs", "rpc_pipefs", "fuse.portal", "fuse.gvfsd-fuse")
        roots = []
        try:
            for ln in Path("/proc/mounts").read_text().splitlines():
                parts = ln.split()
                if len(parts) > 2 and parts[2] not in skip and not parts[1].startswith(("/boot", "/snap", "/sys", "/proc", "/dev", "/run/user", "/var/lib")):
                    roots.append(Path(parts[1].replace("\\040", " ")))
        except OSError:
            roots = [Path("/")]
        roots.append(Path.home())
    out, seen = [], set()
    for r in roots:
        try:
            u = shutil.disk_usage(r)
        except OSError:
            continue
        if str(r) in seen:
            continue
        seen.add(str(r))
        out.append({"path": str(r), "label": "Home folder" if r == Path.home() else (r.name or str(r)),
                    "free": u.free, "total": u.total})
    return out


def browse(path) -> dict:
    p = Path(str(path or "")).expanduser()
    if not p.is_absolute() or not p.is_dir():
        raise ValueError("not a folder")
    return {"path": str(p), "parent": str(p.parent) if p.parent != p else "",
            "folders": sorted(d.name for d in _subdirs(p))}


def files(root: Path) -> dict:
    """relative posix path -> Path, for synced trees only."""
    out = {}
    for r in ROOTS:
        if (root / r).is_dir():
            for f in (root / r).rglob("*"):
                if f.is_file() and not f.name.endswith(".tmp"):
                    out[f.relative_to(root).as_posix()] = f
    return out


@contextlib.contextmanager
def _lock(path: Path):
    """OS file lock held for the whole sync. The drive is in one machine at a time,
    so this only guards against two harness processes on the same machine."""
    f = open(path, "a+b")
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        yield False
        return
    try:
        yield True
    finally:
        f.close()  # closing releases the lock on both platforms


def _copy(src: Path, dst: Path, expected: str) -> bool:
    data = src.read_bytes()
    if sha256_bytes(data) != expected:
        return False
    atomic_write(dst, data)
    return True


def sync(cfg, dry_run: bool = False) -> dict:
    if not cfg["sync"].get("enabled", True):
        return {"status": "off", "error": "sync is off (Settings > Sync & backup > Sync on)"}
    found, problem = targets(cfg)
    if problem:
        return {"status": "folder-missing", "error": problem}
    if not found:
        return {"status": "no-drive"}
    res = [_sync_one(cfg, d, dry_run) for d in found]
    if len(res) == 1:
        return res[0]
    return {"status": "ok" if all(r["status"] in ("ok", "dry-run") for r in res) else "partial",
            "drives": res, "pushed": sum(r.get("pushed", r.get("push", 0)) for r in res),
            "pulled": sum(r.get("pulled", r.get("pull", 0)) for r in res),
            "conflicts": [c for r in res for c in r.get("conflicts", [])],
            "quarantined": [q for r in res for q in r.get("quarantined", [])],
            "failed": [f for r in res for f in r.get("failed", [])]}


def _sync_one(cfg, drive: Path, dry_run: bool = False) -> dict:
    try:
        did = json.loads((drive / cfg["sync"]["drive_marker"]).read_text() or "{}").get("id", "default")
    except (ValueError, AttributeError):
        return {"status": "drive-corrupt", "drive": str(drive)}
    remote, local = drive / SYNC_DIR, config.home()
    remote.mkdir(exist_ok=True)
    with _lock(remote / "lock") as ok:
        if not ok:
            return {"status": "locked"}
        man_p = remote / "manifest.json"
        try:  # a pendrive pulled mid-write leaves half a file; refuse rather than guess
            manifest = json.loads(man_p.read_text()) if man_p.exists() else {"format": FORMAT, "files": {}}
            manifest["files"]
        except (ValueError, KeyError, TypeError):
            return {"status": "drive-corrupt", "drive": str(drive)}
        if manifest.get("format", FORMAT) > FORMAT:
            return {"status": "drive-format-newer", "drive": str(drive)}
        state_p = local / "sync-state.json"
        state = json.loads(state_p.read_text()) if state_p.exists() else {}
        base = state.setdefault(did, {})
        # A drive copied to another drive (PD-1 -> PD-2) keeps the same id, so "what the drive held last time"
        # may be wrong for this copy. Each sync leaves a token; if our last token is not in this drive's history,
        # the drive is not a descendant of what we last saw: forget the baseline, so differences become
        # kept-both conflicts instead of rolling a newer file back.
        mine = state.get("_tokens", {}).get(did)
        diverged = bool(mine) and mine not in manifest.get("history", [])
        if diverged:
            base.clear()

        L, R = files(local), files(remote)
        push, pull, conflicts, quarantined, failed = [], [], [], [], []
        # shortcut: hashes every file each run; fine for thousands of small files, cache by mtime if slow
        for rel in sorted(L.keys() | R.keys()):
            lh = sha256_file(L[rel]) if rel in L else None
            rh = sha256_file(R[rel]) if rel in R else None
            if rh and manifest["files"].get(rel) not in (None, rh):  # drive copy is corrupt
                quarantined.append(rel)
                if not dry_run:
                    q = remote / "quarantine" / f"{rel}.{int(time.time())}"
                    q.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(R[rel], q)
                    manifest["files"].pop(rel, None)
                rh = None
            if lh == rh:
                if lh:
                    base[rel] = manifest["files"][rel] = lh
            elif lh is None:  # deletions travel as tombstones, so a missing file is simply new
                pull.append((rel, rh, rel))
            elif rh is None or base.get(rel) == rh:
                push.append((rel, lh))
            elif base.get(rel) == lh:
                pull.append((rel, rh, rel))
            else:  # both sides changed: keep both, flag for /review
                conflicts.append(rel)
                pull.append((rel + f".conflict-{rh[:8]}", rh, rel))
                push += [(rel, lh), (rel + f".conflict-{rh[:8]}", rh)]  # the other machine gets the copy too

        need = sum((L.get(p[0]) or R[p[0][:p[0].rfind(".conflict-")]]).stat().st_size for p in push)
        if not dry_run and need and shutil.disk_usage(remote).free < need + 10 * 2**20:
            return {"status": "drive-full", "need_bytes": need}
        if dry_run:
            return {"status": "dry-run", "push": len(push), "pull": len(pull), "conflicts": conflicts,
                    "quarantined": quarantined, "diverged": diverged}

        # pull first: a conflict copy must be read from the drive before our push overwrites it
        for dst_rel, h, src_rel in pull:
            if _copy(R[src_rel], local / dst_rel, h):
                if dst_rel == src_rel:
                    base[src_rel] = manifest["files"][src_rel] = h
            else:
                failed.append(src_rel)
        for rel, h in push:
            if (local / rel).is_file() and _copy(local / rel, remote / rel, h):  # a failed pull leaves no copy
                base[rel] = manifest["files"][rel] = h
            else:
                failed.append(rel)
        token = secrets.token_hex(6)
        manifest["history"] = (manifest.get("history", []) + [token])[-500:]
        state.setdefault("_tokens", {})[did] = token
        atomic_write(man_p, json.dumps(manifest).encode())
        atomic_write(state_p, json.dumps(state).encode())
        return {"status": "ok", "drive": str(drive), "pushed": len(push), "pulled": len(pull),
                "conflicts": conflicts, "quarantined": quarantined, "failed": failed, "diverged": diverged}


def status(cfg) -> dict:
    found, problem = targets(cfg)
    if problem or not found:
        return {"drive": None, "error": problem}
    return {"drive": str(found[0]), "drives": [str(d) for d in found]} | sync(cfg, dry_run=True)


def use_folder(cfg, path, create: str = "") -> dict:
    """Make `path` (or a new subfolder `create` in it) this machine's sync folder: check, mark, save the choice."""
    p = Path(str(path or "")).expanduser()
    if create:
        name = create.strip()
        if not name or any(c in name for c in '/\\:*?"<>|') or name in (".", ".."):
            raise ValueError("bad folder name")
        chk = check_folder(p, cfg, for_backup=True)  # the parent only has to be there and writable
        if not chk["ok"]:
            raise ValueError("; ".join(chk["problems"]))
        p = p / name
        p.mkdir(exist_ok=True)
    chk = check_folder(p, cfg)
    if not chk["ok"]:
        raise ValueError("; ".join(chk["problems"]))
    init_drive(cfg, p)
    fid = _marker_id(p, cfg)
    config.set_value("sync", "folder", str(p))
    config.set_value("sync", "folder_id", fid)
    config.set_value("sync", "enabled", True)  # choosing a folder means: sync with it
    cfg["sync"].update(folder=str(p), folder_id=fid, enabled=True)
    return chk | {"path": str(p), "marker_id": fid}


def use_auto(cfg) -> None:
    config.set_value("sync", "folder", "")
    config.set_value("sync", "folder_id", "")
    cfg["sync"].update(folder="", folder_id="")
