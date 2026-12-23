"""
Genius SetList Mobile â€” Companion (Windows tray app)
Talks to REAPER via a Lua file bridge (genius_bridge.lua), same mechanism as
the original Genius SetList desktop app. Serves the mobile-optimized React
frontend and a REST/WebSocket API over the machine's Wi-Fi/LAN address so an
Android phone (native WebView shell) can reach it from the same access point.

No REAPER HTTP API, no reapy â€” the bridge writes state to genius_state.json
and reads commands from genius_cmd.json in REAPER's resource path.

SETUP (one time, in REAPER):
  Actions > Load ReaScript > genius_bridge.lua > Run
  Optionally: Actions > Add to startup actions
"""

import sys, os, threading, time, json, asyncio, uvicorn, uuid, secrets, subprocess, html, webbrowser

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect, APIRouter, Depends, Header, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, Field
from typing import Dict, List, Optional

import pairing
import sheets
import audience
import announcer
import video_window
import sequencer
import setlist_mail

# Overridable so a second copy can run alongside one that's already holding
# 9760 (a dev instance, or testing a new build) without a port clash.
PORT = int(os.environ.get("GENIUS_SETLIST_PORT") or 9760)
APP_VERSION = "1.16.0"
UPDATE_REPO = "vgmdrums/reaper-setlist-mobile"
# The genius_bridge.lua in this build reports itself as this version (bridge_version in
# genius_state.json). REAPER keeps running whatever copy of the script it loaded, so after
# an update the bridge has to be restarted in REAPER â€” the page says so while it reports less.
BRIDGE_VERSION = 13

# â”€â”€ Bridge file paths â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
def get_reaper_resource_path() -> str:
    """Find Reaper's resource path (where reaper.ini lives)."""
    # Lets a test copy (or a second REAPER install) use its own folder instead
    # of whatever the registry says â€” nothing it does can then reach the real one.
    override = os.environ.get("GENIUS_REAPER_RESOURCE")
    if override:
        return override
    import winreg
    try:
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"SOFTWARE\REAPER")
        path, _ = winreg.QueryValueEx(key, "REAPER_RESOURCE_PATH")
        return path
    except OSError:
        pass
    appdata = os.environ.get("APPDATA", "")
    candidates = [
        os.path.join(appdata, "REAPER"),
        r"C:\Users\Default\AppData\Roaming\REAPER",
    ]
    for c in candidates:
        if os.path.isdir(c):
            return c
    return appdata

REAPER_RESOURCE = get_reaper_resource_path()
STATE_FILE = os.path.join(REAPER_RESOURCE, "genius_state.json")
CMD_FILE   = os.path.join(REAPER_RESOURCE, "genius_cmd.json")
ANNOUNCE_FILE = os.path.join(REAPER_RESOURCE, "genius_announce.json")   # announcer audio for the bridge to play (its own file: a song's /play command must not overwrite it)

if getattr(sys, "frozen", False):
    BRIDGE_SCRIPT = os.path.join(sys._MEIPASS, "genius_bridge.lua")
else:
    BRIDGE_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "genius_bridge.lua")

print(f"  State file: {STATE_FILE}")
print(f"  Bridge script: {BRIDGE_SCRIPT}")

# â”€â”€ Bridge state reader â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
_state_cache = {}
_state_mtime = 0.0

def read_bridge_state() -> dict:
    global _state_cache, _state_mtime
    try:
        mtime = os.path.getmtime(STATE_FILE)
        if mtime == _state_mtime:
            return _state_cache
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            raw = f.read().strip()
        if raw:
            _state_cache = json.loads(raw)
            _state_mtime = mtime
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        pass
    return _state_cache

# â”€â”€ Bridge event log â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
# Connection drops and changes of which bridge copy is writing the state file go to bridge_events.log
# (next to the setlists), so an intermittent "REAPER not connected" / "restart the bridge" can be traced.
def _bridge_log_path() -> str:
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    d = os.path.join(base, "GeniusSetListMobile")
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, "bridge_events.log")

def _bridge_monitor():
    path = None
    last = None
    while True:
        time.sleep(0.2)
        try:
            if path is None:
                path = _bridge_log_path()
            try:
                age = time.time() - os.path.getmtime(STATE_FILE)
            except OSError:
                age = None
            st = read_bridge_state()
            sig = (age is not None and age < 3.0, st.get("bridge_version"), st.get("instance"))
            if sig != last:
                last = sig
                if os.path.exists(path) and os.path.getsize(path) > 200_000:
                    os.remove(path)
                with open(path, "a", encoding="utf-8") as f:
                    f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} connected={sig[0]} bridge_version={sig[1]} "
                            f"instance={sig[2]} state_age={'-' if age is None else f'{age:.1f}s'}\n")
        except Exception:
            pass

# â”€â”€ REAPER's video window in OBS (video_window.py) â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
def _video_window_loop():
    while True:
        try:
            video_window.tidy(audience.hub.cfg["video_behind"])
        except Exception:
            pass
        time.sleep(2)

def bridge_connected() -> bool:
    try:
        mtime = os.path.getmtime(STATE_FILE)
        return (time.time() - mtime) < 3.0
    except OSError:
        return False

def send_command(action: int = 0, pos: float = None, loop_pos: float = None, quantize: bool = False) -> bool:
    cmd = {"id": str(uuid.uuid4()), "ts": int(time.time())}   # ts: the bridge ignores a command that sat unread for seconds
    if action:
        cmd["action"] = action
    if pos is not None:
        cmd["pos"] = pos
    if loop_pos is not None:
        cmd["loop_pos"] = loop_pos
    if quantize:
        # Song change while REAPER is playing: the bridge waits for the next quarter note
        # before jumping (bridge v6+; an older bridge ignores this and jumps at once).
        cmd["quantize"] = True
    try:
        with open(CMD_FILE, "w", encoding="utf-8") as f:
            json.dump(cmd, f, separators=(',', ':'))
        return True
    except OSError:
        return False

def _send_announce(req: dict) -> bool:
    try:
        with open(ANNOUNCE_FILE, "w", encoding="utf-8") as f:
            json.dump(req, f, separators=(',', ':'))
        return True
    except OSError:
        return False

announcer.bridge_send = _send_announce
announcer.bridge_state = lambda: read_bridge_state() if bridge_connected() else {}

def install_bridge() -> dict:
    """Copy genius_bridge.lua into REAPER's Scripts folder, quitting a running
    bridge first if the file is locked."""
    import shutil
    log = []
    if not os.path.exists(BRIDGE_SCRIPT):
        log.append(f"FAIL: Bridge script not found at: {BRIDGE_SCRIPT}")
        return {"success": False, "log": log}

    scripts_dir = os.path.join(REAPER_RESOURCE, "Scripts")
    os.makedirs(scripts_dir, exist_ok=True)
    dest = os.path.join(scripts_dir, "genius_bridge.lua")

    try:
        shutil.copy2(BRIDGE_SCRIPT, dest)
        log.append(f"OK: Copied bridge to: {dest}")
        log.append("Now in Reaper: Actions > Load ReaScript > select genius_bridge.lua > Run")
        return {"success": True, "log": log, "script_path": dest}
    except PermissionError:
        pass
    except OSError as e:
        log.append(f"FAIL: {e}")
        return {"success": False, "log": log}

    log.append("Bridge is running â€” sending quit command to release file lock...")
    if not send_command(action=0) or True:
        pass
    try:
        with open(CMD_FILE, "w", encoding="utf-8") as f:
            json.dump({"id": str(uuid.uuid4()), "quit": True}, f, separators=(',', ':'))
    except OSError as e:
        log.append(f"FAIL: Could not write quit command: {e}")
        return {"success": False, "log": log}

    for _ in range(30):
        time.sleep(0.1)
        if not bridge_connected():
            break
    time.sleep(0.3)

    try:
        shutil.copy2(BRIDGE_SCRIPT, dest)
        log.append(f"OK: Bridge terminated and updated at: {dest}")
        log.append("IMPORTANT: restart it â€” Actions > Run ReaScript > genius_bridge.lua")
        return {"success": True, "log": log, "script_path": dest, "needs_restart": True}
    except OSError as e:
        log.append(f"FAIL after termination: {e}")
        return {"success": False, "log": log}

# â”€â”€ Static path (built frontend) â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
def get_static_path():
    if getattr(sys, "frozen", False):
        return os.path.join(sys._MEIPASS, "static")
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")

STATIC_PATH = get_static_path()

# â”€â”€ Setlist persistence (in %APPDATA%\GeniusSetListMobile, survives reinstalls) â”€â”€
def get_setlists_path() -> str:
    return os.path.join(pairing.get_config_dir(), "genius_setlists.json")

# â”€â”€ FastAPI â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
app = FastAPI(title="Genius SetList Mobile", version="1.0.0")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_credentials=True,
                   allow_methods=["*"], allow_headers=["*"])

# â”€â”€ Auth â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
# Pairing (host/port/token) is handed to the phone once, in answer to the pairing
# phrase the tray app displays (see start_discovery_server) â€” there is no
# unauthenticated Wi-Fi-reachable endpoint that reveals the token.
# Every real API route (REST + WS) requires it; the static app shell (index
# .html/js/css/manifest) does not, since it carries no data and the WebView's
# very first navigation is a plain GET with the token only in the query string.
def _valid_token(candidate: Optional[str]) -> bool:
    return bool(candidate) and secrets.compare_digest(candidate, pairing.get_or_create_token())

async def require_token(authorization: Optional[str] = Header(None), token: Optional[str] = Query(None)):
    provided = token
    if not provided and authorization and authorization.lower().startswith("bearer "):
        provided = authorization[7:]
    if not _valid_token(provided):
        raise HTTPException(401, "Invalid or missing pairing token")

async def require_admin(x_device_id: Optional[str] = Header(None, alias="X-Device-Id")):
    """Guards structural-edit endpoints (saving setlists) so a non-admin
    device can't bypass the frontend's Edit-mode gate by calling the API
    directly. Playback/transport endpoints are intentionally NOT gated the
    same way â€” see require_transport_control below. No admin assigned yet
    means nobody can edit â€” see pairing.get_admin_device_ids()."""
    if x_device_id not in pairing.get_admin_device_ids():
        raise HTTPException(403, "Only an admin device can edit setlists")

# Each open WebSocket is a "session". A transport command carries its session id and how long the session had been
# open (on the phone's clock) when it was sent. A command from a session that has since ended (the phone dropped off
# Wi-Fi and its request was held up on the way), or one that took more than a few seconds to arrive, is refused â€”
# so nothing a disconnected device did gets replayed all at once when it reconnects.
_ws_sessions: Dict[str, dict] = {}      # session id -> {"t0": monotonic start, "device": device id}
STALE_COMMAND_SECONDS = 4.0

def _command_is_stale(session: Optional[str], age_ms: Optional[str]) -> bool:
    if not session:
        return False                      # an older app that doesn't send a session: accept as before
    info = _ws_sessions.get(session)
    if info is None:
        return True                       # that connection has ended
    try:
        sent_after = float(age_ms) / 1000.0
    except (TypeError, ValueError):
        return False
    return (time.monotonic() - info["t0"]) - sent_after > STALE_COMMAND_SECONDS

async def require_transport_control(x_device_id: Optional[str] = Header(None, alias="X-Device-Id"),
                                    x_session: Optional[str] = Header(None, alias="X-Session"),
                                    x_session_age: Optional[str] = Header(None, alias="X-Session-Age")):
    """Guards play/stop/seek/etc. A device can be locked to view-only in
    Stage view (tray: uncheck 'Play/Stop') independently of admin status â€”
    admins are always exempt from this specific restriction."""
    if _command_is_stale(x_session, x_session_age):
        raise HTTPException(409, "Stale command from a disconnected session â€” ignored")
    if not pairing.can_control_playback(x_device_id):
        raise HTTPException(403, "This device doesn't have playback control")

api = APIRouter(dependencies=[Depends(require_token)])

# â”€â”€ Connected-client tracking (shown in the tray status window) â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
class ConnectionManager:
    def __init__(self):
        self.connections: List[dict] = []  # [{"ws":..., "label":..., "device_id":..., "connected_at":...}]

    async def connect(self, ws: WebSocket, label: str = "phone", device_id: str = ""):
        await ws.accept()
        self.connections.append({"ws": ws, "label": label, "device_id": device_id, "connected_at": time.time()})

    def disconnect(self, ws: WebSocket):
        self.connections = [c for c in self.connections if c["ws"] is not ws]

    async def broadcast(self, msg: dict):
        async def send(ws):
            try:
                await asyncio.wait_for(ws.send_json(msg), 1.0)
            except Exception:
                self.disconnect(ws)
        for c in list(self.connections):
            asyncio.create_task(send(c["ws"]))

    async def broadcast_roles(self):
        """Tell every connected device its current isAdmin/canControl â€”
        called on connect and whenever the tray changes either one, so a
        role change takes effect live without needing a reconnect."""
        admin_ids = pairing.get_admin_device_ids()
        dead = []
        for c in self.connections:
            device_id = c["device_id"]
            is_admin = bool(device_id) and device_id in admin_ids
            can_control = is_admin or (bool(device_id) and pairing.can_control_playback(device_id))
            try:
                await c["ws"].send_json({"type": "role", "isAdmin": is_admin, "canControl": can_control})
            except Exception:
                dead.append(c["ws"])
        for ws in dead:
            self.disconnect(ws)

    def list_clients(self) -> List[dict]:
        admin_ids = pairing.get_admin_device_ids()
        return [{"label": c["label"], "device_id": c["device_id"], "connected_at": c["connected_at"],
                  "is_admin": bool(c["device_id"]) and c["device_id"] in admin_ids} for c in self.connections]

manager = ConnectionManager()

_last_playback: dict = {"type": "playback_state", "is_playing": False, "region_id": None, "item_id": None, "child_index": -1}

class PlayRequest(BaseModel):
    region_id: str; start: float; end: float
    item_id: Optional[str] = None
    child_index: Optional[int] = None
    sub_index: Optional[int] = None      # a choice that is a section: which of its songs
    sub_choice: Optional[int] = None     # ...and when that song is a folder: which of its choices (sub-choices)
    name: Optional[str] = None           # the song's name as the app shows it (the announcer's fallback)
    quantize: bool = True   # change song on the next quarter note when something is playing
    setlist_id: Optional[str] = None
    v: int = 0              # 2: a web app that leaves moving on to this PC (older pages did it themselves)
    tie: Optional[int] = None           # which tie breaker song this is (set by the PC, see /tiebreak)
    after_tie: bool = False             # back at the choice after the tie breaker

class SeekRequest(BaseModel):
    pos: float

class SaveSetlistsRequest(BaseModel):
    setlists: list

class MidiSendCCRequest(BaseModel):
    device: str
    cc: int
    value: int = 127
    channel: int = 0

# â”€â”€ API â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
@api.get("/version")
async def version():
    """What the web app shows in its footer, so it's obvious which companion a
    phone is actually talking to."""
    return {"version": APP_VERSION}

@api.get("/health")
async def health():
    import platform
    connected = bridge_connected()
    state = read_bridge_state() if connected else {}
    issues = []
    if not connected:
        if not os.path.exists(STATE_FILE):
            issues.append("Bridge not running. The Lua bridge script needs to be loaded in Reaper.")
        else:
            issues.append("Bridge state file is stale â€” is genius_bridge.lua still running in Reaper?")
        issues.append("In Reaper: Actions > Load ReaScript > genius_bridge.lua > Run")
    return {
        "reaper_connected": connected,
        "api_port": PORT,
        "interface": "Lua file bridge (genius_bridge.lua)",
        "platform": platform.system(),
        "python_version": platform.python_version(),
        "state_file": STATE_FILE,
        "bridge_script": BRIDGE_SCRIPT,
        "current_project": state.get("proj_path") or state.get("proj_name"),
        "region_count": len(state.get("regions", [])),
        "issues": issues or None,
    }

@api.get("/projects")
async def get_projects():
    if not bridge_connected(): return []
    state = read_bridge_state()
    path = state.get("proj_path", "")
    name = state.get("proj_name", "")
    if not name and path:
        name = os.path.splitext(os.path.basename(path))[0]
    if not name and not path:
        return []
    return [{"index": 0, "name": name, "path": path, "active": True}]

@api.get("/regions")
async def get_regions():
    if not bridge_connected(): return []
    return read_bridge_state().get("regions", [])

@api.get("/tracks")
async def get_tracks():
    if not bridge_connected(): return []
    return read_bridge_state().get("tracks", [])

MIDI_BLOCKLIST = {"microsoft gs wavetable synth", "virtual midi keyboard"}

@api.get("/midi-devices")
async def get_midi_devices():
    if not bridge_connected(): return []
    state = read_bridge_state()
    return [d for d in state.get("midi_devices", [])
            if d.get("name", "").lower() not in MIDI_BLOCKLIST]

@api.get("/instructions")
async def get_instructions():
    path = _bundled("instructions.txt")
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            return {"text": f.read()}
    return {"text": "Instructions file not found."}

@api.get("/config-status")
async def config_status():
    path = get_setlists_path()
    if not os.path.exists(path):
        return {"first_run": True}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return {"first_run": not (isinstance(data, list) and len(data) > 0)}
    except (json.JSONDecodeError, OSError):
        return {"first_run": True}

@api.post("/seek", dependencies=[Depends(require_transport_control)])
async def seek(req: SeekRequest):
    if bridge_connected():
        send_command(pos=req.pos)
    return {"status": "sought"}

@api.post("/play", dependencies=[Depends(require_transport_control)])
async def play(req: PlayRequest):
    # A page from before 1.9.0 (not reloaded yet) still moves to the next song by itself: the PC does that now, so
    # its automatic jumps (never on the beat) are dropped rather than doubled.
    if req.v < 2 and not req.quantize and req.item_id:
        return {"status": "ignored", "results": False}
    return await start_song(req)

async def start_song(req: PlayRequest):
    global _last_playback
    if bridge_connected():
        send_command(pos=req.start, action=1007, quantize=req.quantize)
    if req.item_id:
        seq.started(req.item_id, req.child_index, req.sub_index, req.sub_choice, req.start, req.end,
                    req.setlist_id, read_bridge_state().get("proj_path", "") if bridge_connected() else "",
                    tie=req.tie)
    else:
        seq.clear()          # a region auditioned on its own: nothing follows it
    results = False          # the results region: the winner starts as it ends
    if req.item_id:          # a setlist song starts: the announcer says it
        try:
            announcer.announce_song(_region_name(req.start, req.end) or req.name or "")
        except Exception as e:
            print(f"[announcer] {e}")
    # (a tie breaker, and the return from it, change nothing for the votes: no new vote, no automatic winner)
    if req.item_id and req.tie is None and not req.after_tie:   # a song marked as an audience vote posts it as it starts
        try:
            results = audience.song_started(get_setlists_path(), req.item_id, req.child_index, req.start, req.end,
                                            _region_name(req.start, req.end))
        except Exception as e:
            print(f"[audience] {e}")          # the audience features never stop the set
        seq.set_results(results)
    msg = {"type": "playback_state", "is_playing": True,
           "region_id": req.region_id, "position": req.start,
           "item_id": req.item_id, "child_index": req.child_index, "sub_index": req.sub_index or 0, "sub_choice": -1 if req.sub_choice is None else req.sub_choice, "results": results,
           "tie": req.tie, "tie_name": req.name if req.tie is not None else None}
    _last_playback = msg
    await manager.broadcast(msg)
    return {"status": "playing", "results": results}

# ── the set runs on this PC (sequencer.py): devices can come and go ──
_setlists_cache = (None, [])

def _saved_setlists() -> list:
    global _setlists_cache
    path = get_setlists_path()
    try:
        mtime = os.path.getmtime(path)
        if mtime != _setlists_cache[0]:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            _setlists_cache = (mtime, data if isinstance(data, list) else [])
    except (OSError, json.JSONDecodeError):
        pass                                  # being written: use what we had
    return _setlists_cache[1]

# ── the tie breaker: one list of regions per REAPER project ──
def _tie_file() -> str:
    return os.path.join(os.path.dirname(pairing.CONFIG_FILE), "genius_tiebreakers.json")

def _project_key(path: str) -> str:
    return os.path.normcase(os.path.normpath(path)) if path else ""

def _tie_all() -> dict:
    try:
        with open(_tie_file(), "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}

def _tie_entries(project: str) -> list:
    return _tie_all().get(_project_key(project)) or []

def _open_project() -> str:
    return (read_bridge_state().get("proj_path", "") if bridge_connected() else "") or ""

class TieBreakerSave(BaseModel):
    project: str
    items: list

class TieBreakRequest(BaseModel):
    item_id: str                         # the folder whose choice is waiting
    child_index: int = -1                # sub-choices: the choice and the song that are waiting
    sub_index: int = 0
    setlist_id: Optional[str] = None
    at: int = 0                          # (start again from a later song of the tie breaker, after a pause)

@api.get("/tiebreaker")
async def load_tiebreaker():
    project = _open_project()
    return {"project": project, "items": _tie_entries(project)}

@api.post("/tiebreaker", dependencies=[Depends(require_admin)])
async def save_tiebreaker(req: TieBreakerSave):
    if not req.project:
        raise HTTPException(409, "Open the project in REAPER first")
    data = _tie_all()
    items = [i for i in req.items if isinstance(i, dict) and i.get("name")][:100]
    if items:
        data[_project_key(req.project)] = items
    else:
        data.pop(_project_key(req.project), None)
    try:
        with open(_tie_file() + ".tmp", "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        os.replace(_tie_file() + ".tmp", _tie_file())
    except OSError as e:
        raise HTTPException(500, f"Could not save: {e}")
    await manager.broadcast({"type": "tiebreaker_changed"})
    return {"status": "saved", "count": len(items)}

@api.post("/tiebreak", dependencies=[Depends(require_transport_control)])
async def tiebreak(req: TieBreakRequest):
    """The TIE BREAKER was chosen: play its songs, then come back to this choice."""
    action = {"do": "play", "item_id": req.item_id, "child": req.child_index, "sub": req.sub_index, "sub_choice": -1,
              "setlist_id": req.setlist_id, "tie": max(0, req.at)}
    state = read_bridge_state() if bridge_connected() else {}
    song = seq.song(action, state.get("regions") or [], state.get("proj_path", ""))
    if not song:
        raise HTTPException(409, "There is no tie breaker for this project")
    return await start_song(PlayRequest(
        region_id=song["region_id"], start=song["start"], end=song["end"], name=song["name"], item_id=req.item_id,
        child_index=req.child_index, sub_index=req.sub_index, sub_choice=-1, setlist_id=req.setlist_id,
        quantize=True, v=2, tie=action["tie"]))

class TieStepRequest(BaseModel):
    by: int = 1                          # 1: on, -1: back

@api.post("/tiebreak/step", dependencies=[Depends(require_transport_control)])
async def tiebreak_step(req: TieStepRequest):
    """Next / Prev / the arrow keys while the tie breaker plays: move within it (on from the last: the choice)."""
    if not seq.now or seq.now.get("tie") is None:
        raise HTTPException(409, "The tie breaker isn't playing")
    state = read_bridge_state() if bridge_connected() else {}
    action = seq.tie_step(state.get("regions") or [], req.by)
    if not action:
        return {"status": "ignored"}     # back from the first song: stay on it
    await _sequence_step(action, quantize=True)      # (on the beat, like any change somebody asks for)
    return {"status": "ok"}

seq = sequencer.Sequencer(_saved_setlists,
                          lambda: os.path.join(os.path.dirname(pairing.CONFIG_FILE), "now_playing.json"),
                          _tie_entries)

async def _stop_set(ended: bool):
    global _last_playback
    seq.clear()
    if bridge_connected():
        send_command(action=1016)
    audience.hub.votes.stopped()
    msg = {"type": "playback_state", "is_playing": False, "region_id": None, "item_id": None, "child_index": -1,
           "ended": ended}
    _last_playback = msg
    await manager.broadcast(msg)

async def _sequence_step(action: dict, quantize: bool = False):
    if action["do"] == "loop":
        send_command(loop_pos=action["pos"])
        await manager.broadcast({"position": action["pos"], "is_playing": True})
        return
    if action["do"] == "stop":
        await _stop_set(action["ended"])
        return
    if action["do"] == "winner":
        item_id = action["item_id"]
        try:
            child = audience.hub.votes.winner_for(item_id).get("child_index", -1)
        except Exception as e:
            print(f"[sequencer] winner: {e}"); child = -1
        setlist_id = (seq.now or {}).get("setlist_id")
        probe = {"do": "play", "item_id": item_id, "child": child, "sub": 0, "sub_choice": -1, "setlist_id": setlist_id}
        if child < 0 or not seq.song(probe, read_bridge_state().get("regions") or []):
            probe["child"] = seq.selected_child(item_id)
        action = probe
    state = read_bridge_state()
    song = seq.song(action, state.get("regions") or [], state.get("proj_path", ""))
    if not song:
        print(f"[sequencer] can't find the next song in REAPER: {action}")
        await _stop_set(False)                # better silent than playing on into the wrong song
        return
    await start_song(PlayRequest(
        region_id=song["region_id"], start=song["start"], end=song["end"], name=song["name"],
        item_id=action["item_id"], child_index=action["child"], sub_index=action["sub"],
        sub_choice=action["sub_choice"], setlist_id=action.get("setlist_id"), quantize=quantize, v=2,
        tie=action.get("tie"), after_tie=bool(action.get("after_tie"))))

async def sequence_loop():
    restored = False
    while True:
        await asyncio.sleep(0.01)
        try:
            if not bridge_connected():
                continue
            state = read_bridge_state()
            if not restored:
                restored = True
                if seq.now is None:
                    seq.restore(state)
            action = seq.tick(state)
            if action:
                await _sequence_step(action)
        except Exception as e:                # never let the set's run die mid-show
            print(f"[sequencer] {e}")
            await asyncio.sleep(0.5)

@app.on_event("startup")
async def _start_sequencer():
    app.state.sequencer = asyncio.create_task(sequence_loop())

def _region_names() -> list:
    state = read_bridge_state() if bridge_connected() else {}
    return [r.get("name") for r in state.get("regions", []) if r.get("name")]

def _region_name(start: float, end: float) -> str:
    """The live name of the region being played ("" if REAPER can't say)."""
    state = read_bridge_state() if bridge_connected() else {}
    return next((r.get("name") or "" for r in state.get("regions", [])
                 if abs(r.get("start", -1) - start) < 0.05 and abs(r.get("end", -1) - end) < 0.05), "")

# â”€â”€ Announcer: the song's name said aloud in a Windows voice (announcer.py) â”€â”€
class AnnounceConfig(BaseModel):
    enabled: Optional[bool] = None
    voice: Optional[str] = None
    rate: Optional[float] = None
    volume: Optional[float] = None
    prefix: Optional[str] = None
    device: Optional[str] = None

class AnnounceText(BaseModel):
    name: str
    text: str = ""
    silent: bool = False

class AnnounceTest(BaseModel):
    text: Optional[str] = None
    name: Optional[str] = None

@api.get("/announce/config")
async def announce_config():
    return {**announcer.get_config(), **(await asyncio.to_thread(announcer.devices_and_voices))}

@api.put("/announce/config", dependencies=[Depends(require_admin)])
async def announce_set_config(req: AnnounceConfig):
    return announcer.set_config(req.model_dump())

@api.get("/announce/texts")
async def announce_texts():
    return {"texts": announcer.get_texts(), "prefix": announcer.get_config()["prefix"]}

@api.put("/announce/text", dependencies=[Depends(require_admin)])
async def announce_set_text(req: AnnounceText):
    return announcer.set_text(req.name, req.text, req.silent)

class TtsFile(BaseModel):
    slot: str = Field("venue", max_length=10)           # "city" or "venue"
    text: str = Field("", max_length=500)
    voice: str = Field("Microsoft David", max_length=80)
    path: str = Field("", max_length=600)

@api.get("/tts/file")
async def tts_file_get():
    return {**announcer.get_tts_file(), "voices": await asyncio.to_thread(announcer.list_voices)}

@api.put("/tts/file", dependencies=[Depends(require_admin)])
async def tts_file_set(req: TtsFile):
    return announcer.set_tts_file(req.slot, req.text, req.voice, req.path)

@api.post("/tts/preview", dependencies=[Depends(require_admin)])
async def tts_preview(req: TtsFile):
    """Listen to the text first, out of the announcer's chosen output."""
    if not req.text.strip():
        raise HTTPException(400, "Type the text to speak")
    return await asyncio.to_thread(announcer.speak_with, req.text.strip(), req.voice)

@api.post("/tts/make", dependencies=[Depends(require_admin)])
async def tts_make(req: TtsFile):
    """Speak the text and write it over the chosen .wav file (what REAPER plays for the venue's name, say)."""
    announcer.set_tts_file(req.slot, req.text, req.voice, req.path)
    return await asyncio.to_thread(announcer.make_file, req.text, req.voice, req.path)

@api.post("/announce/test", dependencies=[Depends(require_admin)])
async def announce_test(req: AnnounceTest):
    """Say something now (even while the announcer is switched off) so the voice and output can be checked."""
    cfg = announcer.get_config()
    text = (req.text or "").strip() or announcer.what_to_say(req.name or "", cfg) or "Testing the announcer"
    result = await asyncio.to_thread(announcer.test, text)
    return {"status": "speaking" if result["ok"] else "failed", "text": text, **result}

@api.get("/results-winner", dependencies=[Depends(require_transport_control)])
async def results_winner(item_id: str):
    return audience.hub.votes.winner_for(item_id)

@api.post("/midi-reset", dependencies=[Depends(require_transport_control)])
async def midi_reset():
    if bridge_connected():
        send_command(action=40345)
    return {"status": "ok"}

@api.post("/midi/send-cc", dependencies=[Depends(require_transport_control)])
async def midi_send_cc(req: MidiSendCCRequest):
    """Send a MIDI CC message to a named output device via the Windows MIDI API."""
    import ctypes

    class MIDIOUTCAPSW(ctypes.Structure):
        _fields_ = [
            ("wMid", ctypes.c_ushort), ("wPid", ctypes.c_ushort),
            ("dwDriverVersion", ctypes.c_ulong), ("szPname", ctypes.c_wchar * 32),
            ("wTechnology", ctypes.c_ushort), ("wVoices", ctypes.c_ushort),
            ("wNotes", ctypes.c_ushort), ("wChannelMask", ctypes.c_ushort),
            ("dwSupport", ctypes.c_ulong),
        ]

    winmm = ctypes.windll.winmm
    num_devs = winmm.midiOutGetNumDevs()
    device_idx = None
    target = req.device.lower()
    for i in range(num_devs):
        caps = MIDIOUTCAPSW()
        if winmm.midiOutGetDevCapsW(i, ctypes.byref(caps), ctypes.sizeof(caps)) == 0:
            name = caps.szPname.rstrip('\x00')
            if target in name.lower() or name.lower() in target:
                device_idx = i
                break
    if device_idx is None:
        return {"status": "error", "note": f"device '{req.device}' not found in MIDI outputs"}

    handle = ctypes.c_void_p()
    if winmm.midiOutOpen(ctypes.byref(handle), device_idx, 0, 0, 0) != 0:
        return {"status": "error", "note": "midiOutOpen failed"}
    ch = max(0, min(15, req.channel)); cc = max(0, min(127, req.cc)); val = max(0, min(127, req.value))
    winmm.midiOutShortMsg(handle, ctypes.c_ulong((0xB0 | ch) | (cc << 8) | (val << 16)))
    winmm.midiOutClose(handle)
    return {"status": "ok"}

@api.post("/loop-seek", dependencies=[Depends(require_transport_control)])
async def loop_seek(req: SeekRequest):
    return {"status": "ignored"}          # only pages from before 1.9.0 ask; the PC does the looping itself

@api.post("/play-selected", dependencies=[Depends(require_transport_control)])
async def play_selected():
    if not bridge_connected(): return {"status": "bridge not running"}
    seq.clear()
    send_command(action=40718)
    time.sleep(0.08)
    send_command(action=1007)
    return {"status": "playing selected"}

@api.post("/stop", dependencies=[Depends(require_transport_control)])
async def stop():
    global _last_playback
    seq.clear()
    if bridge_connected():
        send_command(action=1016)
    audience.hub.votes.stopped()
    msg = {"type": "playback_state", "is_playing": False, "region_id": None, "item_id": None, "child_index": -1}
    _last_playback = msg
    await manager.broadcast(msg)
    return {"status": "stopped"}

@api.post("/pause", dependencies=[Depends(require_transport_control)])
async def pause():
    if bridge_connected():
        send_command(action=1008)
    return {"status": "toggled pause"}

@api.get("/transport")
async def transport():
    if not bridge_connected():
        return {"is_playing": False, "position": 0.0}
    state = read_bridge_state()
    return {
        "is_playing": state.get("is_playing", False),
        "is_paused": state.get("is_paused", False),
        "position": state.get("position", 0.0),
    }

@api.get("/current-project-path")
async def current_project_path():
    if not bridge_connected(): return {"path": "", "name": ""}
    state = read_bridge_state()
    path = state.get("proj_path", "")
    name = state.get("proj_name", "")
    if not name and path:
        name = os.path.splitext(os.path.basename(path))[0]
    return {"path": path, "name": name}

@api.get("/recent-projects")
async def recent_projects():
    """The projects REAPER opened lately (its File > Recent projects list), newest first, so a setlist can be
    relinked to one with a tap instead of typing a path."""
    import configparser
    out = []
    try:
        ini = os.path.join(get_reaper_resource_path(), "reaper.ini")
        cp = configparser.RawConfigParser(strict=False)
        cp.optionxform = str
        cp.read(ini, encoding="utf-8")
        if cp.has_section("Recent"):
            for k in sorted(cp.options("Recent")):
                p = (cp.get("Recent", k) or "").strip()
                if k.lower().startswith("recent") and p.lower().endswith(".rpp") and os.path.isfile(p):
                    out.append({"path": p, "name": os.path.splitext(os.path.basename(p))[0],
                                "folder": os.path.basename(os.path.dirname(p))})
    except Exception as e:
        print(f"[recent-projects] {e}")
    return {"projects": out}

@api.post("/link-current-project")
async def link_current_project():
    """Replaces the old desktop app's native file-browse dialog (not available
    headless): link a setlist to whatever project REAPER currently has open."""
    if not bridge_connected():
        raise HTTPException(400, "REAPER bridge not connected â€” open a project in REAPER first.")
    state = read_bridge_state()
    path = state.get("proj_path", "")
    if not path:
        raise HTTPException(400, "No project is currently open in REAPER.")
    name = state.get("proj_name") or os.path.splitext(os.path.basename(path))[0]
    return {"path": path, "name": name}

@api.post("/open-reaper")
async def open_reaper_app():
    import subprocess, winreg
    paths = []
    try:
        key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
              r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\REAPER.exe")
        p, _ = winreg.QueryValueEx(key, None); paths.append(p)
    except OSError:
        pass
    paths += [
        r"C:\Program Files\REAPER (x64)\reaper.exe",
        r"C:\Program Files (x86)\REAPER\reaper.exe",
        r"C:\Program Files\REAPER\reaper.exe",
    ]
    for p in paths:
        if os.path.exists(p):
            try:
                subprocess.Popen([p], creationflags=subprocess.DETACHED_PROCESS)
                return {"status": "launched", "path": p}
            except OSError as e:
                raise HTTPException(500, str(e))
    raise HTTPException(404, "Reaper not found. Please launch it manually.")

# â”€â”€ Sheet music (PDF charts named after a region) â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
@api.get("/sheet-music")
def sheet_music_list():
    """The PDFs next to the open REAPER project that are named after one of its
    regions (see sheets.py), plus the ones that matched nothing. A plain `def`:
    listing a Drive folder and opening PDFs is blocking work."""
    if not bridge_connected():
        return {"folder": "", "sheets": [], "unmatched": [], "reason": "REAPER isn't connected"}
    state = read_bridge_state()
    return sheets.list_sheets(state.get("proj_path") or "", state.get("regions") or [], pairing.get_sheet_folder())

@api.get("/sheet-music/page")
def sheet_music_page(file: str, n: int = 0, scale: float = 2.0, v: int = 0):
    """One page of a chart as a PNG. Reachable with ?token= as well as the
    Authorization header, since an <img> tag can't send headers."""
    if not bridge_connected():
        raise HTTPException(409, "REAPER isn't connected")
    path = sheets.resolve(read_bridge_state().get("proj_path") or "", pairing.get_sheet_folder(), file)
    if path is None:
        raise HTTPException(404, "No such chart")
    try:
        png = sheets.render_page(path, n, min(max(scale, 0.5), 4.0))
    except IndexError:
        raise HTTPException(404, "No such page")
    except Exception as e:
        raise HTTPException(422, f"Couldn't read that PDF ({e})")
    # `v` is the file's modified time (from /sheet-music), so a URL that carries it
    # never changes meaning â€” safe for a client to keep for good.
    cache = "private, max-age=31536000, immutable" if v else "private, max-age=300"
    return Response(content=png, media_type="image/png", headers={"Cache-Control": cache})

@api.post("/install-bridge")
async def install_bridge_endpoint():
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, install_bridge)

@api.get("/setlists")
async def load_setlists():
    path = get_setlists_path()
    if not os.path.exists(path): return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except (json.JSONDecodeError, OSError) as e:
        print(f"load_setlists error: {e}"); return []

@api.post("/setlists", dependencies=[Depends(require_admin)])
async def save_setlists(req: SaveSetlistsRequest, x_device_id: Optional[str] = Header(None, alias="X-Device-Id")):
    path = get_setlists_path()
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(req.setlists, f, indent=2, ensure_ascii=False)
        # Setlists live on this PC, not on any one phone â€” every connected
        # device (the admin included, so two admin sessions stay in sync too)
        # gets told to re-fetch. by_device_id lets the saving device ignore
        # its own echo instead of clobbering an in-progress local edit.
        await manager.broadcast({"type": "setlists_changed", "by_device_id": x_device_id or ""})
        return {"status": "saved", "path": path, "count": len(req.setlists)}
    except OSError as e:
        raise HTTPException(500, f"Could not save: {e}")

@api.get("/debug/bridge")
async def debug_bridge():
    return {
        "bridge_connected": bridge_connected(),
        "state_file": STATE_FILE,
        "state_file_exists": os.path.exists(STATE_FILE),
        "state_file_age_s": round(time.time() - os.path.getmtime(STATE_FILE), 1) if os.path.exists(STATE_FILE) else None,
        "reaper_resource": REAPER_RESOURCE,
        "bridge_script": BRIDGE_SCRIPT,
        "bridge_script_exists": os.path.exists(BRIDGE_SCRIPT),
        "raw_state": read_bridge_state(),
    }

@api.get("/clients")
async def clients():
    return manager.list_clients()

# â”€â”€ WebSocket â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
TRANSPORT_HEARTBEAT = 0.25      # a screen hears from the PC at least this often (it warns after 4 s of silence)

@app.websocket("/ws")
async def ws_endpoint(websocket: WebSocket, token: Optional[str] = None, device: Optional[str] = "phone",
                       device_id: Optional[str] = None):
    if not _valid_token(token):
        await websocket.close(code=1008)  # policy violation
        return

    device_id = device_id or ""
    # Remember this device (name + last-seen) regardless of admin status â€”
    # the tray's device list is built from this history, not just who's
    # currently online, so admin can be assigned to a device that isn't
    # connected at that exact moment.
    pairing.record_device(device_id, device or "")

    await manager.connect(websocket, label=device or "phone", device_id=device_id)
    session_id = uuid.uuid4().hex
    for old_sid in [k for k, v in _ws_sessions.items() if device_id and v["device"] == device_id]:
        _ws_sessions.pop(old_sid, None)   # this device reconnected: anything still on its way from the old connection is void
    _ws_sessions[session_id] = {"t0": time.monotonic(), "device": device_id}
    loop = asyncio.get_event_loop()
    last_connected = None
    last_region_sig = None
    last_proj_sig = None
    slow_at = time.perf_counter()
    sent, sent_at = None, 0.0

    async def transport(msg):
        nonlocal sent, sent_at
        now = time.perf_counter()
        if msg != sent or now - sent_at >= TRANSPORT_HEARTBEAT:
            sent, sent_at = msg, now
            await websocket.send_json(msg)

    try:
        ok = bridge_connected()
        last_connected = ok
        await websocket.send_json({"type": "connected", "reaper_connected": ok, "interface": "lua-bridge", "session": session_id})
        _is_admin = bool(device_id) and device_id in pairing.get_admin_device_ids()
        await websocket.send_json({"type": "role", "isAdmin": _is_admin,
                                   "canControl": _is_admin or (bool(device_id) and pairing.can_control_playback(device_id))})
        await websocket.send_json({k: v for k, v in _last_playback.items() if k not in ("position", "is_playing", "ended")})
        while True:
            await asyncio.sleep(0.01)
            ok = bridge_connected()

            if ok != last_connected:
                last_connected = ok
                await websocket.send_json({"type": "connection_changed", "reaper_connected": ok})
                if ok:
                    await websocket.send_json({"type": "regions_changed"})
                    await websocket.send_json({"type": "projects_changed"})
                slow_at, sent = time.perf_counter(), None
                continue

            if not ok:
                await transport({"type": "transport", "reaper_connected": False,
                                 "is_playing": False, "position": 0.0})
                continue

            state = await loop.run_in_executor(None, read_bridge_state)

            is_playing = state.get("is_playing", False)
            position = round(state.get("position", 0.0), 3)
            active_region_id = None
            if is_playing:
                for r in state.get("regions", []):
                    if r.get("start", -1) <= position < r.get("end", 0):
                        active_region_id = r.get("id")
                        break
            await transport({"type": "transport", "reaper_connected": True,
                             "is_playing": is_playing, "position": position,
                             "region_id": active_region_id,
                             "bridge_version": state.get("bridge_version", 0),
                             "bridge_latest": BRIDGE_VERSION,
                             "qn": state.get("qn"), "bpm": state.get("bpm")})

            if time.perf_counter() - slow_at >= 0.5:
                slow_at = time.perf_counter()

                regions = state.get("regions", [])
                region_sig = tuple((r.get("name"), r.get("start"), r.get("end")) for r in regions)
                if region_sig != last_region_sig:
                    if last_region_sig is not None:
                        await websocket.send_json({"type": "regions_changed"})
                    last_region_sig = region_sig

                proj_sig = state.get("proj_path", "")
                if proj_sig != last_proj_sig:
                    last_proj_sig = proj_sig
                    await websocket.send_json({"type": "projects_changed"})

                midi_devices = [d for d in state.get("midi_devices", [])
                                if d.get("name", "").lower() not in MIDI_BLOCKLIST]
                await websocket.send_json({"type": "midi_devices", "devices": midi_devices})

    except WebSocketDisconnect:
        pass
    except RuntimeError as e:
        if "close message has been sent" not in str(e):      # (a send to a screen that has already gone)
            raise
    finally:
        manager.disconnect(websocket)
        _ws_sessions.pop(session_id, None)   # commands still in flight from this connection are now void

# ── emailing the setlist (plain "def": signing in to Gmail takes a moment and must not hold up the live loop) ──
class SetlistEmail(BaseModel):
    to: str = Field(max_length=2000); subject: str = Field(max_length=300)
    html: str = Field(max_length=300_000); text: str = Field(max_length=100_000)

def _mail(what):
    try:
        return what()
    except setlist_mail.MailError as e:
        raise HTTPException(400, str(e))

@api.get("/setlist-mail", dependencies=[Depends(require_admin)])
def mail_status():
    return setlist_mail.status()

@api.post("/setlist-mail/google", dependencies=[Depends(require_admin)])
def mail_google():
    """Opens Google's sign-in page on this PC, whichever screen asked."""
    address = _mail(lambda: setlist_mail.begin_sign_in(PORT))
    if not webbrowser.open(address):
        raise HTTPException(400, "Could not open a browser on the computer running the app.")
    return {"opened": True}

@api.delete("/setlist-mail/google", dependencies=[Depends(require_admin)])
def mail_sign_out():
    return _mail(setlist_mail.sign_out)

@api.post("/setlist-mail/send", dependencies=[Depends(require_admin)])
def mail_send(req: SetlistEmail):
    return {"sent": _mail(lambda: setlist_mail.send(req.to, req.subject, req.html, req.text))}

app.include_router(api)

@app.get(setlist_mail.CALLBACK_PATH)
def google_callback(request: Request, state: str = "", code: str = "", error: str = ""):
    if (request.client.host if request.client else "") not in ("127.0.0.1", "::1"):
        raise HTTPException(403, "Only this computer can finish a sign-in")
    try:
        title, text = "Signed in", f"The setlist can now be emailed from {setlist_mail.finish_sign_in(state, code, error)}."
    except setlist_mail.MailError as e:
        title, text = "Not signed in", str(e)
    return HTMLResponse(
        "<!doctype html><meta charset=utf-8><title>Genius SetList</title>"
        "<body style='font-family:Segoe UI,Arial,sans-serif;background:#0b0b0e;color:#eee;text-align:center;padding:80px 20px'>"
        f"<h1>{html.escape(title)}</h1><p>{html.escape(text)}</p><p style='color:#888'>You can close this tab.</p>")
audience.register(app, _valid_token)

def _transport():
    """(is REAPER playing, where), for votes that open halfway through a song."""
    state = read_bridge_state() if bridge_connected() else {}
    return bool(state.get("is_playing")) and not state.get("is_paused"), float(state.get("position") or 0.0)

audience.hub.transport = _transport      # audience chat / emojis / photos for OBS (audience.py)
audience.hub.regions = _region_names
audience.hub.tracks = lambda: [t.get("name", "") for t in (read_bridge_state().get("tracks") or [])] if bridge_connected() else []

# â”€â”€ Static / SPA (no auth â€” app shell only, no data) â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
def _bundled(filename):
    if getattr(sys, "frozen", False):
        return os.path.join(sys._MEIPASS, filename)
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), filename)

# â”€â”€ USB pairing (no phrase needed) â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
# A phone plugged in with USB debugging already has a tunnel to this PC (see
# usb_tether_loop), so it can ask for its pairing info directly instead of
# typing a phrase. This hands out the token, so it's deliberately narrow:
#  * only loopback callers â€” the tunnel reaches us as 127.0.0.1, a phone on the
#    Wi-Fi arrives from its own address and is refused (it still pairs by phrase);
#  * never anything carrying a browser's Origin / Sec-Fetch-* headers â€” a web
#    page open on this PC can reach 127.0.0.1 too, and CORS here is wide open,
#    so refusing browser-originated requests is what keeps it from reading this;
#  * only a 127.0.0.1/localhost Host header, against DNS-rebinding;
#  * only while a USB tether is actually up.
# Tradeoff worth knowing: any app on a phone that's plugged in this way can make
# the same request, so USB pairing trusts the phone's own apps for as long as the
# cable and the tunnel are there.
@app.get("/usb-pair")
async def usb_pair(request: Request):
    caller = request.client.host if request.client else ""
    hostname = request.headers.get("host", "").rsplit(":", 1)[0].strip("[]").lower()
    if (caller not in ("127.0.0.1", "::1")
            or "origin" in request.headers or "sec-fetch-site" in request.headers
            or hostname not in ("127.0.0.1", "localhost")
            or _usb_status.get("state") != "active"):
        raise HTTPException(403, "USB pairing is only available over the USB cable")
    # The LAN address is what the phone keeps as its fallback for when the
    # cable comes out; with no network at all, loopback is all there is.
    addr = pairing.get_local_ip()
    return {"host": addr["ip"] if addr["ok"] else "127.0.0.1", "port": PORT,
            "token": pairing.get_or_create_token()}

@app.get("/sw.js")
async def service_worker():
    sw = (
        "self.addEventListener('install', e => self.skipWaiting());\n"
        "self.addEventListener('activate', e => e.waitUntil(clients.claim()));\n"
        "self.addEventListener('fetch', e => e.respondWith(fetch(e.request).catch(() => new Response('', {status: 503}))));\n"
    )
    return Response(content=sw, media_type="application/javascript",
                    headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"})

@app.get("/manifest.json")
async def manifest_json():
    return JSONResponse(headers={"Cache-Control": "no-cache"}, content={
        "name": "Genius SetList Mobile",
        "short_name": "SetList",
        "description": "Control REAPER setlists from your phone",
        "start_url": "/",
        "display": "fullscreen",
        "background_color": "#0e0e10",
        "theme_color": "#0e0e10",
        "orientation": "portrait",
        "icons": [
            {"src": "/icons/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
            {"src": "/icons/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
        ]
    })

BACKEND_ICONS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "icons")

@app.get("/icons/{filename}")
async def serve_icon(filename: str):
    path = os.path.join(BACKEND_ICONS, filename)
    if os.path.exists(path):
        return FileResponse(path)
    raise HTTPException(404, "Icon not found")

API_ROUTES = {"audience", "overlay", "audience-panel", "health", "projects", "regions", "transport", "play", "seek", "stop", "pause",
              "play-selected", "results-winner", "link-current-project", "current-project-path", "recent-projects",
              "install-bridge", "tracks", "tts", "open-reaper", "setlists", "debug", "ws", "clients",
              "manifest.json", "icons", "sw.js", "midi-devices", "midi-reset", "midi",
              "instructions", "config-status", "setlist-mail", "google"}

class _HashedAssets(StaticFiles):
    """Everything under /static is named after its content (main.<hash>.js), so
    a given URL never changes and can be cached for good â€” while the HTML shell
    that points at those names must NOT be (see spa() below)."""
    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response

if os.path.isdir(STATIC_PATH):
    sa = os.path.join(STATIC_PATH, "static")
    if os.path.isdir(sa):
        app.mount("/static", _HashedAssets(directory=sa), name="static")
    @app.get("/{full_path:path}")
    async def spa(full_path: str):
        if full_path.split("/")[0] in API_ROUTES:
            raise HTTPException(404)
        idx = os.path.join(STATIC_PATH, "index.html")
        # no-cache = "ask the server every time" (the shell is ~1 KB, so that's
        # cheap). Without it a phone's WebView may keep reusing an old copy of this
        # page â€” and so the old JS bundle it names â€” long after the companion has
        # been updated.
        return FileResponse(idx, headers={"Cache-Control": "no-cache"}) if os.path.exists(idx) else {"error": "frontend not built"}

# â”€â”€ Server lifecycle â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
_server_loop: Optional[asyncio.AbstractEventLoop] = None
_server_error: Optional[Exception] = None

class _PreciseLoop(asyncio.ProactorEventLoop):
    """The server's event loop, with pauses that really last. Python on Windows counts its loop time in steps of 15.6 ms
    and runs at once any timer due within one step, so whenever anything else was going on a short sleep ended
    immediately: each connected screen kept a whole processor core busy."""
    def __init__(self):
        super().__init__()
        self._clock_resolution = 1e-6

    def time(self):
        return time.perf_counter()

def start_server():
    """Runs on a daemon thread â€” an unhandled exception here (e.g. the port
    is already held by a leftover instance) would otherwise just die silently:
    daemon threads print their traceback to stderr and vanish, and this is a
    windowed (no console) build, so stderr goes nowhere the user can see.
    Stashing the exception lets __main__ notice via wait_for_server()'s
    return value and show a real error dialog instead of a tray that looks
    fine but has no working server behind it."""
    global _server_loop, _server_error
    async def _serve():
        global _server_loop
        _server_loop = asyncio.get_running_loop()
        # log_config=None: a windowed (no-console) build has no real
        # sys.stdout/stderr for uvicorn's default logging.config.dictConfig()
        # to attach a formatter to â€” it raises "Unable to configure
        # formatter 'default'" and the whole server never starts. Skipping
        # uvicorn's own logging setup avoids that codepath entirely; nothing
        # here depends on uvicorn's console log formatting anyway.
        cfg = uvicorn.Config(app, host="0.0.0.0", port=PORT, log_level="warning", log_config=None)
        await uvicorn.Server(cfg).serve()
    try:
        with asyncio.Runner(loop_factory=_PreciseLoop) as runner:
            runner.run(_serve())
    except Exception as e:
        _server_error = e
        print(f"  Server failed to start: {e}")

def wait_for_server(port, timeout=10):
    import socket
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5): return True
        except OSError:
            time.sleep(0.15)
    return False

def start_discovery_server():
    """Answers the phone's 'who has this pairing phrase' broadcast with this
    machine's real {host, port, token} â€” the phrase is only a way to find the
    right PC on the Wi-Fi network, not the session credential itself."""
    import socket as _socket
    sock = _socket.socket(_socket.AF_INET, _socket.SOCK_DGRAM)
    sock.setsockopt(_socket.SOL_SOCKET, _socket.SO_REUSEADDR, 1)
    try:
        sock.bind(("0.0.0.0", pairing.DISCOVERY_PORT))
    except OSError as e:
        print(f"  Warning: pairing-phrase discovery disabled â€” {e}")
        return
    while True:
        try:
            data, addr = sock.recvfrom(1024)
            req = json.loads(data.decode("utf-8"))
            phrase = (req.get("discover") or "").strip().lower()
            if phrase and phrase == pairing.get_or_create_phrase().strip().lower():
                ip = pairing.get_local_ip()
                if not ip["ok"]:
                    continue
                reply = json.dumps({"host": ip["ip"], "port": PORT, "token": pairing.get_or_create_token()})
                sock.sendto(reply.encode("utf-8"), addr)
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            continue

# â”€â”€ Update check â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
_latest_update: Optional[dict] = None  # {"version": str, "url": str} once a newer release is found

def _version_tuple(v: str):
    parts = []
    for p in v.strip().lstrip("v").split("."):
        digits = "".join(c for c in p if c.isdigit())
        parts.append(int(digits) if digits else 0)
    return tuple(parts)

def _check_for_update_once() -> bool:
    """One GitHub Releases API hit, no auth needed (public repo). Returns
    whether the check itself succeeded â€” distinct from whether an update was
    found â€” so a manual "Check for Updates" click can tell the user "you're
    up to date" apart from "couldn't reach GitHub"."""
    global _latest_update
    try:
        import urllib.request
        req = urllib.request.Request(
            f"https://api.github.com/repos/{UPDATE_REPO}/releases/latest",
            headers={"Accept": "application/vnd.github+json", "User-Agent": "GeniusSetListMobile"},
        )
        with urllib.request.urlopen(req, timeout=6) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        latest = (data.get("tag_name") or "").strip()
        if latest and _version_tuple(latest) > _version_tuple(APP_VERSION):
            # the installer attached to the release, so the app can fetch and run it itself
            asset = next((a for a in data.get("assets") or [] if str(a.get("name", "")).lower().endswith("-setup.exe")), None) or {}
            _latest_update = {"version": latest, "url": data.get("html_url") or f"https://github.com/{UPDATE_REPO}/releases/latest",
                              "asset_url": asset.get("browser_download_url") or "", "size": int(asset.get("size") or 0),
                              "sha256": str(asset.get("digest") or "").removeprefix("sha256:").lower()}
        else:
            _latest_update = None
        return True
    except Exception:
        return False  # _latest_update stays whatever it was â€” a transient failure shouldn't clear a real result

def update_check_loop():
    """Runs for the life of the app: checks immediately at startup, then every
    few hours â€” "when it has an internet connection" isn't an event this app
    can observe directly on Windows without extra dependencies, so periodic
    retry stands in for it (a failed check is silent and just tries again)."""
    while True:
        _check_for_update_once()
        time.sleep(6 * 3600)

def install_update_for_tray(progress=None) -> dict:
    """Downloads the installer of the newest release and runs it (it stops this app, replaces it and starts the new one).
    progress(done_bytes, total_bytes) is called while downloading. Returns {"ok": bool, "error": str}."""
    import hashlib, tempfile, urllib.request
    upd = _latest_update
    if not upd or not upd.get("asset_url"):
        return {"ok": False, "error": "There is no update to install (or the release has no installer)."}
    try:
        folder = tempfile.mkdtemp(prefix="geniussetlist-update-")
        path = os.path.join(folder, "GeniusSetListMobile-Setup.exe")
        req = urllib.request.Request(upd["asset_url"], headers={"User-Agent": "GeniusSetListMobile"})
        digest = hashlib.sha256()
        done = 0
        with urllib.request.urlopen(req, timeout=30) as resp, open(path, "wb") as out:
            total = int(resp.headers.get("Content-Length") or upd.get("size") or 0)
            while True:
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                out.write(chunk); digest.update(chunk); done += len(chunk)
                if progress:
                    progress(done, total)
        if upd.get("size") and done != upd["size"]:
            return {"ok": False, "error": "The download was cut short. Try again."}
        if upd.get("sha256") and digest.hexdigest() != upd["sha256"]:
            return {"ok": False, "error": "The download didn't match the release (checksum). Try again."}
        with open(path, "rb") as f:
            if f.read(2) != b"MZ":
                return {"ok": False, "error": "The download isn't a Windows program."}
        # detached, so it carries on when the installer stops this app
        flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        subprocess.Popen([path, "--silent"], cwd=folder, creationflags=flags, close_fds=True)
        return {"ok": True, "error": ""}
    except Exception as e:
        return {"ok": False, "error": f"Couldn't download the update: {e}"}

def get_update_for_tray() -> dict:
    return {"current_version": APP_VERSION, "update": _latest_update}

def check_for_update_now_for_tray() -> dict:
    """The tray's manual "Check for Updates" button â€” same lookup as the
    background loop, just synchronous and on demand."""
    ok = _check_for_update_once()
    result = get_update_for_tray()
    result["checked_ok"] = ok
    return result

# â”€â”€ USB tethering (adb reverse) â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
# Fully automatic â€” no button, no setup. Whenever an Android phone with USB
# debugging enabled is plugged in, this keeps `adb reverse tcp:PORT tcp:PORT`
# alive so the phone's own 127.0.0.1:PORT forwards over the USB cable to this
# machine. The Android app (MainActivity.kt) tries 127.0.0.1 first on every
# launch and falls back to the saved Wi-Fi host if nothing answers there, so
# the whole "use USB if available" behavior needs nothing from the user here
# beyond accepting the one-time "Allow USB debugging?" prompt on the phone.
# A machine with no Android SDK still works: Google's adb ships inside the exe
# (see companion.spec) and is used when no system adb is found.
#
# _usb_status is what the tray shows. It always says WHY USB isn't working
# (no adb / no device / prompt not accepted yet / ...) because a silent
# "nothing happens" is indistinguishable from a bad cable or a missing driver.
_usb_status = {"state": "starting", "message": ""}

# adb.exe plus the two DLLs it loads at runtime to talk to Android devices
# over USB on Windows, and Google's license notice that goes with the binary.
_ADB_FILES = ("adb.exe", "AdbWinApi.dll", "AdbWinUsbApi.dll", "libwinpthread-1.dll", "NOTICE.txt")

def _bundled_adb() -> Optional[str]:
    """adb shipped inside the exe, for machines with no Android SDK. Runs from
    a persistent per-user folder rather than the PyInstaller temp dir: adb
    leaves its server daemon running after this app exits, and a daemon whose
    exe sits in the temp dir would stop PyInstaller deleting that dir at exit
    (and be at a new path every launch). Files are copied only when missing or
    a different size â€” an adb.exe still held open by a daemon from an earlier
    launch just keeps being used as-is."""
    import shutil
    src = _bundled("adb")
    if not os.path.isfile(os.path.join(src, "adb.exe")):
        return None
    dest = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "GeniusSetListMobile", "adb")
    try:
        os.makedirs(dest, exist_ok=True)
    except OSError:
        return None
    for name in _ADB_FILES:
        s, d = os.path.join(src, name), os.path.join(dest, name)
        try:
            if os.path.isfile(s) and (not os.path.isfile(d) or os.path.getsize(d) != os.path.getsize(s)):
                shutil.copy2(s, d)
        except OSError:
            pass
    adb = os.path.join(dest, "adb.exe")
    return adb if os.path.isfile(adb) else None

def _find_adb() -> Optional[str]:
    """A system adb first (PATH, then common Android SDK locations) so this app
    never fights an existing adb server of a different version â€” adb kills and
    restarts any server whose version doesn't match the client's. Falls back
    to the copy bundled in the exe; None means adb is genuinely unavailable."""
    import shutil
    found = shutil.which("adb")
    if found:
        return found
    local = os.environ.get("LOCALAPPDATA", "")
    user = os.environ.get("USERPROFILE", "")
    candidates = [
        os.path.join(local, "Android", "Sdk", "platform-tools", "adb.exe"),
        os.path.join(user, "AppData", "Local", "Android", "Sdk", "platform-tools", "adb.exe"),
        r"C:\platform-tools\adb.exe",
        r"C:\Android\platform-tools\adb.exe",
        os.path.join(user, "platform-tools", "adb.exe"),
    ]
    for c in candidates:
        if os.path.isfile(c):
            return c
    return _bundled_adb()

_adb_server_started_for = None

# The frozen exe has no console, so every console child (adb, netsh) would
# otherwise get its own flashing terminal window.
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

def _ensure_adb_server(adb: str):
    """Starting the adb server for the first time via a captured-output call
    like `adb devices` can hang subprocess.run() indefinitely on Windows â€”
    adb spawns its server as a detached grandchild that can end up holding
    the parent call's stdout pipe open forever, so the timeout never fires
    (reproduced: a captured `adb devices` left an orphaned adb.exe running
    and never returned even past its own timeout). Starting the server on
    its own first, fully detached and with output thrown away rather than
    piped, avoids creating that stuck pipe in the first place; every call
    after this one is a fast clientâ†’already-running-server round trip."""
    global _adb_server_started_for
    if _adb_server_started_for == adb:
        return
    try:
        creationflags = _NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        subprocess.Popen([adb, "start-server"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                          stdin=subprocess.DEVNULL, creationflags=creationflags)
        time.sleep(1)  # give the server a moment to actually come up
    except Exception:
        pass
    _adb_server_started_for = adb

def _adb_devices(adb: str) -> list:
    """[(serial, state), ...] from `adb devices`. state is 'device' (ready),
    'unauthorized' (the "Allow USB debugging?" prompt on the phone hasn't been
    accepted) or 'offline'. Keyed off the tab separator so the daemon-startup
    chatter adb sometimes prints first can't be mistaken for a device."""
    r = subprocess.run([adb, "devices"], capture_output=True, text=True, timeout=5,
                       creationflags=_NO_WINDOW)
    return [tuple(line.strip().split("\t")[:2]) for line in r.stdout.splitlines() if "\t" in line]

def usb_tether_loop():
    """Runs for the life of the app, re-checking every few seconds so a cable
    plugged in later (or adb appearing later) is picked up without a restart.
    Tunnels each ready device separately with `-s`: a bare `adb reverse` fails
    with "more than one device" the moment a phone AND a tablet are both
    plugged in, which would leave neither one working."""
    global _usb_status
    while True:
        try:
            adb = _find_adb()
            if adb is None:
                _usb_status = {"state": "no_adb", "message": "USB: adb isn't available on this PC"}
            else:
                _ensure_adb_server(adb)
                devices = _adb_devices(adb)
                ready = [serial for serial, state in devices if state == "device"]
                tunneled, last_error = 0, ""
                for serial in ready:
                    r = subprocess.run([adb, "-s", serial, "reverse", f"tcp:{PORT}", f"tcp:{PORT}"],
                                        capture_output=True, text=True, timeout=5,
                                        creationflags=_NO_WINDOW)
                    if r.returncode == 0:
                        tunneled += 1
                    else:
                        last_error = (r.stderr or r.stdout).strip()
                if tunneled:
                    _usb_status = {"state": "active", "message":
                                   f"âš¡ USB tether active â€” {tunneled} device{'s' if tunneled != 1 else ''} connected over the cable"}
                elif ready:
                    _usb_status = {"state": "error", "message":
                                   f"USB: couldn't set up the tunnel ({last_error or 'unknown error'})"}
                elif any(state == "unauthorized" for _, state in devices):
                    _usb_status = {"state": "unauthorized", "message":
                                   "USB: device found â€” tap \"Allow USB debugging\" on its screen"}
                elif devices:
                    _usb_status = {"state": "offline", "message":
                                   "USB: device is offline â€” unplug and replug the cable"}
                else:
                    _usb_status = {"state": "no_device", "message":
                                   "USB: no phone or tablet detected (cable, USB debugging, or driver)"}
        except Exception as e:
            _usb_status = {"state": "error", "message": f"USB: adb check failed ({e})"}
        time.sleep(5)

def get_usb_status_for_tray() -> dict:
    return dict(_usb_status)

# â”€â”€ "Is the setlist's project actually open in REAPER?" â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
# The app used to open the setlist's project in REAPER by itself (on load, on
# connect, on switching setlists). Now it only TELLS the person at the PC: a
# tray notification naming what to open, plus a standing line in the tray
# window in case the toast is missed or suppressed (Focus Assist, etc.).
PROJECT_WATCH_INTERVAL = 2      # seconds between checks
PROJECT_MISMATCH_GRACE = 6      # must stay wrong this long before notifying â€”
                                # REAPER's bridge comes up before its project
                                # finishes loading, and switching projects
                                # passes through briefly-wrong states

def _norm_path(p: str) -> str:
    """Comparable form of a Windows path: slashes, case and '..' normalized â€”
    the setlist's stored path and REAPER's reported one needn't match
    character for character to be the same file."""
    return os.path.normcase(os.path.normpath(p.strip())) if p and p.strip() else ""

def _active_setlist() -> Optional[dict]:
    """The setlist the show is using, as best the server can tell. It has no
    UI state of its own (what's open lives in each device's app), so this is
    the one most recently created or loaded: loading stamps lastUsed, a new
    one has createdAt â€” the same recency the app itself opens on at startup."""
    try:
        with open(get_setlists_path(), "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return None
    lists = [s for s in data if isinstance(s, dict)] if isinstance(data, list) else []
    return max(lists, key=lambda s: max(s.get("lastUsed") or 0, s.get("createdAt") or 0), default=None)

def get_project_mismatch() -> Optional[dict]:
    """None when the right project is open â€” or when there's nothing to
    compare: REAPER isn't connected (then there's no 'current project' to
    check; the tray already says so), or the setlist isn't linked to a
    project. Otherwise what's wanted vs. what's open."""
    if not bridge_connected():
        return None
    setlist = _active_setlist()
    wanted = ((setlist or {}).get("rppPath") or "").strip()
    if not wanted:
        return None
    current = (read_bridge_state().get("proj_path") or "").strip()
    if _norm_path(current) == _norm_path(wanted):
        return None
    setlist_name = setlist.get("name") or "Untitled setlist"
    wanted_name = os.path.basename(wanted)
    current_name = os.path.basename(current) if current else ""
    return {
        "setlist_id": setlist.get("id"),
        "setlist_name": setlist_name,
        "wanted_path": wanted,
        "wanted_name": wanted_name,
        "current_path": current,
        "current_name": current_name,
        # One sentence shared by the notification and the tray window.
        "message": (f'Setlist "{setlist_name}" is linked to {wanted_name}, but REAPER has '
                    f'{current_name or "no saved project"} open.'),
    }

def project_watch_loop(notify):
    """Runs for the life of the app; notify(title, message) shows the tray
    toast. Notifies once per distinct wrong-project situation (a different
    setlist, or a different project open, counts as new) and again if it
    gets fixed and then goes wrong later â€” not every few seconds."""
    notified_key = pending_key = None
    pending_since = 0.0
    while True:
        try:
            m = get_project_mismatch()
            if m is None:
                notified_key = pending_key = None
            else:
                key = (m["setlist_id"], _norm_path(m["wanted_path"]), _norm_path(m["current_path"]))
                if key != pending_key:
                    pending_key, pending_since = key, time.time()
                elif key != notified_key and time.time() - pending_since >= PROJECT_MISMATCH_GRACE:
                    notify("Mismatched project in REAPER", m["message"])
                    notified_key = key
        except Exception:
            pass  # a bad read this round just means checking again next round
        time.sleep(PROJECT_WATCH_INTERVAL)

def get_sheet_folder_for_tray() -> str:
    return pairing.get_sheet_folder()

def set_sheet_folder_for_tray(path: str):
    """Only a folder that exists is kept; "" clears the setting."""
    pairing.set_sheet_folder(path if path and os.path.isdir(path) else "")

def get_status_for_tray() -> dict:
    connected = bridge_connected()
    state = read_bridge_state() if connected else {}
    return {"reaper_connected": connected, "current_project": state.get("proj_name") or state.get("proj_path"),
            "project_mismatch": get_project_mismatch() if connected else None}

def get_network_error_for_tray() -> str:
    """"" when this PC has a LAN address; otherwise why a phone can't find it."""
    addr = pairing.get_local_ip()
    return "" if addr["ok"] else addr["error"]

def get_local_url_for_tray() -> str:
    """The tray's "Plan B" link: opens this same app directly on this PC via
    localhost, bypassing Wi-Fi/LAN entirely â€” a fallback control surface for
    when the phone can't reach the companion over the network."""
    return f"http://127.0.0.1:{PORT}/?token={pairing.get_or_create_token()}"

def get_clients_for_tray() -> list:
    """Every device that's ever connected (named, persistent history), not
    just who's online right now â€” so the tray can assign admin to a device
    that happens to be offline at the moment. Any number can be admin.

    One row per real device: ids that share a name (the same phone over Wi-Fi
    and over USB, say) are listed once, online if ANY of them is connected â€”
    see pairing.get_device_groups()."""
    admin_ids = pairing.get_admin_device_ids()
    online_ids = {c["device_id"] for c in manager.connections if c["device_id"]}
    result = [{
        "device_id": group["device_id"],
        "label": group["label"],
        "is_admin": any(i in admin_ids for i in group["ids"]),
        "can_control": any(i in admin_ids or pairing.can_control_playback(i) for i in group["ids"]),
        "online": any(i in online_ids for i in group["ids"]),
        "last_seen": group["last_seen"],
    } for group in pairing.get_device_groups()]
    result.sort(key=lambda d: (not d["online"], -d["last_seen"]))
    return result

def set_admin_for_tray(device_id: str, is_admin: bool):
    """Called from the tray's admin checkboxes. Persists the choice and
    pushes it live to every connected device (no reconnect needed)."""
    pairing.set_device_admin(device_id, is_admin)
    if _server_loop is not None:
        asyncio.run_coroutine_threadsafe(manager.broadcast_roles(), _server_loop)

def set_transport_control_for_tray(device_id: str, can_control: bool):
    """Called from the tray's Play/Stop checkboxes. Persists the choice and
    pushes it live (no reconnect needed)."""
    pairing.set_can_control_playback(device_id, can_control)
    if _server_loop is not None:
        asyncio.run_coroutine_threadsafe(manager.broadcast_roles(), _server_loop)

def remove_device_for_tray(device_id: str):
    """Called from the tray's device-list remove button â€” just tidies the
    history list; doesn't kick an already-connected session."""
    pairing.remove_device(device_id)

def get_phrase_for_tray() -> str:
    return pairing.get_or_create_phrase()

def set_phrase_for_tray(phrase: str) -> str:
    return pairing.set_phrase(phrase)

def ensure_autostart():
    """Create a Startup-folder shortcut so the companion launches at login â€” no admin
    elevation needed, unlike the old exe's scheduled-task approach. Safe to call on every
    launch. An existing shortcut is left alone, with one exception: the installed exe
    repoints it when it targets something else (typically a dev checkout's python.exe +
    main.py left by running from source, which the installed app would otherwise never
    correct, so the app wouldn't really start at login)."""
    try:
        import win32com.client
        startup_dir = os.path.join(os.environ["APPDATA"], "Microsoft", "Windows", "Start Menu", "Programs", "Startup")
        shortcut_path = os.path.join(startup_dir, "Genius SetList Mobile.lnk")
        frozen = getattr(sys, "frozen", False)
        shell = win32com.client.Dispatch("WScript.Shell")
        if os.path.exists(shortcut_path):
            if not frozen:
                return
            cur = shell.CreateShortCut(shortcut_path)
            if os.path.normcase(cur.TargetPath) == os.path.normcase(sys.executable) and not cur.Arguments:
                return
            print(f"  Auto-start shortcut pointed at {cur.TargetPath} {cur.Arguments} â€” repointing it here")
        target = sys.executable
        args = "" if frozen else f'"{os.path.abspath(__file__)}"'
        workdir = os.path.dirname(os.path.abspath(sys.executable if frozen else __file__))
        shortcut = shell.CreateShortCut(shortcut_path)
        shortcut.TargetPath = target
        shortcut.Arguments = args
        shortcut.WorkingDirectory = workdir
        icon = _bundled("icon.ico")
        if os.path.exists(icon):
            shortcut.IconLocation = icon
        shortcut.Save()
        print(f"  Auto-start shortcut created: {shortcut_path}")
    except Exception as e:
        print(f"  Warning: could not set up auto-start: {e}")

# REAPER runs Scripts/__startup.lua every time it starts, so a few lines there start the
# bridge with REAPER (instead of Actions > Run ReaScript by hand each session). Only the
# marked block is ours â€” anything else already in the file is left untouched. The bridge's
# own heartbeat guard makes a second start (say, the registered action as well) a no-op.
_BRIDGE_STARTUP_BEGIN = "-- >>> Genius SetList Mobile (managed by the companion app) >>>"
_BRIDGE_STARTUP_END = "-- <<< Genius SetList Mobile <<<"
_BRIDGE_STARTUP_BLOCK = (
    f"{_BRIDGE_STARTUP_BEGIN}\n"
    "-- Starts the Genius SetList bridge whenever REAPER starts. Delete this block to stop that.\n"
    "do\n"
    "  local bridge = reaper.GetResourcePath() .. \"/Scripts/genius_bridge.lua\"\n"
    "  if reaper.file_exists(bridge) then dofile(bridge) end\n"
    "end\n"
    f"{_BRIDGE_STARTUP_END}\n"
)

def ensure_bridge_autostart() -> str:
    """Make REAPER start the bridge on launch. Returns a short log line."""
    path = os.path.join(REAPER_RESOURCE, "Scripts", "__startup.lua")
    try:
        existing = ""
        if os.path.exists(path):
            with open(path, encoding="utf-8", errors="replace", newline="") as f:
                existing = f.read()
            if _BRIDGE_STARTUP_BEGIN in existing:
                return "REAPER start-up script already starts the bridge"
        os.makedirs(os.path.dirname(path), exist_ok=True)
        lead = "" if not existing else ("" if existing.endswith("\n") else "\n") + "\n"
        with open(path, "a", encoding="utf-8", newline="") as f:
            f.write(lead + _BRIDGE_STARTUP_BLOCK)
        return f"Added the bridge to REAPER's start-up script: {path}"
    except OSError as e:
        return f"Could not set up REAPER start-up for the bridge: {e}"

FIREWALL_RULE_NAME = "Genius SetList Mobile"
FIREWALL_RULE_NAME_DISCOVERY = "Genius SetList Mobile (pairing discovery)"

def _firewall_rule_exists() -> bool:
    try:
        r = subprocess.run(
            ["netsh", "advfirewall", "firewall", "show", "rule", f"name={FIREWALL_RULE_NAME}"],
            capture_output=True, text=True, timeout=5, creationflags=_NO_WINDOW,
        )
        return "No rules match" not in r.stdout
    except Exception:
        return True  # can't tell â€” fail open rather than nag with a UAC prompt every launch

def _create_firewall_rules() -> bool:
    """Adds inbound allow rules for the API port (TCP) and the pairing-phrase
    discovery port (UDP). Must run elevated: netsh silently no-ops without
    admin rights rather than raising, so callers should check afterward via
    _firewall_rule_exists() rather than trust the return value alone."""
    exe = sys.executable
    try:
        subprocess.run(["netsh", "advfirewall", "firewall", "add", "rule",
                        f"name={FIREWALL_RULE_NAME}", "dir=in", "action=allow",
                        f"program={exe}", "enable=yes", "profile=any"], timeout=10, check=True)
        subprocess.run(["netsh", "advfirewall", "firewall", "add", "rule",
                        f"name={FIREWALL_RULE_NAME_DISCOVERY}", "dir=in", "action=allow",
                        "protocol=UDP", f"localport={pairing.DISCOVERY_PORT}",
                        "enable=yes", "profile=any"], timeout=10, check=True)
        return True
    except Exception as e:
        print(f"  Firewall rule creation failed: {e}")
        return False

def request_firewall_access():
    """A fresh install (any machine) shouldn't need the phone to fail to
    connect before anyone realizes it's blocked â€” so ask Windows to let this
    exe through, once, right at startup. Creating the rule needs admin
    rights this normal-user process doesn't have; rather than elevate the
    WHOLE app (which would mean a UAC prompt on every single launch, tray
    app or not), this re-invokes ONLY a narrow "--create-firewall-rule" mode
    of itself via os.startfile's "runas" operation â€” one UAC prompt, a few
    seconds, then that helper exits and this process continues unelevated
    exactly as before. Declining the prompt just means asking again next
    launch, same as today's silent block.

    Uses os.startfile() rather than raw ShellExecuteW via ctypes: the latter
    hung indefinitely in testing â€” the "runas" verb goes through COM to talk
    to the elevation UI, and a calling thread with no message loop can block
    waiting for that COM call to unblock. os.startfile's C implementation
    doesn't have that problem. Still run from a background thread (see
    caller) as a second line of defense in case of some other UAC hang."""
    if not getattr(sys, "frozen", False):
        return  # dev-mode `python main.py` already inherits python.exe's own firewall trust
    if _firewall_rule_exists():
        return
    try:
        os.startfile(sys.executable, "runas", arguments="--create-firewall-rule")
    except Exception as e:
        print(f"  Warning: could not request firewall access: {e}")

if __name__ == "__main__":
    if "--create-firewall-rule" in sys.argv:
        # The elevated helper re-invocation described above â€” do the one
        # privileged thing and exit immediately, no server, no tray icon.
        _create_firewall_rules()
        sys.exit(0)

    print(f"\n{'='*55}")
    print(f"  Genius SetList Mobile â€” companion, port {PORT}")
    print(f"  Interface: Lua file bridge")
    print(f"  Resource path: {REAPER_RESOURCE}")
    print(f"{'='*55}\n")

    ensure_autostart()
    # On a real machine ShellExecuteW's "runas" should return immediately
    # after handing off to the elevation UI â€” but that UAC/secure-desktop
    # handoff turned out to hang indefinitely in this dev sandbox, and
    # blocking main() on it would mean a bad interaction on someone's actual
    # machine takes the whole app down with it, not just the one-time
    # firewall step. A daemon thread means the worst case is "the rule never
    # gets created," never "the app never starts."
    threading.Thread(target=request_firewall_access, daemon=True).start()
    threading.Thread(target=update_check_loop, daemon=True).start()
    threading.Thread(target=_bridge_monitor, daemon=True).start()
    announcer.start_prewarm(_region_names)
    threading.Thread(target=_video_window_loop, daemon=True).start()
    threading.Thread(target=usb_tether_loop, daemon=True).start()

    _bi = install_bridge()
    for _line in _bi.get("log", []):
        print(f"  [bridge] {_line}")
    print(f"  [bridge] {ensure_bridge_autostart()}")

    threading.Thread(target=start_server, daemon=True).start()
    if not wait_for_server(PORT):
        # Continuing here would show a tray icon that looks fine but has no
        # working server behind it â€” every request (including "Launch Local
        # App") would just fail to connect with no clue why.
        detail = str(_server_error) if _server_error else "Timed out waiting for the local server to start."
        # Only the port-already-taken case is actually "another copy is
        # running" â€” anything else (a startup exception in the server
        # itself, like a bad logging/config setup) needs different guidance,
        # so don't guess a cause the error text doesn't support.
        if "address" in detail.lower() or "10048" in detail or "in use" in detail.lower():
            hint = "This usually means another copy is already running â€” check your\nsystem tray (click the ^ arrow to see hidden icons) before\nlaunching this again."
        else:
            hint = "This looks like a startup error rather than a conflicting instance.\nTry reinstalling the latest version; if it keeps happening, save this\nexact message to report it."
        msg = f"Genius SetList Mobile couldn't start its local server.\n\n{detail}\n\n{hint}"
        print(f"  FATAL: {msg}")
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(0, msg, "Genius SetList Mobile", 0x10)  # MB_ICONERROR
        except Exception:
            pass
        sys.exit(1)
    threading.Thread(target=start_discovery_server, daemon=True).start()
    print(f"  Server ready on 0.0.0.0:{PORT} â€” starting tray icon\n")

    from tray import TrayApp

    def _on_quit():
        os._exit(0)

    tray_app = TrayApp(
        get_status_fn=get_status_for_tray,
        get_clients_fn=get_clients_for_tray,
        get_network_error_fn=get_network_error_for_tray,
        get_local_url_fn=get_local_url_for_tray,
        get_update_fn=get_update_for_tray,
        check_update_fn=check_for_update_now_for_tray,
        install_update_fn=install_update_for_tray,
        get_usb_fn=get_usb_status_for_tray,
        get_sheet_folder_fn=get_sheet_folder_for_tray,
        set_sheet_folder_fn=set_sheet_folder_for_tray,
        get_phrase_fn=get_phrase_for_tray,
        set_phrase_fn=set_phrase_for_tray,
        set_admin_fn=set_admin_for_tray,
        set_transport_control_fn=set_transport_control_for_tray,
        remove_device_fn=remove_device_for_tray,
        on_quit=_on_quit,
    )
    threading.Thread(target=project_watch_loop, args=(tray_app.notify,), daemon=True).start()
    tray_app.run()
