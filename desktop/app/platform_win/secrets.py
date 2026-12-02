import ctypes as c
import os
from ctypes import wintypes as w

from ..config import data_dir


class Blob(c.Structure):
    _fields_ = [("length", w.DWORD), ("data", c.POINTER(c.c_ubyte))]


def transform(data, decrypt=False):
    crypt = c.WinDLL("crypt32", use_last_error=True)
    kernel = c.WinDLL("kernel32", use_last_error=True)
    kernel.LocalFree.argtypes = [c.c_void_p]
    kernel.LocalFree.restype = c.c_void_p
    func = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    func.argtypes = [c.POINTER(Blob), c.c_void_p, c.c_void_p, c.c_void_p,
                     c.c_void_p, w.DWORD, c.POINTER(Blob)]
    func.restype = w.BOOL
    backing = (c.c_ubyte * len(data)).from_buffer_copy(data)
    source, target = Blob(len(data), backing), Blob()
    if not func(c.byref(source), None, None, None, None, 1, c.byref(target)):
        raise c.WinError(c.get_last_error())
    try:
        return c.string_at(target.data, target.length)
    finally:
        kernel.LocalFree(target.data)


class Secrets:
    def __init__(self, directory=None):
        self.directory = directory if directory is not None else data_dir() / "secrets"

    def write(self, name, text):
        tmp = self.directory / (name + ".pending")
        with tmp.open("wb") as stream:
            stream.write(transform(text.encode("utf-8")))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, self.directory / name)

    def read(self, name):
        path = self.directory / name
        return transform(path.read_bytes(), decrypt=True).decode("utf-8") if path.exists() else ""

    def clear(self, name):
        self.write(name, "")
