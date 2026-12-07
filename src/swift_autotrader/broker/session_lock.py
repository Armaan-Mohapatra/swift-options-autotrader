"""OS-owned locks for the managed OAuth file and its session owner.

Keep the lock inode permanently: deleting a locked file permits a second
process to lock a different inode. OS handles release on process death.
"""
from __future__ import annotations

import errno
import os
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path

SESSION_BUSY_MESSAGE = (
    "Live worker owns the Robinhood session; read status from the database instead"
)


class FileLockTimeout(RuntimeError):
    """Another process did not release the lock before its deadline."""


class SessionOwnerBusy(RuntimeError):
    """The managed login already has an authenticated session owner."""

    def __init__(self) -> None:
        super().__init__(SESSION_BUSY_MESSAGE)


@contextmanager
def exclusive_file_lock(path: Path, *, timeout: float) -> Iterator[None]:
    """Take an exclusive OS lock with a finite deadline; never unlink the file."""
    if timeout < 0:
        raise ValueError("Lock timeout must be nonnegative")
    if path.is_symlink():
        raise RuntimeError("Unsafe OAuth lock path")
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    try:
        # Windows byte-range locks may extend beyond EOF; no initialization
        # write is required. Every process locks the same first byte.
        deadline = time.monotonic() + timeout
        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                elif os.name == "posix":
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                else:
                    raise RuntimeError("Unsupported OAuth locking platform")
                break
            except OSError as exc:
                if exc.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise FileLockTimeout(f"Timed out acquiring OAuth lock: {path.name}") from None
                time.sleep(min(0.05, remaining))
        try:
            yield
        finally:
            if os.name == "nt":
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


@contextmanager
def broker_session_owner(token_path: Path) -> Iterator[None]:
    """Exclusive for the entire authenticated transport lifetime."""
    lock = token_path.with_name(token_path.name + ".session-owner.lock")
    # Catch timeout only while acquiring, not from inside the session body.
    with ExitStack() as stack:
        try:
            stack.enter_context(exclusive_file_lock(lock, timeout=0))
        except FileLockTimeout:
            raise SessionOwnerBusy() from None
        yield
