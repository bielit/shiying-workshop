import ctypes as c
from ctypes import wintypes as w


def kernel():
    return c.WinDLL("kernel32", use_last_error=True)


def api(lib, name, result, *args):
    method = getattr(lib, name)
    method.restype = result
    method.argtypes = args
    return method


class BasicLimits(c.Structure):
    _fields_ = [("processTime", c.c_longlong), ("jobTime", c.c_longlong),
                ("flags", w.DWORD), ("minWorkingSet", c.c_size_t),
                ("maxWorkingSet", c.c_size_t), ("activeProcesses", w.DWORD),
                ("affinity", c.c_size_t), ("priorityClass", w.DWORD), ("schedulingClass", w.DWORD)]


class ExtendedLimits(c.Structure):
    _fields_ = [("basic", BasicLimits), ("io", c.c_ulonglong * 6),
                ("processMemory", c.c_size_t), ("jobMemory", c.c_size_t),
                ("peakProcessMemory", c.c_size_t), ("peakJobMemory", c.c_size_t)]


class JobObject:
    def __init__(self):
        dll = kernel()
        self.close_handle = api(dll, "CloseHandle", w.BOOL, w.HANDLE)
        create = api(dll, "CreateJobObjectW", w.HANDLE, c.c_void_p, w.LPCWSTR)
        self.handle = create(None, None)
        if not self.handle:
            raise c.WinError(c.get_last_error())
        limits = ExtendedLimits()
        limits.basic.flags = 0x2000
        configure = api(dll, "SetInformationJobObject", w.BOOL,
                        w.HANDLE, c.c_int, c.c_void_p, w.DWORD)
        if not configure(self.handle, 9, c.byref(limits), c.sizeof(limits)):
            error = c.WinError(c.get_last_error())
            self.close()
            raise error
        self.assign = api(dll, "AssignProcessToJobObject", w.BOOL, w.HANDLE, w.HANDLE)

    def add(self, process):
        if not self.assign(self.handle, int(process._handle)):
            raise c.WinError(c.get_last_error())

    def close(self):
        if self.handle:
            self.close_handle(self.handle)
            self.handle = None


class NamedMutex:
    def __init__(self, name, own=False):
        dll = kernel()
        create = api(dll, "CreateMutexW", w.HANDLE, c.c_void_p, w.BOOL, w.LPCWSTR)
        self.handle = create(None, own, name)
        error = c.get_last_error()
        if not self.handle:
            raise c.WinError(error)
        self.existed = error == 183
        self.wait = api(dll, "WaitForSingleObject", w.DWORD, w.HANDLE, w.DWORD)
        self.release = api(dll, "ReleaseMutex", w.BOOL, w.HANDLE)
        self.close_handle = api(dll, "CloseHandle", w.BOOL, w.HANDLE)

    def acquire(self, timeout):
        result = self.wait(self.handle, timeout)
        if result in (0, 128):
            return True
        if result == 258:
            return False
        raise c.WinError(c.get_last_error())

    def close(self):
        self.close_handle(self.handle)
