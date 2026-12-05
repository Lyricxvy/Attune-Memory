"""An OS-owned lock for resumable evaluation output."""

from __future__ import annotations

import errno
import json
import os
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path


class EvaluationBusy(RuntimeError):
    pass


@contextmanager
def evaluation_lock(path: Path):
    # Leave the lock file in place so contenders always lock the same file.
    with path.open("a+b") as handle:
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in {errno.EACCES, errno.EAGAIN}:
                raise EvaluationBusy(str(path)) from exc
            raise
        handle.truncate(0)
        handle.write(json.dumps({
            "pid": os.getpid(),
            "started_at": datetime.now().isoformat(timespec="seconds"),
        }).encode())
        handle.flush()
        yield
