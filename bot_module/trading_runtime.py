"""Exclusive same-host recovery for a managed trading process."""

from contextlib import contextmanager
import hashlib
import os
from uuid import uuid4


@contextmanager
def trading_runtime_scope(path, worker):
    if not path:
        yield None
        return
    import fcntl

    # This inode belongs to the host and must not be copied during backup/restore.
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        identity = os.read(fd, 64)
        if not identity:
            identity = uuid4().hex.encode("ascii")
            os.write(fd, identity)
            os.fsync(fd)
        if len(identity) != 32 or any(
            byte not in b"0123456789abcdef" for byte in identity
        ):
            raise ValueError("Invalid host trading runtime identity")
        yield hashlib.sha256(worker.encode() + b":" + identity).hexdigest()
    finally:
        os.close(fd)
