"""Process-local gate for the shared worker's FFmpeg phase."""
import os

name = os.environ.get("SHIYING_CONVERT_MUTEX")
if name:
    try:
        from desktop.app.platform_win.job_object import NamedMutex
        from shared.engine import presets

        original = presets.execute

        def execute(plan, ffprobe="ffprobe", control=None, progress=None):
            mutex = NamedMutex(name)
            try:
                while not mutex.acquire(100):
                    if control:
                        control.check()
                try:
                    if control:
                        control.check()
                    if progress:
                        progress({"stage": "convert", "percent": 0})
                    return original(plan, ffprobe, control, progress)
                finally:
                    mutex.release(mutex.handle)
            finally:
                mutex.close()

        presets.execute = execute
    except Exception:
        os._exit(78)
