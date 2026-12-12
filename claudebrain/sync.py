"""Pendrive bridge: each OS keeps a full local copy; the drive carries changes between them.

Decisions use content hashes only, never clocks (dual-boot clocks disagree).
"""
import contextlib
import json
import os
import secrets
import shutil
import time
from pathlib import Path

from . import config
from .util import atomic_write, sha256_bytes, sha256_file

FORMAT = 1
SYNC_DIR = ".claudebrain-sync"
ROOTS = ("profiles", "shared")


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


def find_drive(cfg) -> Path | None:
    for c in _candidates(cfg):
        try:
            if (c / cfg["sync"]["drive_marker"]).is_file():
                return c
        except OSError:  # empty card reader, no permission, ...
            pass
    return None


def init_drive(cfg, path) -> Path:
    marker = Path(path) / cfg["sync"]["drive_marker"]
    if not marker.exists():
        atomic_write(marker, json.dumps({"id": secrets.token_hex(8)}).encode())
    return marker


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
    drive = find_drive(cfg)
    if not drive:
        return {"status": "no-drive"}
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
                    "quarantined": quarantined}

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
        atomic_write(man_p, json.dumps(manifest).encode())
        atomic_write(state_p, json.dumps(state).encode())
        return {"status": "ok", "drive": str(drive), "pushed": len(push), "pulled": len(pull),
                "conflicts": conflicts, "quarantined": quarantined, "failed": failed}


def status(cfg) -> dict:
    drive = find_drive(cfg)
    if not drive:
        return {"drive": None}
    return {"drive": str(drive)} | sync(cfg, dry_run=True)
