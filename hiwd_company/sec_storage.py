"""Prepare the shared SEC ledger before the entrypoint drops root privileges."""
from contextlib import ExitStack, closing, contextmanager
import fcntl
import os
from pathlib import Path
import sqlite3
import stat


APP_UID = APP_GID = 10001
DATA_ROOT = Path('/data')
LEDGER_NAME = 'budget.sqlite'
LOCK_NAME = 'research-worker.lock'
LEGACY_LOCKS = ('worker.lock', 'adbe-pilot.lock', LOCK_NAME)
SQLITE_SIDECARS = ('-wal', '-shm', '-journal')


def shared_budget(root=DATA_ROOT):
    return root / 'sec-shared' / LEDGER_NAME


def _metadata(path):
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def _root_directory(path, mode, gid):
    path.mkdir(mode=mode, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0:
        raise RuntimeError(f'Unsafe SEC directory: {path}')
    os.chown(path, 0, gid, follow_symlinks=False)
    path.chmod(mode)


@contextmanager
def _regular_file(path, flags, mode=0o600):
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, mode)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise RuntimeError(f'Unsafe SEC storage file: {path}')
        yield fd
    finally:
        os.close(fd)


def _sidecars(path):
    return [path.with_name(path.name + suffix) for suffix in SQLITE_SIDECARS]


def _settle_legacy_ledger(path):
    # SQLite recovers any hot journal and checkpoints committed WAL pages
    # before the main file moves. Refuse a move if a sidecar still exists.
    with ExitStack() as stack:
        for file in (path, *[item for item in _sidecars(path) if _metadata(item)]):
            stack.enter_context(_regular_file(file, os.O_RDONLY))
        with closing(sqlite3.connect(path.as_uri() + '?mode=rw', uri=True, timeout=2)) as db:
            if db.execute('PRAGMA journal_mode=DELETE').fetchone() != ('delete',):
                raise RuntimeError('Unable to checkpoint the existing SEC ledger')
            if db.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
                raise RuntimeError('Existing SEC ledger failed SQLite integrity check')
    if any(_metadata(item) for item in _sidecars(path)):
        raise RuntimeError('Existing SEC ledger still has SQLite sidecars')


def _sync_directory(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def prepare(root=DATA_ROOT):
    root = root.resolve(strict=True)
    private = root / 'maintenance'
    budget = shared_budget(root)
    legacy = private / LEDGER_NAME
    lock = budget.with_name(LOCK_NAME)
    # The application can create databases on the volume. Sticky directories
    # protect the root-owned private directory and shared lock from renames.
    os.chown(root, 0, APP_GID)
    root.chmod(0o1770)
    _root_directory(private, 0o700, 0)
    _root_directory(budget.parent, 0o1770, APP_GID)

    with ExitStack() as stack:
        fd = stack.enter_context(_regular_file(lock, os.O_RDWR | os.O_CREAT))
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.fchown(fd, 0, APP_GID)
        os.fchmod(fd, 0o660)
        old = _metadata(legacy)
        current = _metadata(budget)
        if old and stat.S_ISLNK(old.st_mode):
            if old.st_uid != 0 or os.readlink(legacy) != str(budget) or not current:
                raise RuntimeError('Invalid SEC ledger migration pointer')
        elif old:
            if current or any(_metadata(item) for item in _sidecars(budget)):
                raise RuntimeError('Multiple SEC ledgers found; refusing to select or overwrite one')
            for name in LEGACY_LOCKS:
                old_fd = stack.enter_context(_regular_file(private / name, os.O_RDWR | os.O_CREAT))
                fcntl.flock(old_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            _settle_legacy_ledger(legacy)
            os.rename(legacy, budget)
        elif not current:
            history = (*_sidecars(legacy), *_sidecars(budget), private / 'adbe-pilot', private / 'sources.sqlite')
            if any(_metadata(item) for item in history):
                raise RuntimeError('SEC research history exists without its budget ledger')
            with _regular_file(budget, os.O_WRONLY | os.O_CREAT | os.O_EXCL):
                pass

        for path in (budget, *[item for item in _sidecars(budget) if _metadata(item)]):
            fd = stack.enter_context(_regular_file(path, os.O_RDONLY))
            os.fchown(fd, APP_UID, APP_GID)
            os.fchmod(fd, 0o600)
            os.fsync(fd)
        _sync_directory(budget.parent)
        if not _metadata(legacy):
            # An older operator can locate the same ledger after a rollback.
            # The private path is still inaccessible to the web process.
            legacy.symlink_to(budget)
        _sync_directory(private)
        _sync_directory(root)


if __name__ == '__main__':
    prepare()
