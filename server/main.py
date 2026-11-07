"""Cloud relay + API for the Remote Access system.

Phone (browser)  <--WSS-->  this server  <--WSS-->  laptop agent
The server never executes anything; it authenticates and relays messages.
"""
import asyncio, base64, hashlib, hmac, json, os, secrets, sqlite3, time
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

DATA_DIR = Path(os.environ.get("DATA_DIR", Path(__file__).parent / "data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "app.db"
ALLOW_REGISTRATION = os.environ.get("ALLOW_REGISTRATION", "true").lower() == "true"
USER_TOKEN_TTL = 60 * 60 * 24 * 14  # 14 days
STATIC = Path(__file__).parent / "static"


def _secret() -> bytes:
    env = os.environ.get("SECRET_KEY")
    if env:
        return env.encode()
    f = DATA_DIR / "secret.key"
    if not f.exists():
        f.write_text(secrets.token_hex(32))
    return f.read_text().encode()


SECRET = _secret()


# ---------------------------------------------------------------- database
def db() -> sqlite3.Connection:
    c = sqlite3.connect(DB_PATH)
    c.row_factory = sqlite3.Row
    return c


def init_db():
    with db() as c:
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS users(
              id INTEGER PRIMARY KEY, email TEXT UNIQUE NOT NULL, salt TEXT NOT NULL, pw TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS devices(
              id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, name TEXT NOT NULL,
              token_hash TEXT NOT NULL, created REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS pair_codes(
              code TEXT PRIMARY KEY, user_id INTEGER NOT NULL, expires REAL NOT NULL);
            """
        )


init_db()


# ---------------------------------------------------------------- crypto helpers
def hash_pw(pw: str, salt: bytes) -> str:
    return hashlib.scrypt(pw.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32).hex()


def sign(payload: dict) -> str:
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    sig = hmac.new(SECRET, body.encode(), hashlib.sha256).hexdigest()
    return f"{body}.{sig}"


def verify(token: str) -> dict | None:
    try:
        body, sig = token.split(".")
        good = hmac.new(SECRET, body.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, good):
            return None
        data = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        if data.get("exp", 0) < time.time():
            return None
        return data
    except Exception:
        return None


def sha(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


_attempts: dict[str, list[float]] = {}


def throttle(key: str, limit=8, window=300):
    now = time.time()
    hits = [t for t in _attempts.get(key, []) if now - t < window]
    if len(hits) >= limit:
        raise HTTPException(429, "Too many attempts, try again later")
    hits.append(now)
    _attempts[key] = hits


def current_user(authorization: str | None) -> int:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "Not authenticated")
    data = verify(authorization[7:])
    if not data or data.get("kind") != "user":
        raise HTTPException(401, "Invalid or expired token")
    return data["sub"]


# ---------------------------------------------------------------- REST API
app = FastAPI(title="Remote Access")


class Creds(BaseModel):
    email: str
    password: str


@app.post("/api/register")
def register(c: Creds, request: Request):
    if not ALLOW_REGISTRATION:
        raise HTTPException(403, "Registration is disabled")
    throttle("reg:" + request.client.host)
    if len(c.password) < 10:
        raise HTTPException(400, "Password must be at least 10 characters")
    salt = secrets.token_bytes(16)
    try:
        with db() as conn:
            cur = conn.execute(
                "INSERT INTO users(email,salt,pw) VALUES(?,?,?)",
                (c.email.lower().strip(), salt.hex(), hash_pw(c.password, salt)),
            )
    except sqlite3.IntegrityError:
        raise HTTPException(409, "Email already registered")
    return {"token": sign({"kind": "user", "sub": cur.lastrowid, "exp": time.time() + USER_TOKEN_TTL})}


@app.post("/api/login")
def login(c: Creds, request: Request):
    throttle("login:" + request.client.host)
    with db() as conn:
        row = conn.execute("SELECT * FROM users WHERE email=?", (c.email.lower().strip(),)).fetchone()
    if not row or not hmac.compare_digest(row["pw"], hash_pw(c.password, bytes.fromhex(row["salt"]))):
        raise HTTPException(401, "Wrong email or password")
    return {"token": sign({"kind": "user", "sub": row["id"], "exp": time.time() + USER_TOKEN_TTL})}


@app.post("/api/pair-code")
def pair_code(authorization: str | None = Header(None)):
    uid = current_user(authorization)
    code = f"{secrets.randbelow(10**8):08d}"
    with db() as conn:
        conn.execute("DELETE FROM pair_codes WHERE expires < ?", (time.time(),))
        conn.execute("INSERT INTO pair_codes VALUES(?,?,?)", (code, uid, time.time() + 600))
    return {"code": code, "expires_in": 600}


class AgentReg(BaseModel):
    code: str
    name: str


@app.post("/api/agent/register")
def agent_register(r: AgentReg, request: Request):
    throttle("pair:" + request.client.host, limit=10)
    with db() as conn:
        row = conn.execute("SELECT * FROM pair_codes WHERE code=? AND expires>?", (r.code, time.time())).fetchone()
        if not row:
            raise HTTPException(400, "Invalid or expired pairing code")
        conn.execute("DELETE FROM pair_codes WHERE code=?", (r.code,))
        dev_id = secrets.token_hex(8)
        token = secrets.token_urlsafe(32)
        conn.execute(
            "INSERT INTO devices VALUES(?,?,?,?,?)", (dev_id, row["user_id"], r.name[:60], sha(token), time.time())
        )
    return {"device_id": dev_id, "device_token": token}


@app.get("/api/devices")
def devices(authorization: str | None = Header(None)):
    uid = current_user(authorization)
    with db() as conn:
        rows = conn.execute("SELECT id,name,created FROM devices WHERE user_id=?", (uid,)).fetchall()
    return [{**dict(r), "online": r["id"] in hub and hub[r["id"]].online} for r in rows]


@app.delete("/api/devices/{dev_id}")
async def delete_device(dev_id: str, authorization: str | None = Header(None)):
    uid = current_user(authorization)
    with db() as conn:
        conn.execute("DELETE FROM devices WHERE id=? AND user_id=?", (dev_id, uid))
    room = hub.get(dev_id)
    for p in (room.peers() if room else []):
        await p.close()
    return {"ok": True}


# ---------------------------------------------------------------- WebSocket relay
class Room:
    """One laptop. `agent` = user-session agent (files, terminal, apps...).
    `helper` = optional SYSTEM-level helper (screen + input, works on the lock screen)."""

    def __init__(self):
        self.agent: WebSocket | None = None
        self.helper: WebSocket | None = None
        self.clients: dict[str, WebSocket] = {}

    @property
    def online(self) -> bool:
        return self.agent is not None or self.helper is not None

    def status(self) -> dict:
        return {"type": "_status", "online": self.online, "agent": self.agent is not None,
                "helper": self.helper is not None}

    def peers(self):
        return [p for p in (self.agent, self.helper) if p]


hub: dict[str, Room] = {}
DESKTOP_PREFIXES = ("screen.", "input.")  # served by the helper when it is connected


async def safe_send(ws: WebSocket, data):
    try:
        if isinstance(data, bytes):
            await ws.send_bytes(data)
        else:
            await ws.send_text(data if isinstance(data, str) else json.dumps(data))
    except Exception:
        pass


async def notify_peers(room: Room):
    for p in room.peers():
        await safe_send(p, {"type": "_clients", "n": len(room.clients)})


async def broadcast_status(room: Room):
    await asyncio.gather(*(safe_send(c, room.status()) for c in list(room.clients.values())))


async def first_message(ws: WebSocket) -> dict:
    """Credentials are sent as the first message so they never appear in URLs/logs."""
    await ws.accept()
    try:
        return json.loads(await asyncio.wait_for(ws.receive_text(), 10))
    except Exception:
        await ws.close(4001)
        raise WebSocketDisconnect()


@app.websocket("/ws/agent")
async def ws_agent(ws: WebSocket):
    try:
        hello = await first_message(ws)
    except WebSocketDisconnect:
        return
    dev_id, token = hello.get("device_id", ""), hello.get("token", "")
    with db() as conn:
        row = conn.execute("SELECT * FROM devices WHERE id=?", (dev_id,)).fetchone()
    if not row or not hmac.compare_digest(row["token_hash"], sha(token)):
        await ws.close(4003)
        return
    role = "helper" if hello.get("role") == "helper" else "agent"
    room = hub.setdefault(dev_id, Room())
    old = getattr(room, role)
    if old:  # newer connection replaces a stale one
        try:
            await old.close()
        except Exception:
            pass
    setattr(room, role, ws)
    await broadcast_status(room)
    await notify_peers(room)
    try:
        while True:
            msg = await ws.receive()
            if msg["type"] == "websocket.disconnect":
                break
            if msg.get("bytes") is not None:  # screen frame -> everybody watching
                await asyncio.gather(*(safe_send(c, msg["bytes"]) for c in list(room.clients.values())))
            elif msg.get("text"):
                try:
                    cid = json.loads(msg["text"]).get("cid")
                except Exception:
                    continue
                if cid and cid in room.clients:
                    await safe_send(room.clients[cid], msg["text"])
                elif not cid:
                    await asyncio.gather(*(safe_send(c, msg["text"]) for c in list(room.clients.values())))
    except WebSocketDisconnect:
        pass
    finally:
        if getattr(room, role) is ws:
            setattr(room, role, None)
            await broadcast_status(room)


@app.websocket("/ws/client")
async def ws_client(ws: WebSocket):
    try:
        hello = await first_message(ws)
    except WebSocketDisconnect:
        return
    data = verify(hello.get("token", ""))
    dev_id = hello.get("device_id", "")
    with db() as conn:
        row = conn.execute("SELECT 1 FROM devices WHERE id=? AND user_id=?", (dev_id, (data or {}).get("sub"))).fetchone()
    if not data or data.get("kind") != "user" or not row:
        await ws.close(4003)
        return
    room = hub.setdefault(dev_id, Room())
    cid = secrets.token_hex(6)
    room.clients[cid] = ws
    await safe_send(ws, room.status())
    await notify_peers(room)
    try:
        while True:
            try:
                m = json.loads(await ws.receive_text())
            except json.JSONDecodeError:
                continue
            t = str(m.get("type", ""))
            if t.startswith("_"):
                continue  # control messages are server-internal
            target = room.helper if (t.startswith(DESKTOP_PREFIXES) and room.helper) else room.agent
            if target is None:
                await safe_send(ws, {"id": m.get("id"), "ok": False,
                                     "error": "Laptop agent is offline (PC may be at the login screen)"})
                continue
            m["cid"] = cid
            await safe_send(target, m)
    except WebSocketDisconnect:
        pass
    finally:
        room.clients.pop(cid, None)
        await notify_peers(room)


# ---------------------------------------------------------------- static PWA
@app.get("/")
def index():
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})


app.mount("/", StaticFiles(directory=STATIC), name="static")
