import os
from pathlib import Path
import subprocess
import sys

import pytest

from ops.deploy import initial_action_lock as lock


@pytest.fixture
def path(tmp_path, monkeypatch):
    if os.name != 'posix' or os.geteuid() != 0:
        pytest.skip('Control-node Linux root filesystem/locking contract')
    target = tmp_path / 'action.lock'
    monkeypatch.setattr(lock, 'LOCK_PATH', str(target))
    # pytest temp root ancestry is not production /etc; file checks remain real.
    monkeypatch.setattr(lock, 'trusted_parents', lambda _: None)
    return target


def test_other_process_refused_until_original_lock_exits(path):
    code = '''import fcntl,os,sys
fd=os.open(sys.argv[1],os.O_RDWR)
try:
 fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
except BlockingIOError:sys.exit(23)
finally:os.close(fd)
'''
    with lock.exclusive_action():
        assert subprocess.run([sys.executable, '-c', code, str(path)], timeout=10).returncode == 23
        with pytest.raises(ValueError, match='action is running'):
            with lock.exclusive_action():
                pytest.fail('Duplicate action admitted')
    assert subprocess.run([sys.executable, '-c', code, str(path)], timeout=10).returncode == 0
    assert path.exists()  # Never replace/unlink an inode another process may hold.


def test_exception_releases_lock_but_does_not_delete_it(path):
    with pytest.raises(RuntimeError):
        with lock.exclusive_action():
            raise RuntimeError('uncertain external action')
    with lock.exclusive_action():
        assert path.exists()


def test_symlink_or_nonprivate_lock_refused(path):
    other = path.with_name('other')
    other.write_text('')
    path.symlink_to(other)
    with pytest.raises(OSError):
        with lock.exclusive_action():
            pytest.fail('Symlink admitted')
    path.unlink()
    path.write_text('')
    path.chmod(0o644)
    with pytest.raises(ValueError, match='Private root-owned'):
        with lock.exclusive_action():
            pytest.fail('Public lock admitted')
