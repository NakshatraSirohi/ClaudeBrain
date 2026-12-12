"""Small helpers shared by all modules."""
import hashlib
import os
import secrets
import tempfile
import time
from pathlib import Path

_B32 = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_last = 0


def ulid() -> str:
    """26-char ULID: 48-bit ms timestamp + 80 random bits, Crockford base32. Sorts by time."""
    global _last
    n = max((int(time.time() * 1000) << 80) | secrets.randbits(80), _last + 1)  # monotonic within one process
    _last = n
    return "".join(_B32[(n >> (5 * i)) & 31] for i in reversed(range(26)))


def ulid_ms(u: str) -> int:
    """Milliseconds encoded in a ULID (first 10 chars)."""
    n = 0
    for c in u[:10]:
        n = n * 32 + _B32.index(c)
    return n


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def atomic_write(path, data: bytes) -> None:
    """Write to a temp file, fsync, rename. Readers see the old or the new file, never half."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def tokens(text: str) -> int:
    # shortcut: chars/4 estimate, swap for the model's tokenizer if budgets drift
    return len(text) // 4 + 1
