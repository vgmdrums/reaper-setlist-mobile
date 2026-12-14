"""
Audience interaction ("Lame Genie Live").

The audience uses a public web page (GitHub Pages) that writes chat, emojis and photos into a Supabase database.
This module reads them back with the band's admin key and serves them to a see-through page on this PC only
(http://127.0.0.1:<port>/overlay), added in OBS as a Browser Source over the REAPER video window. It also serves
the control page (/audience-panel): open/close the show, hide the screen, remove or block, and first-time setup.
"""
import base64, hashlib, io, json, os, secrets, sys, threading, time, urllib.error, urllib.request
from collections import OrderedDict, deque
from typing import List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, PlainTextResponse, Response
from pydantic import BaseModel

import pairing
import video_window

DEFAULT_JOIN_URL = "https://kyleonkit.github.io/lamegenie/"
UI_DIR = os.path.join(getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__))), "audience_ui")
LOOPBACK = ("127.0.0.1", "::1", "localhost")
FRESH_SECONDS = 30          # older than this when it first arrives (e.g. the app just started): don't put it on screen


def _config_path() -> str:
    return os.path.join(os.path.dirname(pairing.CONFIG_FILE), "audience.json")


class Audience:
    def __init__(self):
        self.lock = threading.RLock()
        self._cfg = None
        self.status, self.message = "setup", "Not set up yet"
        self.server = {"open": False, "chat_on": True, "photos_on": True, "emojis_on": True, "words": [], "blocked": 0}
        self.items = OrderedDict()          # id -> chat / photo / emoji row (newest last), for the control page
        self.photos = OrderedDict()         # id -> JPEG bytes
        self.events = deque(maxlen=400)     # what the overlay hasn't necessarily seen yet
        self.seq = int(time.time() * 1000)  # keeps growing across restarts, so an open overlay just carries on
        self.removed = set()                # taken off the screen here: never show again, even if the database missed it
        self.last_id = -1
        self.wake = threading.Event()

    # ── settings on this PC ──────────────────────────────────────────────────
    @property
    def cfg(self) -> dict:
        with self.lock:
            if self._cfg is None:
                try:
                    with open(_config_path(), encoding="utf-8") as f:
                        stored = json.load(f)
                except (OSError, ValueError):
                    stored = {}
                screen = {"hidden": False, "chat": True, "photos": True, "emojis": True, "qr": True, "qr_pos": "br"}
                screen.update(stored.get("screen") or {})
                self._cfg = {"url": stored.get("url", ""), "key": stored.get("key", ""),
                             "admin_key": stored.get("admin_key") or secrets.token_urlsafe(24),
                             "join_url": stored.get("join_url") or DEFAULT_JOIN_URL, "screen": screen,
                             "video_behind": bool(stored.get("video_behind"))}
                if not stored.get("admin_key"):
                    self.save()
            return self._cfg

    def save(self):
        with self.lock:
            tmp = _config_path() + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self._cfg, f, indent=2)
            os.replace(tmp, _config_path())

    def configured(self) -> bool:
        return bool(self.cfg["url"] and self.cfg["key"])

    # ── the database ─────────────────────────────────────────────────────────
    def rpc(self, fn: str, args: dict):
        req = urllib.request.Request(
            f"{self.cfg['url']}/rest/v1/rpc/{fn}", data=json.dumps(args).encode(), method="POST",
            headers={"apikey": self.cfg["key"], "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                body = r.read()
        except urllib.error.HTTPError as e:
            try:
                msg = json.loads(e.read()).get("message") or str(e)
            except (ValueError, AttributeError):
                msg = str(e)
            raise RuntimeError(msg) from None
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise RuntimeError(f"can't reach the database ({getattr(e, 'reason', e)})") from None
        return json.loads(body) if body.strip() else None

    def admin(self, fn: str, **args):
        """A band-only call, with errors turned into something the control page can show."""
        if not self.configured():
            raise HTTPException(400, "Set up the database first (on the PC).")
        try:
            return self.rpc(fn, {"p_key": self.cfg["admin_key"], **args})
        except RuntimeError as e:
            raise HTTPException(502, self.explain(str(e)))

    @staticmethod
    def explain(msg: str) -> str:
        if "Could not find the function" in msg or "does not exist" in msg or "schema cache" in msg:
            return "The database isn't set up: run the setup SQL in Supabase."
        if "not allowed" in msg:
            return "The database has a different admin key: copy the setup SQL again and run it in Supabase."
        if "Invalid API key" in msg or "No API key" in msg:
            return "Supabase rejected the key: paste the publishable (anon) key."
        return msg

    # ── what goes to the screen ──────────────────────────────────────────────
    def emit(self, event: dict):
        with self.lock:
            self.seq += 1
            self.events.append({**event, "seq": self.seq})

    def take(self, row: dict, show: bool):
        """Keep one new database row, and put it on screen if it's fresh."""
        item = {"id": row["id"], "kind": row["kind"], "name": row["name"], "device": row["device"],
                "n": row.get("n", 1), "at": time.time() - row.get("age", 0)}
        if row["kind"] == "photo":
            try:
                self.photos[row["id"]] = base64.b64decode(row["body"], validate=True)
            except ValueError:
                return
        else:
            item["text"] = row["body"]
        self.items[row["id"]] = item
        while len(self.items) > 150:
            old, _ = self.items.popitem(last=False)
            self.photos.pop(old, None)
        if not show or row.get("age", 0) > FRESH_SECONDS:
            return
        if row["kind"] == "chat":
            self.emit({"type": "chat", "id": row["id"], "name": row["name"], "text": row["body"]})
        elif row["kind"] == "emoji":
            self.emit({"type": "emoji", "id": row["id"], "name": row["name"], "emoji": row["body"], "n": row.get("n", 1)})
        else:
            self.emit({"type": "photo", "id": row["id"], "name": row["name"]})

    def forget(self, ids: List[int]):
        with self.lock:
            for i in ids:
                self.removed.add(i)
                self.items.pop(i, None)
                self.photos.pop(i, None)
                self.emit({"type": "remove", "id": i})

    def poll_once(self):
        first = self.last_id < 0
        after = -1 if first else max(0, self.last_id - 20)    # a little overlap: ids can commit out of order
        with self.lock:
            have = [i for i in (*self.items, *self.removed) if i > after]
        url = self.cfg["url"]
        data = self.rpc("lg_mod_feed", {"p_key": self.cfg["admin_key"], "p_after": after, "p_have": have})
        with self.lock:
            if url != self.cfg["url"]:
                return                                        # the database was changed while we were asking
            self.server = {k: data.get(k) for k in ("open", "chat_on", "photos_on", "emojis_on", "words", "blocked")}
            top = self.last_id
            for row in data.get("items") or []:
                top = max(top, row["id"])
                if row["id"] not in self.items and row["id"] not in self.removed:
                    self.take(row, show=not first)
            self.last_id = max(top, 0)
            self.status, self.message = "ok", "Connected"

    def poll_forever(self):
        while True:
            delay = 2.0
            try:
                if self.configured():
                    self.poll_once()
                    delay = 1.0 if self.server.get("open") else 4.0
                else:
                    self.status, self.message = "setup", "Not set up yet"
            except RuntimeError as e:
                self.status, self.message = "error", self.explain(str(e))
                delay = 4.0
            except Exception as e:                            # never let the reader thread die mid-show
                self.status, self.message = "error", f"unexpected: {e}"
                delay = 4.0
            self.wake.wait(delay)
            self.wake.clear()

    def reset(self):
        with self.lock:
            self.items.clear(); self.photos.clear(); self.removed.clear()
            self.last_id = -1
            self.emit({"type": "clear"})
        self.wake.set()


hub = Audience()


# ── who may call what ────────────────────────────────────────────────────────
def is_local(request: Request) -> bool:
    """This PC itself (OBS, or a browser opened on it) and not some website running in that browser:
    the app allows any origin (CORS), so the browser's own headers are what tell them apart."""
    caller = request.client.host if request.client else ""
    host = request.headers.get("host", "")
    hostname = host.rsplit(":", 1)[0].strip("[]").lower()
    origin = request.headers.get("origin")
    return (caller in LOOPBACK and hostname in LOOPBACK
            and request.headers.get("sec-fetch-site") in (None, "same-origin", "none")
            and (origin is None or origin == f"http://{host}"))


def require_local(request: Request):
    if not is_local(request):
        raise HTTPException(403, "Only available on the PC itself")


class ShowChange(BaseModel):
    open: Optional[bool] = None
    chat_on: Optional[bool] = None
    photos_on: Optional[bool] = None
    emojis_on: Optional[bool] = None
    words: Optional[List[str]] = None


class ScreenChange(BaseModel):
    hidden: Optional[bool] = None
    chat: Optional[bool] = None
    photos: Optional[bool] = None
    emojis: Optional[bool] = None
    qr: Optional[bool] = None
    qr_pos: Optional[Literal["tl", "tr", "bl", "br"]] = None


class VideoChange(BaseModel):
    behind: bool


class Setup(BaseModel):
    url: str
    key: str
    join_url: str = DEFAULT_JOIN_URL


def _ui(name: str):
    return FileResponse(os.path.join(UI_DIR, name), headers={"Cache-Control": "no-cache"})


def register(app, valid_token):
    """Adds the overlay, the control page and their API to the app, and starts reading the database."""

    def require_control(request: Request):
        """The PC itself, or a paired device that is an admin."""
        if is_local(request):
            return
        auth = request.headers.get("authorization", "")
        if not (auth.lower().startswith("bearer ") and valid_token(auth[7:])):
            raise HTTPException(401, "Invalid or missing pairing token")
        if request.headers.get("x-device-id") not in pairing.get_admin_device_ids():
            raise HTTPException(403, "Only an admin device can run the audience screen")

    # changes when an update brings a new overlay page, so the one already open in OBS reloads itself
    with open(os.path.join(UI_DIR, "overlay.html"), "rb") as f:
        page_stamp = hashlib.sha256(f.read()).hexdigest()[:12]

    local = APIRouter(dependencies=[Depends(require_local)])
    control = APIRouter(prefix="/audience", dependencies=[Depends(require_control)])

    # the OBS browser source
    @local.get("/overlay")
    def overlay_page():
        return _ui("overlay.html")

    @local.get("/overlay/feed")
    def overlay_feed(after: int = -1):
        with hub.lock:
            fresh = [e for e in hub.events if after >= 0 and e["seq"] > after]
            return {"seq": hub.seq, "events": fresh, "screen": hub.cfg["screen"],
                    "open": bool(hub.server.get("open")), "join_url": hub.cfg["join_url"], "page": page_stamp}

    @local.get("/overlay/photo/{item_id}")
    def overlay_photo(item_id: int):
        data = hub.photos.get(item_id)
        if not data:
            raise HTTPException(404)
        return Response(data, media_type="image/jpeg", headers={"X-Content-Type-Options": "nosniff"})

    @local.get("/overlay/qr.svg")
    def overlay_qr():
        import qrcode, qrcode.image.svg
        buf = io.BytesIO()
        qrcode.make(hub.cfg["join_url"], image_factory=qrcode.image.svg.SvgPathImage, border=2).save(buf)
        return Response(buf.getvalue(), media_type="image/svg+xml")

    # the control page is just a page: everything it shows comes from the guarded calls below
    @app.get("/audience-panel")
    def panel_page():
        return _ui("panel.html")

    @control.get("/status")
    def status(request: Request):
        cfg = hub.cfg
        local_pc = is_local(request)
        with hub.lock:
            items = [{k: v for k, v in it.items() if k not in ("device", "at")} | {"age": int(time.time() - it["at"])}
                     for it in reversed(list(hub.items.values())) if it["kind"] != "emoji"][:40]
            out = {"configured": hub.configured(), "status": hub.status, "message": hub.message, "server": hub.server,
                   "screen": cfg["screen"], "join_url": cfg["join_url"], "items": items, "local": local_pc,
                   "video_behind": cfg["video_behind"]}
        if local_pc:
            out |= {"url": cfg["url"], "key": cfg["key"], "overlay_url": f"http://127.0.0.1:{request.url.port or 80}/overlay"}
        return out

    @control.get("/photo/{item_id}")
    def photo(item_id: int):
        return overlay_photo(item_id)

    @control.post("/show")
    def show(change: ShowChange):
        args = {f"p_{k.removesuffix('_on')}": v for k, v in change.model_dump().items() if v is not None}
        if "p_words" in args:
            args["p_words"] = [w.strip() for w in args["p_words"] if w.strip()][:200]
        hub.admin("lg_mod_set", **args)
        with hub.lock:
            hub.server = {**hub.server, **{k: v for k, v in change.model_dump().items() if v is not None}}
        hub.wake.set()
        return {"status": "ok"}

    @control.post("/screen")
    def screen(change: ScreenChange):
        with hub.lock:
            hub.cfg["screen"].update({k: v for k, v in change.model_dump().items() if v is not None})
            hub.save()
            if change.hidden:
                hub.emit({"type": "clear"})
        return {"status": "ok"}

    @control.post("/video")
    def video(change: VideoChange):
        with hub.lock:
            hub.cfg["video_behind"] = change.behind
            hub.save()
        video_window.tidy(change.behind)
        return {"status": "ok"}

    @control.post("/hide/{item_id}")
    def hide(item_id: int):
        hub.forget([item_id])                     # off the screen first, whatever the internet is doing
        hub.admin("lg_mod_hide", p_id=item_id)
        return {"status": "removed"}

    @control.post("/block/{item_id}")
    def block(item_id: int):
        with hub.lock:
            item = hub.items.get(item_id)
            if not item:
                raise HTTPException(404, "Already gone")
            device = item["device"]
            theirs = [i for i, it in hub.items.items() if it["device"] == device]
        hub.forget(theirs)
        hub.emit({"type": "clear"})               # their emojis and queued photos too
        hub.admin("lg_mod_block", p_device=device)
        return {"status": "blocked"}

    @control.post("/unblock")
    def unblock():
        hub.admin("lg_mod_unblock")
        return {"status": "ok"}

    @control.post("/clear")
    def clear():
        hub.admin("lg_mod_clear")
        hub.reset()
        return {"status": "cleared"}

    @control.post("/test")
    def test():
        """Sample chat, emojis and a photo on the screen only, for placing it in OBS. Nothing is saved."""
        from PIL import Image, ImageDraw
        img = Image.new("RGB", (640, 480), (30, 20, 50))
        d = ImageDraw.Draw(img)
        for i, color in enumerate(((236, 72, 153), (250, 204, 21), (59, 130, 246), (34, 197, 94))):
            d.ellipse((60 + i * 90, 110 + i * 30, 320 + i * 90, 370 + i * 30), fill=color)
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=80)
        with hub.lock:
            hub.photos[-1] = buf.getvalue()
        hub.emit({"type": "chat", "id": -2, "name": "Test", "text": "This is where the audience chat shows up 🤘"})
        hub.emit({"type": "emoji", "id": -3, "name": "Test", "emoji": "🔥", "n": 8})
        hub.emit({"type": "photo", "id": -1, "name": "Test photo"})
        return {"status": "sent"}

    @control.post("/setup", dependencies=[Depends(require_local)])
    def setup(req: Setup):
        url, key = req.url.strip().rstrip("/"), req.key.strip()
        if url and url.endswith("/rest/v1"):
            url = url[:-len("/rest/v1")]
        if url and not (url.startswith("https://") or url.startswith("http://127.0.0.1")):
            raise HTTPException(400, "The project URL starts with https://")
        with hub.lock:
            changed = (url, key) != (hub.cfg["url"], hub.cfg["key"])
            hub.cfg.update(url=url, key=key, join_url=req.join_url.strip() or DEFAULT_JOIN_URL)
            hub.save()
        if changed:
            hub.status, hub.message = "setup", "Connecting…"
            hub.reset()
        hub.wake.set()
        return {"status": "saved"}

    @control.get("/setup-sql", dependencies=[Depends(require_local)])
    def setup_sql():
        with open(os.path.join(UI_DIR, "schema.sql"), encoding="utf-8") as f:
            sql = f.read()
        digest = hashlib.sha256(hub.cfg["admin_key"].encode()).hexdigest()
        return PlainTextResponse(sql.replace("{{ADMIN_HASH}}", digest))

    app.include_router(local)
    app.include_router(control)
    threading.Thread(target=hub.poll_forever, daemon=True).start()
