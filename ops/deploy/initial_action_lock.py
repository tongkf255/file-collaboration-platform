"""One control-node process may mutate first-maintenance state at a time.

Never unlink the lock inode. Process exit releases flock; retained operation
intents still prohibit replay after crashes. This is not a replacement for
database fencing or reconciliation of an already submitted remote request.
"""
from contextlib import contextmanager
from functools import wraps
import os
from pathlib import Path
import stat

from ops.deploy.scheduled_backup import trusted_parents

LOCK_PATH = '/etc/file-platform-maintenance/action.lock'


@contextmanager
def exclusive_action():
    import fcntl
    path = Path(LOCK_PATH)
    trusted_parents(path)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o600:
            raise ValueError('Private root-owned action lock required')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError('Another initial-maintenance action is running') from None
        yield
    finally:
        os.close(fd)


def serialized(action):
    @wraps(action)
    def guarded(*args, **kwargs):
        with exclusive_action():
            return action(*args, **kwargs)
    return guarded
