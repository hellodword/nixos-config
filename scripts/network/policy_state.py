"""Boot-local network control state shared by the observer and policy coordinator."""
import fcntl
import json
import os
import stat
import tempfile
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def locked(path):
    if not path.parent.exists():
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"policy lock must be a regular file: {path}")
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def read(path, default=None):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except FileNotFoundError:
        return default
    try:
        handle = os.fdopen(fd, "r", encoding="utf-8")
    except IsADirectoryError as error:
        os.close(fd)
        raise ValueError(f"policy state is a directory: {path}") from error
    with handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ValueError(f"policy state must be a regular file: {path}")
        return json.load(handle)


def save(path, value, *, public=False):
    save_bytes(path, json.dumps(value).encode(), public=public)


def save_bytes(path, data, *, public=False):
    if not path.parent.exists():
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink():
        raise ValueError(f"policy state destination is a symlink: {path}")
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}-")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            if public and os.getuid() == 0:
                os.fchown(handle.fileno(), 0, 0)
            os.fchmod(handle.fileno(), 0o644 if public else 0o600)
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)
    finally:
        Path(temporary).unlink(missing_ok=True)


def connected(root):
    intent = read(root / "intent.json", {"connected": True})
    if not isinstance(intent, dict) or type(intent.get("connected")) is not bool:
        raise ValueError("invalid network connection intent")
    return intent["connected"]
