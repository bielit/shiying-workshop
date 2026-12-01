"""Resolve a route for every requested URL, including redirections."""
import ctypes as c
import fnmatch
import json
import os
import subprocess
import sys
from ctypes import wintypes as w
from urllib.parse import urlsplit

from shared.engine.transport import proxy_url
from ..config import FROZEN, ROOT


def registry():
    if os.name != "nt":
        return {}
    import winreg
    result = {}
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings") as key:
            for name in ("ProxyEnable", "ProxyServer", "ProxyOverride", "AutoConfigURL", "AutoDetect"):
                try:
                    result[name] = winreg.QueryValueEx(key, name)[0]
                except FileNotFoundError:
                    pass
            if "AutoDetect" not in result:
                try:
                    with winreg.OpenKey(key, "Connections") as connections:
                        raw = winreg.QueryValueEx(connections, "DefaultConnectionSettings")[0]
                        result["AutoDetect"] = len(raw) >= 12 and bool(raw[8] & 8)
                except OSError:
                    pass
    except OSError:
        pass
    return result


def bypass(url, patterns, *, suffix=False):
    target = urlsplit(url)
    host = target.hostname.lower().rstrip(".")
    for rule in patterns.replace(",", ";").split(";"):
        rule = rule.strip().lower()
        if not rule:
            continue
        if rule == "<local>" and "." not in host:
            return True
        if fnmatch.fnmatchcase(host, rule) or fnmatch.fnmatchcase(target.netloc.lower(), rule):
            return True
        if suffix and host.endswith("." + rule.lstrip(".")):
            return True
    return False


def select_proxy(raw, scheme):
    values = raw.strip().split()
    first = values[0] if values else ""
    if "=" in raw:
        choices = dict(pair.split("=", 1) for pair in raw.split(";") if "=" in pair)
        first = choices.get(scheme, choices.get("socks", ""))
        if "socks" in choices and scheme not in choices and "://" not in first:
            first = "socks5://" + first
    return proxy_url(first) if first else None


def pac(url, auto_url, detect):
    class Options(c.Structure):
        _fields_ = [("flags", w.DWORD), ("detect", w.DWORD), ("url", w.LPCWSTR),
                    ("reserved", c.c_void_p), ("reserved2", w.DWORD), ("login", w.BOOL)]

    class Info(c.Structure):
        _fields_ = [("access", w.DWORD), ("proxy", c.c_void_p), ("bypass", c.c_void_p)]

    library = c.WinDLL("winhttp", use_last_error=True)
    library.WinHttpOpen.argtypes = [w.LPCWSTR, w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD]
    library.WinHttpOpen.restype = c.c_void_p
    library.WinHttpSetTimeouts.argtypes = [c.c_void_p, c.c_int, c.c_int, c.c_int, c.c_int]
    library.WinHttpGetProxyForUrl.argtypes = [c.c_void_p, w.LPCWSTR, c.POINTER(Options), c.POINTER(Info)]
    library.WinHttpGetProxyForUrl.restype = w.BOOL
    library.WinHttpCloseHandle.argtypes = [c.c_void_p]
    kernel = c.WinDLL("kernel32")
    kernel.GlobalFree.argtypes = [c.c_void_p]
    kernel.GlobalFree.restype = c.c_void_p
    session = library.WinHttpOpen("Shiying", 1, None, None, 0)
    if not session:
        return {"ok": False}
    result = Info()
    try:
        library.WinHttpSetTimeouts(session, 1800, 1800, 1800, 1800)
        options = Options((2 if auto_url else 0) | (1 if detect else 0),
                          3 if detect else 0, auto_url or None, None, 0, False)
        if not library.WinHttpGetProxyForUrl(session, url, c.byref(options), c.byref(result)):
            return {"ok": False}
        return {"ok": True, "proxy": c.wstring_at(result.proxy) if result.proxy else "",
                "bypass": c.wstring_at(result.bypass) if result.bypass else ""}
    finally:
        for pointer in (result.proxy, result.bypass):
            if pointer:
                kernel.GlobalFree(pointer)
        library.WinHttpCloseHandle(session)


def system_route(url):
    cfg = registry()
    env = {key.lower(): value for key, value in os.environ.items()}
    scheme = urlsplit(url).scheme
    if bypass(url, env.get("no_proxy", ""), suffix=True) or bypass(url, cfg.get("ProxyOverride", "")):
        return None
    value = env.get(scheme + "_proxy") or env.get("all_proxy")
    if value:
        return proxy_url(value)
    if cfg.get("AutoConfigURL") or cfg.get("AutoDetect"):
        executable = str(os.path.join(os.path.dirname(sys.executable), "python.exe"))
        args = [sys.executable, "--resolve-proxy"] if FROZEN else [executable, "-m", "desktop.app.platform_win.proxy"]
        try:
            run = subprocess.run(args,
                                 input=json.dumps([url, cfg.get("AutoConfigURL"), bool(cfg.get("AutoDetect"))]),
                                 text=True, capture_output=True, cwd=ROOT, timeout=4,
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=True)
            answer = json.loads(run.stdout)
            if answer["ok"]:
                return None if bypass(url, answer["bypass"]) else select_proxy(answer["proxy"], scheme)
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    if cfg.get("ProxyEnable"):
        return select_proxy(cfg.get("ProxyServer", ""), scheme)
    return None


def main():
    print(json.dumps(pac(*json.load(sys.stdin))))


if __name__ == "__main__":
    main()
