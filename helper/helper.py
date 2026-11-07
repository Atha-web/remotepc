#!/usr/bin/env python3
"""System-level screen/input helper (Windows). Runs as SYSTEM so it can see and control the
LOCK SCREEN and login screen, which ordinary programs cannot.

  supervisor : runs in session 0 (scheduled task at boot). Keeps one `worker` alive inside the
               active console session, with a SYSTEM token.
  worker     : follows the *input desktop* (Default <-> Winlogon), captures it and injects input.
               Connects to the cloud server itself as role "helper", so it also works when the
               user-level agent is not running (e.g. right after a reboot).
  selftest   : run as a normal user to check capture/input plumbing: helper.py selftest out.jpg

Installed (read-only for normal users) under C:\\ProgramData\\RemoteAccess by install-system.ps1.
"""
import asyncio, ctypes, hashlib, io, json, os, queue, subprocess, sys, threading, time
from ctypes import wintypes as wt
from pathlib import Path

BASE = Path(os.environ.get("RA_HOME", r"C:\ProgramData\RemoteAccess"))
CFG = BASE / "helper.json"
LOGF = BASE / "logs" / "helper-worker.log"
k32 = ctypes.WinDLL("kernel32", use_last_error=True)
adv = ctypes.WinDLL("advapi32", use_last_error=True)
u32 = ctypes.WinDLL("user32", use_last_error=True)
g32 = ctypes.WinDLL("gdi32", use_last_error=True)
VP = ctypes.c_void_p


def log(*a):
    line = time.strftime("%F %T ") + " ".join(str(x) for x in a)
    try:
        LOGF.parent.mkdir(parents=True, exist_ok=True)
        if LOGF.exists() and LOGF.stat().st_size > 1_000_000:
            LOGF.write_text("")
        with open(LOGF, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    try:
        print(line, flush=True)
    except Exception:
        pass


def sig(fn, res, *args):
    fn.restype, fn.argtypes = res, list(args)


# =============================================================== supervisor (session 0)
class STARTUPINFOW(ctypes.Structure):
    _fields_ = [("cb", wt.DWORD), ("lpReserved", wt.LPWSTR), ("lpDesktop", wt.LPWSTR), ("lpTitle", wt.LPWSTR),
                ("dwX", wt.DWORD), ("dwY", wt.DWORD), ("dwXSize", wt.DWORD), ("dwYSize", wt.DWORD),
                ("dwXCountChars", wt.DWORD), ("dwYCountChars", wt.DWORD), ("dwFillAttribute", wt.DWORD),
                ("dwFlags", wt.DWORD), ("wShowWindow", wt.WORD), ("cbReserved2", wt.WORD), ("lpReserved2", VP),
                ("hStdInput", VP), ("hStdOutput", VP), ("hStdError", VP)]


class PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [("hProcess", VP), ("hThread", VP), ("dwProcessId", wt.DWORD), ("dwThreadId", wt.DWORD)]


def launch_in_session(session_id: int, cmdline: str):
    """Start `cmdline` as SYSTEM inside the given interactive session (needs SeTcbPrivilege = SYSTEM)."""
    sig(k32.GetCurrentProcess, VP)
    sig(adv.OpenProcessToken, wt.BOOL, VP, wt.DWORD, ctypes.POINTER(VP))
    sig(adv.DuplicateTokenEx, wt.BOOL, VP, wt.DWORD, VP, ctypes.c_int, ctypes.c_int, ctypes.POINTER(VP))
    sig(adv.SetTokenInformation, wt.BOOL, VP, ctypes.c_int, VP, wt.DWORD)
    sig(adv.CreateProcessAsUserW, wt.BOOL, VP, wt.LPCWSTR, wt.LPWSTR, VP, VP, wt.BOOL, wt.DWORD, VP, wt.LPCWSTR,
        ctypes.POINTER(STARTUPINFOW), ctypes.POINTER(PROCESS_INFORMATION))
    sig(k32.CloseHandle, wt.BOOL, VP)
    tok, dup = VP(), VP()
    if not adv.OpenProcessToken(k32.GetCurrentProcess(), 0xF01FF, ctypes.byref(tok)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        # MAXIMUM_ALLOWED, SecurityImpersonation, TokenPrimary
        if not adv.DuplicateTokenEx(tok, 0x02000000, None, 2, 1, ctypes.byref(dup)):
            raise ctypes.WinError(ctypes.get_last_error())
        sid = wt.DWORD(session_id)
        if not adv.SetTokenInformation(dup, 12, ctypes.byref(sid), ctypes.sizeof(sid)):  # TokenSessionId
            raise ctypes.WinError(ctypes.get_last_error())
        si = STARTUPINFOW()
        si.cb = ctypes.sizeof(si)
        si.lpDesktop = "winsta0\\default"
        pi = PROCESS_INFORMATION()
        buf = ctypes.create_unicode_buffer(cmdline)
        if not adv.CreateProcessAsUserW(dup, None, buf, None, None, False, 0x08000000, None, None,
                                        ctypes.byref(si), ctypes.byref(pi)):  # CREATE_NO_WINDOW
            raise ctypes.WinError(ctypes.get_last_error())
        k32.CloseHandle(pi.hThread)
        return pi.hProcess
    finally:
        k32.CloseHandle(tok)
        if dup:
            k32.CloseHandle(dup)


def supervisor():
    sig(k32.WTSGetActiveConsoleSessionId, wt.DWORD)
    sig(k32.WaitForSingleObject, wt.DWORD, VP, wt.DWORD)
    sig(k32.TerminateProcess, wt.BOOL, VP, wt.UINT)
    sig(k32.CloseHandle, wt.BOOL, VP)
    cmd = f'"{sys.executable}" -s "{Path(__file__).resolve()}" worker'
    cur, h = None, None
    log("supervisor started")
    while True:
        sess = k32.WTSGetActiveConsoleSessionId()
        alive = bool(h) and k32.WaitForSingleObject(h, 0) == 258  # WAIT_TIMEOUT => still running
        if sess != 0xFFFFFFFF and (sess != cur or not alive):
            if alive:
                k32.TerminateProcess(h, 0)
            if h:
                k32.CloseHandle(h)
                h = None
            try:
                h = launch_in_session(sess, cmd)
                cur = sess
                log(f"worker launched in session {sess}")
            except Exception as e:
                log("launch failed:", e)
        time.sleep(3)


# =============================================================== worker: desktop, capture, input
class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG), ("biPlanes", wt.WORD),
                ("biBitCount", wt.WORD), ("biCompression", wt.DWORD), ("biSizeImage", wt.DWORD),
                ("biXPelsPerMeter", wt.LONG), ("biYPelsPerMeter", wt.LONG), ("biClrUsed", wt.DWORD),
                ("biClrImportant", wt.DWORD)]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wt.LONG), ("dy", wt.LONG), ("mouseData", wt.DWORD), ("dwFlags", wt.DWORD),
                ("time", wt.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wt.WORD), ("wScan", wt.WORD), ("dwFlags", wt.DWORD), ("time", wt.DWORD),
                ("dwExtraInfo", ctypes.c_size_t)]


class _U(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wt.DWORD), ("u", _U)]


def _init_winapi():
    sig(u32.OpenInputDesktop, VP, wt.DWORD, wt.BOOL, wt.DWORD)
    sig(u32.SetThreadDesktop, wt.BOOL, VP)
    sig(u32.CloseDesktop, wt.BOOL, VP)
    sig(u32.GetUserObjectInformationW, wt.BOOL, VP, ctypes.c_int, VP, wt.DWORD, ctypes.POINTER(wt.DWORD))
    sig(u32.GetDC, VP, VP)
    sig(u32.ReleaseDC, ctypes.c_int, VP, VP)
    sig(u32.GetSystemMetrics, ctypes.c_int, ctypes.c_int)
    sig(u32.SetCursorPos, wt.BOOL, ctypes.c_int, ctypes.c_int)
    sig(u32.mouse_event, None, wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD, ctypes.c_size_t)
    sig(u32.SendInput, wt.UINT, wt.UINT, ctypes.POINTER(INPUT), ctypes.c_int)
    sig(u32.VkKeyScanW, ctypes.c_short, wt.WCHAR)
    sig(u32.MapVirtualKeyW, wt.UINT, wt.UINT, wt.UINT)
    sig(g32.CreateCompatibleDC, VP, VP)
    sig(g32.CreateCompatibleBitmap, VP, VP, ctypes.c_int, ctypes.c_int)
    sig(g32.SelectObject, VP, VP, VP)
    sig(g32.BitBlt, wt.BOOL, VP, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, VP, ctypes.c_int,
        ctypes.c_int, wt.DWORD)
    sig(g32.GetDIBits, ctypes.c_int, VP, VP, wt.UINT, wt.UINT, VP, VP, wt.UINT)
    sig(g32.DeleteObject, wt.BOOL, VP)
    sig(g32.DeleteDC, wt.BOOL, VP)
    sig(g32.GetStockObject, VP, ctypes.c_int)
    sig(k32.GetModuleHandleW, VP, wt.LPCWSTR)
    sig(u32.OpenDesktopW, VP, wt.LPCWSTR, wt.DWORD, wt.BOOL, wt.DWORD)
    sig(u32.RegisterClassW, wt.WORD, VP)
    sig(u32.CreateWindowExW, VP, wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ctypes.c_int, VP, VP, VP, VP)
    sig(u32.SetLayeredWindowAttributes, wt.BOOL, VP, wt.DWORD, ctypes.c_ubyte, wt.DWORD)
    sig(u32.SetWindowDisplayAffinity, wt.BOOL, VP, wt.DWORD)
    sig(u32.ShowWindow, wt.BOOL, VP, ctypes.c_int)
    sig(u32.SetWindowPos, wt.BOOL, VP, VP, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.UINT)
    sig(u32.DestroyWindow, wt.BOOL, VP)
    sig(u32.PeekMessageW, wt.BOOL, VP, VP, wt.UINT, wt.UINT, wt.UINT)
    sig(u32.TranslateMessage, wt.BOOL, VP)
    sig(u32.DispatchMessageW, ctypes.c_ssize_t, VP)
    sig(u32.DefWindowProcW, ctypes.c_ssize_t, VP, wt.UINT, wt.WPARAM, wt.LPARAM)
    sig(u32.LockWorkStation, wt.BOOL)
    sig(u32.WindowFromPoint, VP, wt.LONG, wt.LONG)
    sig(u32.LoadCursorW, VP, VP, VP)
    sig(u32.CopyIcon, VP, VP)
    sig(u32.CreateCursor, VP, VP, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, VP, VP)
    sig(u32.SetSystemCursor, wt.BOOL, VP, wt.DWORD)
    sig(u32.SystemParametersInfoW, wt.BOOL, wt.UINT, wt.UINT, VP, wt.UINT)


class WNDCLASSW(ctypes.Structure):
    pass


WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, VP, wt.UINT, wt.WPARAM, wt.LPARAM)
WNDCLASSW._fields_ = [("style", wt.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
                      ("cbWndExtra", ctypes.c_int), ("hInstance", VP), ("hIcon", VP), ("hCursor", VP),
                      ("hbrBackground", VP), ("lpszMenuName", wt.LPCWSTR), ("lpszClassName", wt.LPCWSTR)]


class MSG(ctypes.Structure):
    _fields_ = [("hwnd", VP), ("message", wt.UINT), ("wParam", wt.WPARAM), ("lParam", wt.LPARAM), ("time", wt.DWORD),
                ("ptx", wt.LONG), ("pty", wt.LONG)]


def _wndproc(hwnd, msg, wp, lp):
    return u32.DefWindowProcW(hwnd, msg, wp, lp)


_WNDPROC_REF = WNDPROC(_wndproc)  # keep alive for the process lifetime


# The mouse pointer is drawn by Windows above every window, so a cover can't hide it. While privacy mode is on
# the system pointers are swapped for an invisible one (originals are saved and put back afterwards).
CURSOR_IDS = (32512, 32513, 32514, 32515, 32516, 32642, 32643, 32644, 32645, 32646, 32648, 32649, 32650, 32651)
CURSOR_MARK = BASE / "cursors_hidden"
_saved_cursors = {}


def hide_cursors():
    blank_and, blank_xor = (ctypes.c_ubyte * 128)(*([0xFF] * 128)), (ctypes.c_ubyte * 128)()  # 32x32, transparent
    inst = k32.GetModuleHandleW(None)
    try:
        CURSOR_MARK.write_text("1")  # lets a restarted worker repair the pointers if we crash while hidden
    except Exception:
        pass
    for cid in CURSOR_IDS:
        cur = u32.LoadCursorW(None, VP(cid))
        if cur and cid not in _saved_cursors:
            _saved_cursors[cid] = u32.CopyIcon(cur)
        blank = u32.CreateCursor(inst, 0, 0, 32, 32, blank_and, blank_xor)
        if blank:
            u32.SetSystemCursor(blank, cid)  # takes ownership of `blank`


def restore_cursors():
    if _saved_cursors:
        for cid, c in list(_saved_cursors.items()):
            if c:
                u32.SetSystemCursor(c, cid)
        _saved_cursors.clear()
    else:
        u32.SystemParametersInfoW(0x57, 0, None, 0)  # SPI_SETCURSORS: reload from the registry scheme
    try:
        CURSOR_MARK.unlink()
    except Exception:
        pass


class Privacy:
    """Black, click-through, topmost cover over the physical screen that is EXCLUDED from screen capture,
    so the phone still sees the real desktop. It is a window owned by the SYSTEM worker: it takes no focus,
    ordinary programs cannot close it, and it disappears if the worker dies. Fails safe: if Windows will not
    exclude it from capture it is never shown (otherwise the phone would see black too)."""
    CLASS = "RemoteAccessPrivacyCover"

    def __init__(self):
        self.on, self.hwnd, self.error = False, None, None
        self._stop, self._ready, self._ok, self._t = threading.Event(), threading.Event(), False, None

    def set(self, on: bool):
        if on and not self.on:
            self._stop.clear()
            self._ready.clear()
            self._ok, self.error = False, None
            self._t = threading.Thread(target=self._run, daemon=True)
            self._t.start()
            self._ready.wait(5)
            if not self._ok:
                raise RuntimeError(self.error or "privacy cover failed to start")
            self.on = True
        elif not on and self.on:
            self._stop.set()
            self._t.join(3)
            self.on = False

    def _run(self):
        hwnd = None
        try:
            hd = u32.OpenDesktopW("Default", 0, False, 0x10000000)
            if not hd or not u32.SetThreadDesktop(hd):
                raise OSError("cannot attach to the Default desktop")
            inst = k32.GetModuleHandleW(None)
            wc = WNDCLASSW()
            wc.lpfnWndProc, wc.hInstance, wc.hbrBackground, wc.lpszClassName = _WNDPROC_REF, inst, g32.GetStockObject(4), self.CLASS
            u32.RegisterClassW(ctypes.byref(wc))  # 'already exists' on re-enable is fine
            x, y, w, h = (u32.GetSystemMetrics(i) for i in (76, 77, 78, 79))  # whole virtual screen
            # TOPMOST | TOOLWINDOW | TRANSPARENT (click-through) | LAYERED | NOACTIVATE (never takes focus)
            ex = 0x8 | 0x80 | 0x20 | 0x80000 | 0x08000000
            hwnd = u32.CreateWindowExW(ex, self.CLASS, "RemoteAccessPrivacy", 0x80000000, x, y, w, h, None, None, inst, None)
            if not hwnd:
                raise ctypes.WinError(ctypes.get_last_error())
            u32.SetLayeredWindowAttributes(hwnd, 0, 255, 2)  # opaque, but required for click-through
            if not u32.SetWindowDisplayAffinity(hwnd, 0x11):  # WDA_EXCLUDEFROMCAPTURE (Windows 10 2004+)
                raise OSError("Windows refused to exclude the cover from screen capture")
            u32.ShowWindow(hwnd, 4)  # SW_SHOWNOACTIVATE
            hide_cursors()
            self.hwnd, self._ok = hwnd, True
            self._ready.set()
            msg, last = MSG(), 0
            while not self._stop.is_set():
                while u32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                    u32.TranslateMessage(ctypes.byref(msg))
                    u32.DispatchMessageW(ctypes.byref(msg))
                if time.time() - last > 1:  # stay above other topmost windows
                    u32.SetWindowPos(hwnd, VP(-1), 0, 0, 0, 0, 0x13)  # HWND_TOPMOST, NOSIZE|NOMOVE|NOACTIVATE
                    last = time.time()
                time.sleep(0.05)
        except Exception as e:
            self.error = str(e)
            log("privacy cover error:", e)
        finally:
            if hwnd:
                restore_cursors()
                u32.DestroyWindow(hwnd)
            self.hwnd = None
            self._ready.set()


def lock_now():
    try:
        if u32.LockWorkStation():
            return
    except Exception:
        pass
    subprocess.Popen(["rundll32.exe", "user32.dll,LockWorkStation"])


class Desk:
    """Keeps the calling thread attached to whichever desktop currently receives input."""
    def __init__(self):
        self.name, self.h = None, None

    def sync(self) -> bool:
        h = u32.OpenInputDesktop(0, False, 0x10000000)  # GENERIC_ALL; fails briefly during desktop switches
        if not h:
            return False
        buf = ctypes.create_unicode_buffer(256)
        need = wt.DWORD()
        u32.GetUserObjectInformationW(h, 2, buf, 512, ctypes.byref(need))  # UOI_NAME
        if buf.value != self.name and u32.SetThreadDesktop(h):
            old, self.h, self.name = self.h, h, buf.value
            if old:
                u32.CloseDesktop(old)
            log("desktop ->", self.name)
        else:
            u32.CloseDesktop(h)
        return True


def screen_size():
    return u32.GetSystemMetrics(0), u32.GetSystemMetrics(1)


def grab(w, h):
    from PIL import Image
    hdc = u32.GetDC(None)
    if not hdc:
        return None
    mdc = g32.CreateCompatibleDC(hdc)
    bmp = g32.CreateCompatibleBitmap(hdc, w, h)
    old = g32.SelectObject(mdc, bmp)
    try:
        if not g32.BitBlt(mdc, 0, 0, w, h, hdc, 0, 0, 0x00CC0020 | 0x40000000):  # SRCCOPY | CAPTUREBLT
            return None
        bi = BITMAPINFOHEADER(ctypes.sizeof(BITMAPINFOHEADER), w, -h, 1, 32, 0, 0, 0, 0, 0, 0)
        buf = ctypes.create_string_buffer(w * h * 4)
        g32.GetDIBits(mdc, bmp, 0, h, buf, ctypes.byref(bi), 0)
        return Image.frombuffer("RGB", (w, h), buf, "raw", "BGRX", 0, 1)
    finally:
        g32.SelectObject(mdc, old)
        g32.DeleteObject(bmp)
        g32.DeleteDC(mdc)
        u32.ReleaseDC(None, hdc)


VK = {"enter": 0x0D, "esc": 0x1B, "tab": 9, "backspace": 8, "space": 0x20, "up": 0x26, "down": 0x28, "left": 0x25,
      "right": 0x27, "win": 0x5B, "alt": 0x12, "ctrl": 0x11, "shift": 0x10, "delete": 0x2E, "home": 0x24,
      "end": 0x23, "pageup": 0x21, "pagedown": 0x22, **{f"f{i}": 0x6F + i for i in range(1, 13)}}
EXTENDED = {0x26, 0x28, 0x25, 0x27, 0x5B, 0x2E, 0x24, 0x23, 0x21, 0x22}


def _kbd(vk=0, scan=0, flags=0):
    i = INPUT(type=1)
    i.u.ki = KEYBDINPUT(vk, scan, flags, 0, 0)
    u32.SendInput(1, ctypes.byref(i), ctypes.sizeof(INPUT))


def key_event(vk, up=False):
    flags = (2 if up else 0) | (1 if vk in EXTENDED else 0)
    _kbd(vk, u32.MapVirtualKeyW(vk, 0), flags)


def vk_of(name: str):
    n = name.lower()
    if n in VK:
        return VK[n]
    if len(n) == 1:
        r = u32.VkKeyScanW(n)
        if r != -1:
            return r & 0xFF
    raise ValueError(f"unknown key {name}")


def press(keys):
    vks = [vk_of(k) for k in keys]
    for v in vks:
        key_event(v)
    for v in reversed(vks):
        key_event(v, True)


def type_text(text: str):
    for ch in text:
        if ch in "\r\n":
            press(["enter"])
            continue
        r = u32.VkKeyScanW(ch) if ord(ch) < 128 else -1
        if r != -1 and not (r & 0x600):  # plain or shifted key (no ctrl/alt combos)
            if r & 0x100:
                key_event(0x10)
            key_event(r & 0xFF)
            key_event(r & 0xFF, True)
            if r & 0x100:
                key_event(0x10, True)
        else:  # any other character: layout-independent unicode input
            data = ch.encode("utf-16-le")
            for k in range(0, len(data), 2):
                unit = int.from_bytes(data[k:k + 2], "little")
                _kbd(0, unit, 4)  # KEYEVENTF_UNICODE
                _kbd(0, unit, 4 | 2)
        time.sleep(0.004)


def _pos(m, w, h):
    return int(min(max(m["x"], 0), 1) * (w - 1)), int(min(max(m["y"], 0), 1) * (h - 1))


BTN = {"left": (0x2, 0x4), "right": (0x8, 0x10)}


def do_input(m, w, h):
    t = m["type"]
    if t in ("input.click", "input.move", "input.scroll") and "x" in m:
        u32.SetCursorPos(*_pos(m, w, h))
    if t == "input.move":
        return
    if t == "input.click":
        down, up = BTN.get(m.get("button", "left"), BTN["left"])
        for _ in range(2 if m.get("double") else 1):
            u32.mouse_event(down, 0, 0, 0, 0)
            u32.mouse_event(up, 0, 0, 0, 0)
            time.sleep(0.03)
    elif t == "input.drag":
        u32.SetCursorPos(*_pos({"x": m["x1"], "y": m["y1"]}, w, h))
        u32.mouse_event(0x2, 0, 0, 0, 0)
        for i in range(1, 9):
            f = i / 8
            u32.SetCursorPos(*_pos({"x": m["x1"] + (m["x2"] - m["x1"]) * f, "y": m["y1"] + (m["y2"] - m["y1"]) * f}, w, h))
            time.sleep(0.015)
        u32.mouse_event(0x4, 0, 0, 0, 0)
    elif t == "input.scroll":
        u32.mouse_event(0x0800, 0, 0, (int(m["dy"]) * 120) & 0xFFFFFFFF, 0)  # dy in wheel notches, + = up
    elif t == "input.key":
        press(m["keys"])
    elif t == "input.text":
        type_text(m["text"])


class Worker:
    def __init__(self, cfg):
        self.cfg = cfg
        self.allow = {"screen": True, "input": True, **cfg.get("allow", {})}
        self.lock_ok = cfg.get("lock_screen", True)
        self.q = queue.Queue()
        self.stream = None  # dict(fps,width,quality) while streaming
        self.ws = self.loop = self.fut = None
        self.privacy = Privacy()
        self.autolock = int(cfg.get("autolock_seconds", 60))  # lock PC this long after the last phone disconnects
        self.n_clients, self.no_clients_since = 0, None

    # ---- desktop thread: all capture + input happens here so SetThreadDesktop applies to it
    def desk_thread(self):
        _init_winapi()
        desk = Desk()
        last_hash, last_sent, next_frame = None, 0, 0
        while True:
            wait = 0.2
            if self.stream:
                wait = max(0.0, min(0.2, next_frame - time.time()))
            try:
                cmd = self.q.get(timeout=wait)
            except queue.Empty:
                cmd = None
            try:
                ok = desk.sync()
                on_secure = (desk.name or "default").lower() != "default"
                blocked = on_secure and not self.lock_ok
                while cmd is not None:
                    if cmd[0] == "start":
                        self.stream, next_frame, last_hash = cmd[1], 0, None
                    elif cmd[0] == "stop":
                        self.stream = None
                    elif ok and not blocked:
                        w, h = screen_size()
                        do_input(cmd[1], w, h)
                    try:
                        cmd = self.q.get_nowait()
                    except queue.Empty:
                        cmd = None
                if self.stream and ok and not blocked and time.time() >= next_frame:
                    s = self.stream
                    t0 = time.time()
                    w, h = screen_size()
                    img = grab(w, h)
                    if img is not None:
                        if s["width"] and img.width > s["width"]:
                            img = img.resize((s["width"], int(img.height * s["width"] / img.width)))
                        buf = io.BytesIO()
                        img.save(buf, "JPEG", quality=s["quality"])
                        data = buf.getvalue()
                        hh = hashlib.md5(data).digest()
                        idle = self.fut is None or self.fut.done()
                        if idle and (hh != last_hash or t0 - last_sent > 1.0):
                            self.fut = asyncio.run_coroutine_threadsafe(self.ws.send(data), self.loop)
                            last_hash, last_sent = hh, t0
                    next_frame = t0 + 1.0 / s["fps"]
            except Exception as e:
                log("desk_thread error:", repr(e))
                time.sleep(0.5)

    async def reply(self, m, **kw):
        await self.ws.send(json.dumps({"id": m.get("id"), "cid": m.get("cid"), **kw}))

    async def handle(self, m):
        t = m.get("type", "")
        try:
            if t == "_clients":
                self.n_clients = m.get("n", 0)
                self.no_clients_since = time.time() if self.n_clients == 0 else None
                if self.n_clients == 0:
                    self.q.put(("stop",))
                return
            gate = "screen" if t.startswith(("screen.", "privacy.")) else "input"
            if not self.allow.get(gate):
                raise PermissionError(f"'{gate}' is disabled in the helper config")
            if t == "privacy.get":
                return await self.reply(m, ok=True, data={"on": self.privacy.on, "autolock": self.autolock})
            if t == "privacy.set":
                await asyncio.to_thread(self.privacy.set, bool(m.get("on")))
                log("privacy mode", "ON" if self.privacy.on else "OFF")
                return await self.reply(m, ok=True, data={"on": self.privacy.on, "autolock": self.autolock})
            if t == "screen.start":
                w, h = screen_size()
                self.q.put(("start", {"fps": min(max(int(m.get("fps", 8)), 1), 20),
                                      "width": int(m.get("width", 1000)),
                                      "quality": min(max(int(m.get("quality", 55)), 20), 90)}))
                return await self.reply(m, ok=True, data={"width": w, "height": h})
            if t == "screen.stop":
                self.q.put(("stop",))
            elif t in ("input.click", "input.move", "input.drag", "input.scroll", "input.key", "input.text"):
                self.q.put(("input", m))
            else:
                raise ValueError(f"unknown command {t}")
            await self.reply(m, ok=True, data={})
        except Exception as e:
            await self.reply(m, ok=False, error=f"{type(e).__name__}: {e}")

    async def watchdog(self):
        """Privacy mode must never outlive the phone: when nobody is connected for `autolock` seconds
        (phone closed, lost signal, internet down) remove the cover and lock the PC."""
        while True:
            await asyncio.sleep(5)
            try:
                if self.privacy.on and self.autolock and self.no_clients_since is not None \
                        and time.time() - self.no_clients_since >= self.autolock:
                    log(f"no phone connected for {self.autolock}s -> removing privacy cover and locking the PC")
                    await asyncio.to_thread(self.privacy.set, False)
                    lock_now()
            except Exception as e:
                log("watchdog error:", repr(e))

    async def run(self):
        import websockets
        self.loop = asyncio.get_running_loop()
        asyncio.create_task(self.watchdog())
        threading.Thread(target=self.desk_thread, daemon=True).start()
        url = self.cfg["server"].replace("http", "ws", 1) + "/ws/agent"
        delay = 1
        while True:
            try:
                async with websockets.connect(url, max_size=8 * 2**20, ping_interval=20, ping_timeout=30) as ws:
                    self.ws = ws
                    await ws.send(json.dumps({"device_id": self.cfg["device_id"], "token": self.cfg["device_token"],
                                              "role": "helper"}))
                    log("connected to", url)
                    delay = 1
                    async for raw in ws:
                        if isinstance(raw, str):
                            asyncio.create_task(self.handle(json.loads(raw)))
            except Exception as e:
                log(f"disconnected ({str(e)[:80]}); retry in {delay}s")
            self.n_clients, self.no_clients_since = 0, time.time()  # cloud link lost = no phone
            self.q.put(("stop",))
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)


def worker():
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # real pixel coordinates
    except Exception:
        pass
    cfg = json.loads(CFG.read_text(encoding="utf-8-sig"))  # PowerShell writes a BOM
    _init_winapi()
    if CURSOR_MARK.exists():  # previous worker died while pointers were hidden: put them back
        u32.SystemParametersInfoW(0x57, 0, None, 0)
        CURSOR_MARK.unlink()
        log("restored mouse pointers after an unclean exit")
    log("worker started, pid", os.getpid())
    asyncio.run(Worker(cfg).run())


def selftest(out):
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
    _init_winapi()
    print("sizeof(INPUT) =", ctypes.sizeof(INPUT), "(expect 40 on 64-bit)")
    d = Desk()
    print("input desktop sync:", d.sync(), "name:", d.name)
    w, h = screen_size()
    img = grab(w, h)
    print("screen:", w, h, "frame:", None if img is None else img.size)
    if img is not None:
        img.save(out, "JPEG", quality=60)
        print("frame saved to", out, os.path.getsize(out), "bytes")
    print("vk('c') =", hex(vk_of("c")), "vk('enter') =", hex(vk_of("enter")))


def selftest_privacy():
    """Shows the black cover for ~3 s and checks that capture still sees the real desktop."""
    from PIL import ImageStat
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
    _init_winapi()
    w, h = screen_size()
    lum = lambda im: round(ImageStat.Stat(im.convert("L")).mean[0], 1)
    before = lum(grab(w, h))
    pv = Privacy()
    arrow0 = u32.LoadCursorW(None, VP(32512))
    pv.set(True)
    time.sleep(1.5)
    arrow1 = u32.LoadCursorW(None, VP(32512))
    after = lum(grab(w, h))
    top = u32.WindowFromPoint(w // 2, h // 2)
    time.sleep(1.5)
    pv.set(False)
    arrow2 = u32.LoadCursorW(None, VP(32512))
    print("arrow pointer swapped while on:", arrow1 != arrow0, "| restored after:", arrow2 != arrow1)
    print(f"mean brightness before={before} with-cover={after}  (equal => cover is hidden from capture)")
    print("click-through:", top != pv.hwnd and top is not None, "| window under centre point:", top)


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "worker"
    if mode == "supervisor":
        supervisor()
    elif mode == "selftest-privacy":
        selftest_privacy()
    elif mode == "selftest":
        selftest(sys.argv[2] if len(sys.argv) > 2 else "frame.jpg")
    else:
        try:
            worker()
        except BaseException:
            import traceback
            log("WORKER CRASHED: " + traceback.format_exc())
            raise
