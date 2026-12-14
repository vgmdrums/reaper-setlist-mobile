"""
REAPER's Video Window and OBS.

OBS's Window Capture is how REAPER's video gets to the screen; OBS then does the full-screening. Two things get in
the way, and both are window settings that can be changed from outside without touching the project:

* REAPER makes the Video Window a "tool window", which OBS leaves out of its list.      -> always cleared
* It is "owned" by the main window, so Windows keeps it on top of REAPER.
  With "behind" on, it is detached, sized to a full screen of video and kept behind the main window. It must stay
  open (REAPER only draws video into it); OBS captures it fine while it is covered.

REAPER rebuilds the window now and then, so tidy() is run every few seconds.
"""
import sys

GWL_EXSTYLE, GWLP_HWNDPARENT = -20, -8
WS_EX_TOOLWINDOW, WS_EX_TOPMOST = 0x80, 0x8
GW_HWNDNEXT, GW_OWNER = 2, 4
SWP_NOSIZE, SWP_NOMOVE, SWP_NOZORDER, SWP_NOACTIVATE, SWP_FRAMECHANGED, SWP_NOOWNERZORDER = 1, 2, 4, 0x10, 0x20, 0x200
SW_SHOWNOACTIVATE = 4

_api = None
_before = {}            # hwnd -> window rect before it was moved behind REAPER


def _user32():
    global _api
    if _api:
        return _api
    import ctypes
    from ctypes import wintypes as w
    u = ctypes.WinDLL("user32")

    class MONITORINFO(ctypes.Structure):
        _fields_ = [("cbSize", w.DWORD), ("rcMonitor", w.RECT), ("rcWork", w.RECT), ("dwFlags", w.DWORD)]

    for name, res, args in (
        ("FindWindowExW", w.HWND, [w.HWND, w.HWND, w.LPCWSTR, w.LPCWSTR]),
        ("GetWindowLongW", ctypes.c_long, [w.HWND, ctypes.c_int]),
        ("SetWindowLongW", ctypes.c_long, [w.HWND, ctypes.c_int, ctypes.c_long]),
        ("SetWindowLongPtrW", ctypes.c_void_p, [w.HWND, ctypes.c_int, ctypes.c_void_p]),
        ("SetWindowPos", w.BOOL, [w.HWND, w.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint]),
        ("GetWindow", w.HWND, [w.HWND, ctypes.c_uint]),
        ("GetWindowRect", w.BOOL, [w.HWND, ctypes.POINTER(w.RECT)]),
        ("GetClientRect", w.BOOL, [w.HWND, ctypes.POINTER(w.RECT)]),
        ("ClientToScreen", w.BOOL, [w.HWND, ctypes.POINTER(w.POINT)]),
        ("IsZoomed", w.BOOL, [w.HWND]),
        ("IsIconic", w.BOOL, [w.HWND]),
        ("ShowWindow", w.BOOL, [w.HWND, ctypes.c_int]),
        ("GetWindowThreadProcessId", w.DWORD, [w.HWND, ctypes.POINTER(w.DWORD)]),
        ("MonitorFromWindow", w.HMONITOR, [w.HWND, w.DWORD]),
        ("GetMonitorInfoW", w.BOOL, [w.HMONITOR, ctypes.POINTER(MONITORINFO)]),
    ):
        fn = getattr(u, name)
        fn.restype, fn.argtypes = res, args
    _api = (u, ctypes, w, MONITORINFO)
    return _api


def _windows(u, cls):
    h = None
    while True:
        h = u.FindWindowExW(None, h, cls, None)
        if not h:
            return
        yield h


def _pid(u, ctypes, w, h):
    pid = w.DWORD()
    u.GetWindowThreadProcessId(h, ctypes.byref(pid))
    return pid.value


def _rect(u, ctypes, w, h):
    r = w.RECT()
    u.GetWindowRect(h, ctypes.byref(r))
    return (r.left, r.top, r.right - r.left, r.bottom - r.top)


def _full_screen_rect(u, ctypes, w, MONITORINFO, video, main):
    """Where the window has to be for its picture area to be exactly the screen REAPER is on."""
    info = MONITORINFO()
    info.cbSize = ctypes.sizeof(info)
    u.GetMonitorInfoW(u.MonitorFromWindow(main, 2), ctypes.byref(info))
    screen = info.rcMonitor
    x, y, width, height = _rect(u, ctypes, w, video)
    client, origin = w.RECT(), w.POINT(0, 0)
    u.GetClientRect(video, ctypes.byref(client))
    u.ClientToScreen(video, ctypes.byref(origin))
    left, top = origin.x - x, origin.y - y
    right, bottom = width - left - client.right, height - top - client.bottom
    return (screen.left - left, screen.top - top,
            screen.right - screen.left + left + right, screen.bottom - screen.top + top + bottom)


def _is_below(u, video, main):
    h = main
    for _ in range(5000):
        h = u.GetWindow(h, GW_HWNDNEXT)
        if not h:
            return False
        if h == video:
            return True
    return False


def tidy(behind: bool = False) -> int:
    """Applies the settings to every open REAPER video window. Returns how many needed a change. Windows only."""
    if sys.platform != "win32":
        return 0
    u, ctypes, w, MONITORINFO = _user32()
    try:    # real pixels, whatever the display scaling (this thread only)
        set_dpi = ctypes.windll.user32.SetThreadDpiAwarenessContext
        set_dpi.restype, set_dpi.argtypes = ctypes.c_void_p, [ctypes.c_void_p]
        set_dpi(ctypes.c_void_p(-4))
    except (AttributeError, OSError):
        pass

    changed = 0
    mains = {_pid(u, ctypes, w, h): h for h in _windows(u, "REAPERwnd")}
    for video in list(_windows(u, "REAPERVideoMainwnd")):
        did = False
        ex = u.GetWindowLongW(video, GWL_EXSTYLE)
        if ex & WS_EX_TOOLWINDOW:
            u.SetWindowLongW(video, GWL_EXSTYLE, ex & ~WS_EX_TOOLWINDOW)
            u.SetWindowPos(video, None, 0, 0, 0, 0,
                           SWP_NOSIZE | SWP_NOMOVE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED)
            did = True

        main = mains.get(_pid(u, ctypes, w, video))
        if main and behind and not u.IsIconic(main):
            owner = u.GetWindow(video, GW_OWNER)
            if owner:
                _before.setdefault(video, _rect(u, ctypes, w, video))
                u.SetWindowLongPtrW(video, GWLP_HWNDPARENT, None)
                did = True
            if u.IsZoomed(video) or u.IsIconic(video):
                u.ShowWindow(video, SW_SHOWNOACTIVATE)
                did = True
            if ex & WS_EX_TOPMOST:
                u.SetWindowPos(video, w.HWND(-2), 0, 0, 0, 0, SWP_NOSIZE | SWP_NOMOVE | SWP_NOACTIVATE)
                did = True
            want = _full_screen_rect(u, ctypes, w, MONITORINFO, video, main)
            if _rect(u, ctypes, w, video) != want or not _is_below(u, video, main):
                u.SetWindowPos(video, main, *want, SWP_NOACTIVATE | SWP_NOOWNERZORDER)
                did = True
        elif main and not behind and not u.GetWindow(video, GW_OWNER):
            # switched off: give it back to REAPER, where it was
            u.SetWindowLongPtrW(video, GWLP_HWNDPARENT, main)
            x, y, width, height = _before.pop(video, None) or (200, 200, 976, 579)
            u.SetWindowPos(video, None, x, y, width, height, SWP_NOACTIVATE)
            did = True
        changed += did
    return changed
