"""A cooperative UI interlock. All live foreground actors must participate before enabling refresh."""
import asyncio
import errno
import fcntl
import os
import stat
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path


@contextmanager
def _file(path):
    # Deployment pre-creates both regular files in an operator-owned directory.
    directory=path.parent.stat(follow_symlinks=False)
    if not stat.S_ISDIR(directory.st_mode) or directory.st_uid not in (0,os.geteuid()) or directory.st_mode & 0o022:
        raise PermissionError("unsafe UI gate directory")
    fd=os.open(path,os.O_RDWR|os.O_NOFOLLOW|os.O_CLOEXEC|os.O_NONBLOCK)
    try:
        st=os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink!=1 or st.st_mode&0o007:
            raise PermissionError("unsafe UI gate file")
        yield fd
    finally:
        os.close(fd)


def _try(fd,mode):
    try:
        fcntl.flock(fd,mode|fcntl.LOCK_NB)
        return True
    except OSError as error:
        if error.errno not in (errno.EACCES,errno.EAGAIN):
            raise
        return False


class UiReservation:
    def __init__(self,fd,acquired):
        self.fd,self.acquired=fd,acquired

    def suspend(self):
        if not self.acquired:raise RuntimeError("UI reservation not held")
        os.pwrite(self.fd,b"manual_handoff_required",0)
        os.fsync(self.fd)


class DeviceGate:
    """Existing screen exclusivity remains local to screen. Both actors outrank maintenance."""
    def __init__(self,root):
        self.intent=Path(root)/"foreground.lock"
        self.device=Path(root)/"device.lock"
        self.screen=Path(root)/"screen-ready.lock"

    @contextmanager
    def screen_server(self):
        """A running, participating screen listener holds this lock until shutdown."""
        with _file(self.screen) as fd:
            if not _try(fd,fcntl.LOCK_EX):
                raise RuntimeError("screen listener already registered")
            yield

    def screen_registered(self):
        with _file(self.screen) as fd:
            return not _try(fd,fcntl.LOCK_SH)

    @contextmanager
    def try_foreground(self):
        """Never wait inside a receiver transaction."""
        with _file(self.intent) as intent, _file(self.device) as device:
            yield _try(intent,fcntl.LOCK_SH) and _try(device,fcntl.LOCK_SH)

    @asynccontextmanager
    async def foreground(self):
        """Hold from screen/command admission through the last native effect, including cleanup."""
        with _file(self.intent) as pending, _file(self.device) as device:
            while not _try(pending,fcntl.LOCK_SH):
                await asyncio.sleep(.025)
            while not _try(device,fcntl.LOCK_SH):
                await asyncio.sleep(.025)
            yield

    def waiting(self):
        with _file(self.intent) as pending:
            return not _try(pending,fcntl.LOCK_EX)

    @contextmanager
    def idle(self):
        """Never queue this low-priority operation behind normal work."""
        with _file(self.device) as device:
            acquired=_try(device,fcntl.LOCK_EX) and not self.waiting()
            yield UiReservation(device,acquired and not os.pread(device,64,0))

    def acknowledge_manual_recovery(self):
        """Call only on explicit operator handback after verifying the device's normal home."""
        with _file(self.device) as device:
            if not _try(device,fcntl.LOCK_EX) or self.waiting():return False
            os.ftruncate(device,0)
            os.fsync(device)
            return True
