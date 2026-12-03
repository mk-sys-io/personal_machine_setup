"""Exclusive mutation lock shared by ark enable/disable/abort and netmgr (N7).

flock, not a pidfile: the kernel drops the lock when the holder dies, so a
crash or the final reboot cannot leave a stale lock. The holder line exists
only so a loser can name it.

Never take this lock from status, logs, or the Timeshift restore hook: the
hook is a child of `ark abort` (which holds it) and would deadlock. A mutator
must not re-acquire a lock it already holds: a second flock on the same file
fails even inside one process.

"""

from __future__ import annotations

import fcntl
import os
from collections.abc import Iterator
from contextlib import contextmanager

from ark import ARK_DATA_DIR

LOCK_PATH = f"{ARK_DATA_DIR}/state/ark.lock"


class MutationLocked(RuntimeError):
    """Another mutator holds state/ark.lock; ark never waits."""


@contextmanager
def held(op: str, path: str = LOCK_PATH) -> Iterator[None]:
    """Hold the exclusive mutation lock for the duration of the block."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.lseek(fd, 0, os.SEEK_SET)
            holder = os.read(fd, 256).decode(errors="replace").strip()
            raise MutationLocked(
                f"{holder or 'another ark operation'} is already running; "
                f"{op} refuses to start"
            ) from None
        os.ftruncate(fd, 0)
        # ftruncate keeps the offset; writing at it would NUL-pad the line.
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, f"{os.getpid()} {op}\n".encode())
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
