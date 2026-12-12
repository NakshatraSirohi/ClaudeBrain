"""Export / import of all memory as a zip with a checksummed manifest. Import merges, never overwrites."""
import datetime
import json
import zipfile
from pathlib import Path, PurePosixPath

from . import config
from .sync import FORMAT, ROOTS, files
from .util import atomic_write, sha256_bytes, sha256_file


def export(dest=None) -> Path:
    h = config.home()
    name = f"claudebrain-export-{datetime.date.today().isoformat()}.zip"
    dest = Path(dest or name)
    if dest.is_dir() or dest.suffix != ".zip":  # `export DIR`: the folder may not exist yet
        dest.mkdir(parents=True, exist_ok=True)
        dest = dest / name
    man = {"format": FORMAT, "profiles": sorted(p.name for p in (h / "profiles").glob("*")), "files": {}}
    tmp = dest.with_suffix(".zip.tmp")
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        for rel, f in sorted(files(h).items()):
            data = f.read_bytes()
            man["files"][rel] = sha256_bytes(data)
            z.writestr(rel, data)
        z.writestr("manifest.json", json.dumps(man, indent=1))
    tmp.replace(dest)
    return dest


def _safe(rel: str) -> bool:
    p = PurePosixPath(rel)
    return (not p.is_absolute() and ".." not in p.parts and ":" not in rel and "\\" not in rel
            and len(p.parts) > 1 and p.parts[0] in ROOTS)


def import_(src, dry_run: bool = False) -> dict:
    h = config.home()
    res = {"new": [], "same": 0, "conflicts": [], "bad": []}
    with zipfile.ZipFile(src) as z:
        man = json.loads(z.read("manifest.json"))
        if man.get("format", 0) > FORMAT:
            raise SystemExit(f"export format {man['format']} is newer than this claudebrain ({FORMAT}); upgrade first")
        for rel, digest in man["files"].items():
            if not _safe(rel):
                res["bad"].append(rel)
                continue
            data = z.read(rel)
            if sha256_bytes(data) != digest:
                res["bad"].append(rel)
                continue
            dst = h / rel
            if dst.exists():
                if sha256_file(dst) == digest:
                    res["same"] += 1
                    continue
                dst = dst.with_name(dst.name + f".conflict-{digest[:8]}")
                res["conflicts"].append(rel)
            else:
                res["new"].append(rel)
            if not dry_run:
                atomic_write(dst, data)
    return res
