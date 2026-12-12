"""Project identity: a random ID stored inside the project, so the key is the same on every OS."""
import hashlib
import json
import re
import secrets
import tempfile
import shutil
from pathlib import Path

from . import config
from .util import atomic_write

ID_FILE = ".claudebrain-id"
_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}


def sanitize(name: str) -> str:
    """Safe on Windows, exFAT and Linux: lowercase, [a-z0-9._-], no reserved names, <= 40 chars."""
    s = re.sub(r"[^a-z0-9._-]+", "-", name.lower())[:40].strip("-. ") or "project"
    return "_" + s if s.split(".")[0] in _RESERVED else s


def find_root(cwd) -> Path:
    cwd = Path(cwd).resolve()
    # an ID file in ~, / or the temp folder would make every non-git folder under it one project:
    # those only count when you work in that folder itself
    shared = {Path.home().resolve(), Path("/").resolve(), Path(tempfile.gettempdir()).resolve()}
    for marker in (ID_FILE, ".git"):
        for d in (cwd, *cwd.parents):
            if d in shared and d != cwd:
                continue
            if (d / marker).exists():
                return d
    return cwd


def _write_id(root: Path, key: str | None = None, pid: str | None = None) -> dict:
    pid = pid or secrets.token_hex(16)
    key = key or f"{sanitize(root.name)}-{hashlib.sha256(pid.encode()).hexdigest()[:16]}"
    data = {"id": pid, "key": key}
    atomic_write(root / ID_FILE, json.dumps(data, indent=1).encode())
    return data


def read_id(root: Path) -> dict | None:
    try:
        d = json.loads((root / ID_FILE).read_text())
    except (OSError, ValueError):
        return None
    return d if isinstance(d, dict) and {"id", "key"} <= d.keys() else None


def load_index() -> dict:
    p = config.home() / "index.json"
    return json.loads(p.read_text()) if p.exists() else {}


def save_index(ix: dict) -> None:
    atomic_write(config.home() / "index.json", json.dumps(ix, indent=1).encode())


def resolve(cwd) -> dict:
    """Return {key, root, name, copy_of}. Creates the ID file on first use.

    copy_of is set when the same ID also lives in another existing folder (project copied):
    memory stays shared until the user runs `claudebrain same` or `claudebrain fork`.
    """
    root = find_root(cwd)
    data = read_id(root) or _write_id(root)
    ix = load_index()
    entry = ix.setdefault(data["key"], {"id": data["id"], "name": root.name, "paths": []})
    copy_of = None
    if str(root) not in entry["paths"]:
        alive = [p for p in entry["paths"] if (read_id(Path(p)) or {}).get("id") == data["id"]]
        if alive:
            copy_of = alive[0]
        else:  # first sight, or the project moved: old paths are gone
            entry["paths"] = [str(root)]
    entry["name"] = root.name
    save_index(ix)
    return {"key": data["key"], "root": root, "name": root.name, "copy_of": copy_of}


def accept_copy(cwd) -> None:
    root = find_root(cwd)
    data = read_id(root)
    ix = load_index()
    ix.setdefault(data["key"], {"id": data["id"], "name": root.name, "paths": []})["paths"].append(str(root))
    save_index(ix)


def _local_dirs(key: str):
    h = config.home()
    for base in [*(h / "profiles").glob("*/local"), h / "shared" / "local"]:
        yield base / key


def fork(cwd) -> str:
    """Give a copied project its own ID and a copy of the memory."""
    root = find_root(cwd)
    old = read_id(root)
    new = _write_id(root)
    for src in _local_dirs(old["key"]):
        if src.exists():
            shutil.copytree(src, src.parent / new["key"])
    ix = load_index()
    ix[new["key"]] = {"id": new["id"], "name": root.name, "paths": [str(root)]}
    save_index(ix)
    return new["key"]


def list_projects() -> dict:
    """key -> display name, for every project that has memory."""
    h, ix = config.home(), load_index()
    keys = {d.name for base in [*(h / "profiles").glob("*/local"), h / "shared" / "local"] if base.is_dir()
            for d in base.iterdir() if d.is_dir()}
    return {k: ix.get(k, {}).get("name", k.rsplit("-", 1)[0]) for k in sorted(keys)}


def relink(cwd, key: str) -> None:
    """Point this folder at an existing project memory."""
    if key not in list_projects():
        raise SystemExit(f"no memory for project key {key!r}")
    root = find_root(cwd)
    ix = load_index()
    pid = ix.get(key, {}).get("id")
    data = _write_id(root, key=key, pid=pid)
    ix.setdefault(key, {"id": data["id"], "name": root.name, "paths": []})["paths"] = [str(root)]
    save_index(ix)
