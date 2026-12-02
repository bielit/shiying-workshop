"""Process-local gate for the shared worker's FFmpeg phase."""
import os

def acquire_windows(name, control):
    from desktop.app.platform_win.job_object import NamedMutex

    mutex = NamedMutex(name)
    try:
        while not mutex.acquire(100):
            if control:
                control.check()
        return mutex
    except BaseException:
        mutex.close()
        raise


def acquire_posix(path, control):
    import fcntl
    import time

    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fd
            except BlockingIOError:
                if control:
                    control.check()
                time.sleep(.1)
    except BaseException:
        os.close(fd)
        raise


name = os.environ.get("SHIYING_CONVERT_MUTEX") if os.name == "nt" else None
path = os.environ.get("SHIYING_CONVERT_LOCK") if os.name != "nt" else None
if name or path:
    try:
        from shared.engine import presets

        original = presets.execute

        def execute(plan, ffprobe="ffprobe", control=None, progress=None):
            gate = acquire_windows(name, control) if name else acquire_posix(path, control)
            try:
                if control:
                    control.check()
                if progress:
                    progress({"stage": "convert", "percent": 0})
                return original(plan, ffprobe, control, progress)
            finally:
                if name:
                    gate.release(gate.handle)
                    gate.close()
                else:
                    os.close(gate)

        presets.execute = execute
    except Exception:
        os._exit(78)
