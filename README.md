# Remote Access – control your Windows laptop from your phone

```
Phone browser (PWA) ──WSS──▶ Relay server (FastAPI) ◀──WSS── Agent  (user session: files, terminal, apps…)
                                                     ◀──WSS── Helper (SYSTEM: screen + input, works on the lock screen)
```
Everything connects **outbound** to the relay, so no port-forwarding is needed.

## Hosting the relay
**A. Self-host on the laptop with a Cloudflare Tunnel (free, what this repo's installer does)**
1. Install `cloudflared`, then `cloudflared tunnel login`, `tunnel create remotepc`, `tunnel route dns remotepc remotepc.example.com`
   (see `deploy/cloudflared-config.example.yml`). The domain's DNS must be on Cloudflare.
2. Run `install-system.ps1` (approve the UAC prompt). It installs everything under
   `C:\ProgramData\RemoteAccess` (admin-only), using a private copy of Python, and registers three boot-time
   SYSTEM tasks: `RemoteAccess-server`, `RemoteAccess-tunnel`, `RemoteAccess-helper`. It also disables
   sleep on AC power. **Re-run it after changing anything in `server/` or `helper/`.**

**B. Any container host** (needs HTTPS + WebSockets): `cd server && docker build -t remote-access .`
(set `SECRET_KEY`, mount `/data`). Without the installer you won't have the lock-screen helper.

After creating your account set `ALLOW_REGISTRATION=false` so nobody else can sign up.

## Pair the laptop
Phone → create account → "Generate pairing code", then on the laptop:
```
cd agent
pip install -r requirements.txt
python agent.py pair --server https://YOUR-SERVER --code 12345678 --name "My Laptop"
python agent.py install-startup      # start agent at login
python agent.py run
```
Run `install-system.ps1` **after** pairing: it copies the device token into the helper's admin-only config.

## Using it
| Tab | What it does |
|---|---|
| Home | CPU/RAM/disk/battery, media + volume, lock/sleep/restart/shutdown, open URL, clipboard sync |
| Apps | Open windows (view/close), searchable launcher for installed apps |
| Files | Browse drives, upload, download, edit text, rename, delete (Recycle Bin), new folder |
| Terminal | cmd / PowerShell with live output and a stop button |
| Screen | Live screen with touch control, keyboard text + shortcut keys, **works on the lock screen** |

Screen gestures: tap = click · double-tap = double-click · long-press = right-click · swipe = scroll.
Locked PC: tap the screen or Space to wake it, type your PIN/password and tap **Send ↵**.

## Lock-screen helper
Ordinary programs cannot see or type into the Windows lock screen. `helper/helper.py` runs as SYSTEM: a
supervisor (session 0) keeps a worker alive in the active console session; the worker follows the *input
desktop* (Default ↔ Winlogon), captures it and injects input, and connects to the relay as role `helper`.
It also works at the login screen after a reboot, before the agent has started.
Limits: Windows Hello (fingerprint/face) and Ctrl+Alt+Del can't be sent; a sleeping PC is unreachable.
Disable with `"lock_screen": false` in `C:\ProgramData\RemoteAccess\helper.json`.

### Privacy mode (limits)
Covers the laptop's own screen with a black, click-through window that is excluded from capture, hides the
mouse pointer, and locks the PC ~60 s after the last phone disconnects (`autolock_seconds`).
**Windows shell popups (right-click menus, Start, taskbar flyouts such as the keyboard-layout picker) live in a
higher system layer than any normal window and can still appear above the cover.** Hiding them would need a
display-level blackout (gamma ramp, requires the registry value `GdiICMGammaRange=256`), which is not enabled.
Tried and rejected: Magnification-API black effect (it also blanks screen capture) and display gamma without the
registry value (Windows rejects it). Not tried: turning the monitor off (injected input is expected to wake it).

## Security – read this
This gives full control of your laptop (including unlocking it) to whoever holds your login. Use a long unique
password, disable registration, use HTTPS only, and consider putting **Cloudflare Access** (free) in front of the site.
- Features can be disabled on the laptop in `~/.remote_agent.json` (`allow`: terminal, files, screen, input, power, apps, clipboard).
- Passwords use scrypt; device tokens are stored hashed; login/pairing are rate-limited.
- SYSTEM code lives only in an admin-only folder with its own Python copy (the shared Python folder is user-writable).
- Never commit `server/data/` (secret key + database), tunnel credentials or `helper.json` — `.gitignore` covers them.

## Known limits / ideas
Screen is JPEG over WebSocket (WebRTC would cut latency); not built: laptop notification forwarding, interactive
terminal input (PTY), 2FA, Postgres/multi-user scale; Windows only.
