from __future__ import annotations
from typing import Optional


def current_desktop_locked() -> Optional[bool]:
    import ctypes
    import os
    from ctypes import wintypes

    try:
        import win32ts
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        session = wintypes.DWORD()
        if not kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(session)) or not session.value:
            return None
        if win32ts.WTSQuerySessionInformation(None, session.value, win32ts.WTSConnectState) != win32ts.WTSActive:
            return None
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.OpenInputDesktop.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        user32.OpenInputDesktop.restype = wintypes.HANDLE
        user32.GetUserObjectInformationW.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                                    wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
        user32.CloseDesktop.argtypes = [wintypes.HANDLE]
        desktop = user32.OpenInputDesktop(0, False, 0x0001)
        if not desktop:
            return None
        try:
            name, needed = ctypes.create_unicode_buffer(256), wintypes.DWORD()
            if not user32.GetUserObjectInformationW(desktop, 2, name, ctypes.sizeof(name), ctypes.byref(needed)):
                return None
            return name.value.casefold() != "default"
        finally:
            user32.CloseDesktop(desktop)
    except Exception:
        return None


def lookup_account_sid(user: str) -> str:
    import win32security
    return win32security.ConvertSidToStringSid(win32security.LookupAccountName(None, user)[0])


def _user_sid(user: Optional[str]) -> Optional[str]:
    if not user:
        return None
    try:
        return lookup_account_sid(user)
    except Exception:
        return None


def machine_policy_int(winreg, path: str, name: str) -> Optional[int]:
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as key:
            return int(winreg.QueryValueEx(key, name)[0])
    except OSError:
        return None
