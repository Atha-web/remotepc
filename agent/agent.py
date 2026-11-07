#!/usr/bin/env python3
"""Laptop agent (Windows 10/11). Connects OUTBOUND to the cloud server, so no
port-forwarding or firewall changes are needed.

  python agent.py pair --server https://your-server --code 12345678 --name "My Laptop"
  python agent.py run
  python agent.py install-startup      # start automatically at login
"""
import argparse, asyncio, base64, ctypes, io, json, os, platform, shutil, subprocess, sys, threading, time
import urllib.request
from pathlib import Path

CONFIG = Path.home() / ".remote_agent.json"
DEFAULT_ALLOW = dict(terminal=True, files=True, screen=True, input=True, power=True, apps=True, clipboard=True)
GATE = dict(term="terminal", fs="files", screen="screen", input="input", media="input", power="power",
            apps="apps", clip="clipboard")
MEDIA_KEYS = {"volumeup", "volumedown", "volumemute", "playpause", "nexttrack", "prevtrack"}


def load_cfg():
    if not CONFIG.exists():
        sys.exit("Not paired yet. Run: python agent.py pair --server URL --code CODE")
    return json.loads(CONFIG.read_text())


# ------------------------------------------------------------------ pairing / startup
def pair(server, code, name):
    server = server.rstrip("/")
    req = urllib.request.Request(server + "/api/agent/register",
                                 data=json.dumps({"code": code, "name": name}).encode(),
                                 headers={"Content-Type": "application/json", "User-Agent": "RemoteAccessAgent/1.0"})
    try:
        r = json.load(urllib.request.urlopen(req))
    except Exception as e:
        sys.exit(f"Pairing failed: {getattr(e, 'read', lambda: e)()}")
    CONFIG.write_text(json.dumps({"server": server, "device_id": r["device_id"],
                                  "device_token": r["device_token"], "allow": DEFAULT_ALLOW}, indent=2))
    print(f"Paired. Config saved to {CONFIG}\nEdit the 'allow' section there to disable features.")


def install_startup():
    import winreg
    key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run", 0, winreg.KEY_SET_VALUE)
    exe = sys.executable.replace("python.exe", "pythonw.exe")
    winreg.SetValueEx(key, "RemoteAccessAgent", 0, winreg.REG_SZ, f'"{exe}" "{Path(__file__).resolve()}" run')
    print("Agent will start at login.")


# ------------------------------------------------------------------ windows helpers
def _user32():
    from ctypes import wintypes
    u = ctypes.windll.user32
    u.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    u.SetForegroundWindow.argtypes = [wintypes.HWND]
    u.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    u.IsIconic.argtypes = [wintypes.HWND]
    return u


def list_windows():
    import psutil
    u = _user32()
    out = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def cb(hwnd, _):
        if u.IsWindowVisible(hwnd):
            n = u.GetWindowTextLengthW(hwnd)
            if n:
                buf = ctypes.create_unicode_buffer(n + 1)
                u.GetWindowTextW(hwnd, buf, n + 1)
                pid = ctypes.c_ulong()
                u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                try:
                    proc = psutil.Process(pid.value).name()
                except Exception:
                    proc = "?"
                if buf.value not in ("Program Manager", "Windows Input Experience"):
                    out.append({"hwnd": hwnd, "title": buf.value, "proc": proc, "pid": pid.value})
        return True

    u.EnumWindows(cb, 0)
    return out


def scan_apps():
    roots = [Path(os.environ.get("ProgramData", "")) / "Microsoft/Windows/Start Menu/Programs",
             Path(os.environ.get("APPDATA", "")) / "Microsoft/Windows/Start Menu/Programs"]
    apps = {}
    for r in roots:
        for p in r.rglob("*.lnk"):
            if "uninstall" not in p.stem.lower():
                apps[p.stem] = str(p)
    return [{"name": k, "path": apps[k]} for k in sorted(apps, key=str.lower)]


# ------------------------------------------------------------------ sync handlers (run in threads)
def sys_info(m):
    import psutil
    b = psutil.sensors_battery()
    return dict(host=platform.node(), os=platform.platform(), cpu=psutil.cpu_percent(interval=0.3),
                ram=psutil.virtual_memory().percent, disk=psutil.disk_usage(os.path.abspath(os.sep)).percent,
                battery=b.percent if b else None, plugged=b.power_plugged if b else None,
                uptime=int(time.time() - psutil.boot_time()))


POWER = {"lock": ["rundll32.exe", "user32.dll,LockWorkStation"],
         "sleep": ["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"],
         "restart": ["shutdown", "/r", "/t", "10"], "shutdown": ["shutdown", "/s", "/t", "10"],
         "cancel": ["shutdown", "/a"]}


def power(m):
    subprocess.Popen(POWER[m["action"]])
    return {}


def apps_windows(m):
    return {"windows": list_windows()}


def apps_list(m):
    return {"apps": scan_apps()}


def apps_launch(m):
    os.startfile(m["path"])
    return {}


def apps_focus(m):
    u = _user32()
    h = m["hwnd"]
    if u.IsIconic(h):
        u.ShowWindow(h, 9)
    u.keybd_event(0x12, 0, 0, 0)  # tap ALT so Windows allows foreground change
    u.SetForegroundWindow(h)
    u.keybd_event(0x12, 0, 2, 0)
    return {}


def apps_close(m):
    _user32().PostMessageW(m["hwnd"], 0x0010, 0, 0)  # WM_CLOSE (graceful)
    return {}


def apps_kill(m):
    import psutil
    psutil.Process(m["pid"]).kill()
    return {}


def apps_open_url(m):
    url = m["url"]
    if not url.startswith(("http://", "https://")):
        raise ValueError("Only http(s) URLs")
    os.startfile(url)
    return {}


def clip_get(m):
    import pyperclip
    return {"text": pyperclip.paste()}


def clip_set(m):
    import pyperclip
    pyperclip.copy(m["text"])
    return {}


# ---- files
def _entry(p: Path, st=None):
    try:
        st = st or p.stat()
        return {"name": p.name or str(p), "path": str(p), "dir": p.is_dir(), "size": st.st_size, "mtime": st.st_mtime}
    except OSError:
        return None


def fs_list(m):
    path = m.get("path", "")
    if not path:
        home = Path.home()
        items = [{"name": n, "path": str(home / n) if n != "Home" else str(home), "dir": True, "size": 0, "mtime": 0}
                 for n in ("Home", "Desktop", "Documents", "Downloads", "Pictures", "Videos", "Music")
                 if n == "Home" or (home / n).exists()]
        for d in "CDEFGHIJKLMNOPQRSTUVWXYZ":
            if os.path.exists(f"{d}:\\"):
                items.append({"name": f"{d}:\\", "path": f"{d}:\\", "dir": True, "size": 0, "mtime": 0})
        return {"path": "", "parent": None, "items": items}
    p = Path(path)
    items = []
    with os.scandir(p) as it:
        for e in it:
            try:
                items.append({"name": e.name, "path": e.path, "dir": e.is_dir(), "size": e.stat().st_size,
                              "mtime": e.stat().st_mtime})
            except OSError:
                pass
    items.sort(key=lambda x: (not x["dir"], x["name"].lower()))
    parent = str(p.parent) if p.parent != p else ""
    return {"path": str(p), "parent": parent, "items": items}


def fs_read(m):
    length = min(int(m.get("length", 1 << 20)), 2 << 20)
    with open(m["path"], "rb") as f:
        size = os.fstat(f.fileno()).st_size
        f.seek(int(m.get("offset", 0)))
        data = f.read(length)
        return {"b64": base64.b64encode(data).decode(), "size": size, "eof": f.tell() >= size}


def fs_write(m):
    p = Path(m["path"])
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "ab" if m.get("append") else "wb") as f:
        f.write(base64.b64decode(m["b64"]))
    return {}


def fs_delete(m):
    try:
        from send2trash import send2trash
        send2trash(m["path"])
    except ImportError:
        p = Path(m["path"])
        shutil.rmtree(p) if p.is_dir() else p.unlink()
    return {}


def fs_rename(m):
    p = Path(m["path"])
    p.rename(p.with_name(m["new_name"]))
    return {}


def fs_mkdir(m):
    (Path(m["path"]) / m["name"]).mkdir(parents=True, exist_ok=True)
    return {}


# ---- input
class Screen:
    rect = None  # (left, top, width, height) of the monitor being streamed


def _pg():
    import pyautogui
    pyautogui.FAILSAFE = False
    pyautogui.PAUSE = 0
    return pyautogui


def _abs(m):
    l, t, w, h = Screen.rect or _primary_rect()
    return int(l + m["x"] * w), int(t + m["y"] * h)


def _primary_rect():
    import mss
    with mss.mss() as s:
        mon = s.monitors[1]
        return mon["left"], mon["top"], mon["width"], mon["height"]


def input_click(m):
    pg = _pg()
    x, y = _abs(m)
    pg.click(x, y, button=m.get("button", "left"), clicks=2 if m.get("double") else 1)
    return {}


def input_move(m):
    _pg().moveTo(*_abs(m))
    return {}


def input_drag(m):
    pg = _pg()
    pg.moveTo(*_abs({"x": m["x1"], "y": m["y1"]}))
    pg.dragTo(*_abs({"x": m["x2"], "y": m["y2"]}), duration=0.15, button="left")
    return {}


def input_scroll(m):
    _pg().scroll(int(m["dy"]) * 120)  # dy is in wheel notches; Windows wheel unit = 120
    return {}


def input_key(m):
    pg = _pg()
    keys = m["keys"]
    pg.hotkey(*keys) if len(keys) > 1 else pg.press(keys[0])
    return {}


def input_text(m):
    pg = _pg()
    t = m["text"]
    if t.isascii():
        pg.write(t, interval=0)
    else:
        import pyperclip
        old = pyperclip.paste()
        pyperclip.copy(t)
        pg.hotkey("ctrl", "v")
        time.sleep(0.2)
        pyperclip.copy(old)
    return {}


def media_key(m):
    if m["key"] not in MEDIA_KEYS:
        raise ValueError("bad key")
    _pg().press(m["key"])
    return {}


HANDLERS = {
    "sys.info": sys_info, "power.do": power, "apps.windows": apps_windows, "apps.list": apps_list,
    "apps.launch": apps_launch, "apps.focus": apps_focus, "apps.close": apps_close, "apps.kill": apps_kill,
    "apps.open_url": apps_open_url, "clip.get": clip_get, "clip.set": clip_set,
    "fs.list": fs_list, "fs.read": fs_read, "fs.write": fs_write, "fs.delete": fs_delete,
    "fs.rename": fs_rename, "fs.mkdir": fs_mkdir,
    "input.click": input_click, "input.move": input_move, "input.drag": input_drag, "input.scroll": input_scroll,
    "input.key": input_key, "input.text": input_text, "media.key": media_key,
}


# ------------------------------------------------------------------ agent core
class Agent:
    def __init__(self, cfg):
        self.cfg = cfg
        self.allow = {**DEFAULT_ALLOW, **cfg.get("allow", {})}
        self.ws = None
        self.loop = None
        self.procs = {}
        self.stop_screen = threading.Event()
        self.screen_thread = None
        self.send_fut = None

    async def reply(self, m, **kw):
        await self.ws.send(json.dumps({"id": m.get("id"), "cid": m.get("cid"), **kw}))

    async def dispatch(self, m):
        t = m.get("type", "")
        try:
            if t == "_clients":
                if m["n"] == 0:
                    self.stop_screen.set()
                return
            gate = GATE.get(t.split(".")[0])
            if gate and not self.allow.get(gate):
                raise PermissionError(f"'{gate}' is disabled in the agent config on the laptop")
            if t == "term.run":
                return await self.term_run(m)
            if t == "term.kill":
                p = self.procs.get((m.get("cid"), m["target"]))
                if p:
                    subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)
                return await self.reply(m, ok=True, data={})
            if t == "screen.start":
                return await self.reply(m, ok=True, data=await asyncio.to_thread(self.screen_start, m))
            if t == "screen.stop":
                self.stop_screen.set()
                return await self.reply(m, ok=True, data={})
            fn = HANDLERS.get(t)
            if not fn:
                raise ValueError(f"unknown command {t}")
            data = await asyncio.to_thread(fn, m)
            await self.reply(m, ok=True, data=data)
        except Exception as e:
            await self.reply(m, ok=False, error=f"{type(e).__name__}: {e}")

    # terminal (streamed)
    async def term_run(self, m):
        enc = f"cp{ctypes.windll.kernel32.GetOEMCP()}"
        cwd = m.get("cwd") or None
        if m.get("shell") == "powershell":
            proc = await asyncio.create_subprocess_exec("powershell", "-NoProfile", "-Command", m["cmd"], cwd=cwd,
                                                        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                                                        stdin=asyncio.subprocess.DEVNULL)
        else:
            proc = await asyncio.create_subprocess_shell(m["cmd"], cwd=cwd, stdout=asyncio.subprocess.PIPE,
                                                         stderr=asyncio.subprocess.STDOUT,
                                                         stdin=asyncio.subprocess.DEVNULL)
        key = (m.get("cid"), m["id"])
        self.procs[key] = proc
        try:
            while chunk := await proc.stdout.read(4096):
                await self.reply(m, stream=True, data=chunk.decode(enc, "replace"))
            code = await proc.wait()
        finally:
            self.procs.pop(key, None)
        await self.reply(m, ok=True, data={"code": code})

    # screen streaming
    def screen_start(self, m):
        import mss
        self.stop_screen.set()
        if self.screen_thread:
            self.screen_thread.join(2)
        with mss.mss() as s:
            mon = s.monitors[min(int(m.get("monitor", 1)), len(s.monitors) - 1)]
            Screen.rect = (mon["left"], mon["top"], mon["width"], mon["height"])
        self.stop_screen = threading.Event()
        self.screen_thread = threading.Thread(target=self.screen_loop, daemon=True,
                                              args=(min(int(m.get("fps", 8)), 20), int(m.get("width", 1000)),
                                                    int(m.get("quality", 55)), Screen.rect, self.stop_screen))
        self.screen_thread.start()
        return {"width": Screen.rect[2], "height": Screen.rect[3]}

    def screen_loop(self, fps, width, quality, rect, stop):
        import mss
        from PIL import Image
        last, last_t = None, 0
        with mss.mss() as sct:
            region = {"left": rect[0], "top": rect[1], "width": rect[2], "height": rect[3]}
            while not stop.is_set():
                t0 = time.time()
                shot = sct.grab(region)
                img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
                if width and img.width > width:
                    img = img.resize((width, int(img.height * width / img.width)), Image.BILINEAR)
                buf = io.BytesIO()
                img.save(buf, "JPEG", quality=quality)
                data = buf.getvalue()
                h = hash(data)
                idle = self.send_fut is None or self.send_fut.done()
                if idle and (h != last or t0 - last_t > 1.0):  # skip unchanged frames / slow links
                    self.send_fut = asyncio.run_coroutine_threadsafe(self.ws.send(data), self.loop)
                    last, last_t = h, t0
                time.sleep(max(0, 1 / fps - (time.time() - t0)))

    async def run(self):
        import websockets
        self.loop = asyncio.get_running_loop()
        url = self.cfg["server"].replace("http", "ws", 1) + "/ws/agent"
        delay = 1
        while True:
            try:
                async with websockets.connect(url, max_size=32 * 2**20, ping_interval=20, ping_timeout=30) as ws:
                    self.ws = ws
                    await ws.send(json.dumps({"device_id": self.cfg["device_id"], "token": self.cfg["device_token"]}))
                    print("Connected to", url)
                    delay = 1
                    async for raw in ws:
                        if isinstance(raw, str):
                            asyncio.create_task(self.dispatch(json.loads(raw)))
            except Exception as e:
                print(f"Disconnected ({e}); retrying in {delay}s")
            self.stop_screen.set()
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("pair")
    p.add_argument("--server", required=True)
    p.add_argument("--code", required=True)
    p.add_argument("--name", default=platform.node())
    sub.add_parser("run")
    sub.add_parser("install-startup")
    a = ap.parse_args()
    if platform.system() == "Windows":
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)  # pixel-accurate screen/mouse coordinates
        except Exception:
            pass
    if a.cmd == "pair":
        pair(a.server, a.code, a.name)
    elif a.cmd == "install-startup":
        install_startup()
    else:
        asyncio.run(Agent(load_cfg()).run())


if __name__ == "__main__":
    main()
