# Remote Access – control your Windows laptop from your phone

```
Phone browser (PWA) ──WSS──▶ Cloud server (FastAPI relay) ◀──WSS── Laptop agent (Python)
```
Both phone and laptop connect **outbound** to the server, so it works across any network with no port-forwarding.

## 1. Deploy the server (needs HTTPS + WebSocket support)
Any host that runs a container works (Fly.io, Railway, Render, a VPS behind Caddy/nginx).
```
cd server
docker build -t remote-access .
docker run -p 8000:8000 -v ra-data:/data -e SECRET_KEY=$(openssl rand -hex 32) remote-access
```
Put it behind HTTPS (the platform usually does this). **After creating your account, redeploy with
`ALLOW_REGISTRATION=false`** so nobody else can sign up.

Local test: `cd server && pip install -r requirements.txt && uvicorn main:app --port 8000`

## 2. Pair the laptop
Open the site on your phone → create account → "Generate pairing code", then on the laptop:
```
cd agent
pip install -r requirements.txt
python agent.py pair --server https://YOUR-SERVER --code 12345678 --name "My Laptop"
python agent.py run
python agent.py install-startup     # optional: auto-start at login
```

## 3. Use it
Open the site on your phone, tap the laptop, and use the tabs. "Add to Home Screen" installs it as an app.

| Tab | What it does |
|---|---|
| Home | CPU/RAM/disk/battery, media + volume keys, lock/sleep/restart/shutdown, open URL, clipboard sync |
| Apps | Open windows (view / close), searchable launcher for every installed app |
| Files | Browse all drives, upload, download, edit text, rename, delete (to Recycle Bin), new folder |
| Terminal | cmd / PowerShell with live output, stop button |
| Screen | Live screen with touch control (tap, double-tap, long-press = right click, swipe = scroll), keyboard + shortcut keys |

## Security – read this
This gives full control of your laptop to whoever holds your login. Use a long unique password, keep
registration disabled, always use HTTPS. Each feature can be disabled on the laptop itself by editing
`~/.remote_agent.json` (`"allow"`: terminal, files, screen, input, power, apps, clipboard). Revoke a laptop
with "Remove" in the app. Login/pairing are rate limited; passwords use scrypt; device tokens are stored hashed.

## Known limits / next steps
- Screen is streamed as JPEG over WebSocket (simple, works everywhere). WebRTC would lower latency.
- Apps without a dedicated mobile page are used through the Screen tab (they still look like desktop apps);
  native mobile pages exist for files, terminal, system, launcher. More adapters (browser, media player…) can be added as new tabs.
- Not yet built: laptop-notification forwarding, multi-user/Postgres (SQLite is used), 2FA, interactive terminal input (stdin/PTY).
- Windows only for now. Windows can't show the screen of a locked session/UAC prompts to a non-elevated agent.
