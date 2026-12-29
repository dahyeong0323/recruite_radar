from __future__ import annotations

import asyncio
import hashlib
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path

from filelock import FileLock, Timeout


class OperationInProgress(RuntimeError):
    pass


def operation_lock_path(vault_root: Path) -> Path:
    identity = str(Path(vault_root).resolve()).casefold().encode("utf-8")
    digest = hashlib.sha256(identity).hexdigest()[:16]
    return Path(tempfile.gettempdir()) / f"recruiting-radar-{digest}.operation.lock"


@asynccontextmanager
async def operation_lock(vault_root: Path, *, timeout: float = 0.0):
    # Nonblocking attempts avoid orphaned executor acquisitions on cancellation.
    lock = FileLock(operation_lock_path(vault_root), thread_local=False)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        try:
            lock.acquire(timeout=0)
            break
        except Timeout as error:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise OperationInProgress("another Recruiting Radar operation is already running") from error
            await asyncio.sleep(min(0.25, remaining))
    try:
        yield
    finally:
        lock.release()
