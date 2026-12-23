"""
Audience interaction, through the band's Discord server.

Fans post in one channel (messages, photos, GIFs, emojis, reactions). A bot, whose token stays on this PC, reads
that channel over Discord's REST API, and the companion serves what it finds to a see-through page on this PC only
(http://127.0.0.1:<port>/overlay), added in OBS as a Browser Source over the REAPER video window. It also serves
the control page (/audience-panel): open/close the show, hide the screen, remove or block, and first-time setup.

Pictures (photos, GIFs, stickers) wait for approval before they are shown: a Discord moderator reacting ✅ on the
message (❌ rejects it), or a tap in the controls. With that switched off they all show right away. Custom emoji pictures are only shown when they are this server's own, and animations only when
they come from Discord's GIF button (uploaded GIF files and pictures linked from other websites are left off).

The only thing ever posted to Discord is a vote (votes.py): a numbered list of songs, which the audience answers by
typing a number. Nobody's messages are changed or deleted, except by "Delete all messages" in the controls: "Remove"
and "Block" only concern what goes on screen, and a message deleted in Discord leaves the screen too.
"""
import gzip, hashlib, io, json, math, os, random, re, sys, threading, time, urllib.error, urllib.parse, urllib.request, uuid
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field

import discord_gateway
import pairing
import talk
import video_window
import votes

API = "https://discord.com/api/v10"
GATEWAY = None                      # Discord's push connection; None: the real one, when API is the real one too
AGENT = "DiscordBot (setlist-audience-screen, 1.0)"
UI_DIR = os.path.join(getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__))), "audience_ui")
LOOPBACK = ("127.0.0.1", "::1", "localhost")
FRESH_SECONDS = 45                  # older than this when first seen (e.g. the app just started): not for the screen
OPEN_HOURS = 8
MAX_MEDIA = 12 * 1024 * 1024
# A live show can bring in any number of messages: only the latest are held (older ones are simply forgotten).
KEEP_ITEMS = 100                      # chat messages and pictures, together
KEEP_MEDIA = 150 * 1024 * 1024        # and all their pictures together: what a busy night could otherwise pile up in memory
SHOW_ITEMS = 20                       # in the controls (and as many pictures waiting for an OK)
SENT_LOG_MAX = 200_000                # bytes of sent.log before it starts over
MEDIA_HOSTS = ("cdn.discordapp.com", ".discordapp.net", ".klipy.com", "media.tenor.com", ".giphy.com")
GIF_SOURCES = ("klipy.com", "tenor.com", "giphy.com")      # what Discord's GIF button (and /giphy) posts
APPROVE, REJECT = "\u2705", "\u274c"                          # a moderator's reaction on a waiting picture
# who counts as a moderator: may manage messages or time people out, or runs the server
MOD_PERMISSIONS = (1 << 3) | (1 << 5) | (1 << 13) | (1 << 40)
# bot permissions asked for: View Channel, Read Message History, Create Invite, Send Messages (votes), and
# Manage Messages for "Delete all messages"
BOT_PERMISSIONS = (1 << 10) | (1 << 16) | 1 | (1 << 11) | (1 << 13)
BULK_MAX_AGE = 13.9 * 86400          # Discord only deletes in bulk what is younger than two weeks
MESSAGE_CONTENT_FLAGS = (1 << 18) | (1 << 19)

# one emoji: a flag, a keycap, or a picture with its skin tone / variation / joined parts
_BASE = "[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\u231A\u231B\u23E9-\u23FA\u203C\u2049]"
_MOD = "(?:\uFE0F|[\U0001F3FB-\U0001F3FF]|[\U000E0020-\U000E007F])*"
UNICODE_EMOJI = re.compile(
    f"(?:[\U0001F1E6-\U0001F1FF]{{2}}|[0-9#*]\uFE0F?\u20E3|{_BASE}{_MOD}(?:\u200D{_BASE}{_MOD})*)")
CUSTOM_EMOJI = re.compile(r"<(a?):(\w+):(\d+)>")


def _config_path() -> str:
    return os.path.join(os.path.dirname(pairing.CONFIG_FILE), "audience.json")


def custom_emoji_url(emoji_id: str, animated: bool) -> str:
    return f"https://cdn.discordapp.com/emojis/{emoji_id}.{'gif' if animated else 'png'}?size=96"


def allowed_media(url: str) -> bool:
    """Only fetch pictures from Discord's own servers and the GIF sites it embeds."""
    p = urllib.parse.urlparse(url)
    host = (p.hostname or "").lower()
    if p.scheme != "https" and host != "127.0.0.1":
        return False
    return any(host == h or (h.startswith(".") and host.endswith(h)) for h in MEDIA_HOSTS)


def from_gif_button(url: str) -> bool:
    host = (urllib.parse.urlparse(url or "").hostname or "").lower()
    return any(host == s or host.endswith("." + s) for s in GIF_SOURCES)


def is_animated(data: bytes) -> bool:
    """True for an animation, and for anything that can't be read as a picture at all."""
    from PIL import Image
    try:
        with Image.open(io.BytesIO(data)) as img:
            return bool(getattr(img, "is_animated", False))
    except Exception:
        return True


def age_of(message: dict) -> float:
    return time.time() - datetime.fromisoformat(message["timestamp"].replace("Z", "+00:00")).timestamp()


def from_a_person(message: dict) -> bool:
    """Not a bot, a webhook, or one of Discord's own "joined the server" style notes."""
    return (not (message.get("author") or {}).get("bot") and not message.get("webhook_id")
            and message.get("type", 0) in (0, 19))


class DiscordError(Exception):
    def __init__(self, message: str, status: int = 0, retry_after: float = 0, code: int = 0):
        super().__init__(message)
        self.status, self.retry_after, self.code = status, retry_after, code     # code: Discord's own error number


REMINDER_HEAD = "# LAME GENIE from THE STAGE says -"


def clean_reminders(raw) -> list:
    """The saved reminders, made safe: [{id, kind: chat|screen, text, every (minutes), secs (screen only), enabled}]."""
    out = []
    for r in raw if isinstance(raw, list) else []:
        if not isinstance(r, dict):
            continue
        text = str(r.get("text") or "").strip()[:500]
        try:
            every = max(1, min(720, int(r.get("every") or 10)))
            secs = max(3, min(120, int(r.get("secs") or 12)))
        except (TypeError, ValueError):
            every, secs = 10, 12
        out.append({"id": str(r.get("id") or uuid.uuid4().hex[:8])[:24],
                    "kind": "screen" if r.get("kind") == "screen" else "chat",
                    "text": text, "every": every, "secs": secs, "enabled": bool(r.get("enabled", True))})
    return out[:20]


def discord(token: str, path: str, body: Optional[dict] = None, method: Optional[str] = None):
    req = urllib.request.Request(
        API + path, method=method, data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": f"Bot {token}", "User-Agent": AGENT, "Content-Type": "application/json",
                 "Accept-Encoding": "gzip"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            raw = r.read()
            if r.headers.get("Content-Encoding") == "gzip":
                raw = gzip.decompress(raw)
            return json.loads(raw or b"null")
    except urllib.error.HTTPError as e:
        try:
            data = json.loads(e.read())
        except (ValueError, OSError):
            data = {}
        if e.code == 401:
            raise DiscordError("Discord rejected the bot token. Paste it again (Developer Portal, Bot, Reset Token).", 401)
        if e.code == 403:
            raise DiscordError("The bot isn't allowed to do that in this channel: give it View Channel, "
                               "Read Message History and Create Invite.", 403, code=data.get("code") or 0)
        if e.code == 404:
            raise DiscordError("That channel doesn't exist any more: choose it again.", 404)
        if e.code == 429:
            raise DiscordError("Discord asked us to slow down.", 429, float(data.get("retry_after") or 5))
        raise DiscordError(f"Discord error {e.code}: {data.get('message', '')}", e.code)
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise DiscordError(f"can't reach Discord ({getattr(e, 'reason', e)})")


class Audience:
    def __init__(self):
        self.lock = threading.RLock()
        self._cfg = None
        self.status, self.message = "setup", "Not set up yet"
        self.items = OrderedDict()          # key -> what's been posted (newest last), for the control page
        self.media = OrderedDict()          # key -> (bytes, content type)
        self.events = deque(maxlen=400)     # what the overlay hasn't necessarily seen yet
        self.seq = int(time.time() * 1000)  # keeps growing across restarts, so an open overlay just carries on
        self.seen = OrderedDict()           # message id -> what it looked like last time
        self.names = {}                     # user id -> (nickname in the server, when looked up)
        self.removed = set()                # keys taken off the screen here: never again
        self.emojis, self.emojis_at = set(), 0.0      # ids of the server's own emojis
        self.guild, self.guild_at = None, 0.0         # the server's owner and roles, to tell who is a moderator
        self.mods = {}                                # user id -> (is a moderator, when checked)
        self.reacted = {}                             # (message id, emoji) -> (count, when looked at)
        self.chats = 0                      # chat messages taken in, to tell new ones from old
        self.picked_up_to = 0               # a highlight only comes from messages after this one
        self.votes = votes.Votes(self, discord)
        self.transport = lambda: (False, 0.0)     # (REAPER playing?, position): given by the app
        self.wiping = {"running": False, "deleted": 0, "error": ""}     # "Delete all messages"
        self.regions = lambda: []                 # names of the REAPER project's regions: given by the app
        self.highlight_from = time.time()   # the next one is due this long after
        self.talk = talk.Talk(self, discord, from_a_person)
        self.tracks = lambda: []                  # names of the REAPER project's tracks: given by the app
        self.rem_last = {}                  # reminder id -> when it last went out (or the timer started)
        self.rem_sent = ""
        self.rem_error = ""
        self.primed = False                 # has the channel's history been read once?
        self.wake = threading.Event()
        self.gateway = discord_gateway.Gateway(self.gateway_url, lambda: self.cfg["token"], self.followed, self.on_push)
        self.downloads = ThreadPoolExecutor(max_workers=3)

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
                screen = {"hidden": False, "chat": True, "photos": True, "emojis": True, "qr": True, "qr_pos": "br",
                          "photo_secs": 8, "chat_secs": 25, "approve": True,
                          "highlight_every": 120, "highlight_secs": 10, "votes": True, "voting": True,
                          "results_region": "- Results -"}
                screen.update(stored.get("screen") or {})
                join = stored.get("join_url", "")
                self._cfg = {
                    "token": stored.get("token", ""), "guild_id": stored.get("guild_id", ""),
                    "guild_name": stored.get("guild_name", ""), "channel_id": stored.get("channel_id", ""),
                    "channel_name": stored.get("channel_name", ""),
                    "join_url": "" if "kyleonkit.github.io" in join else join,     # (the old web page)
                    "qr_mode": stored.get("qr_mode") if stored.get("qr_mode") in ("channel", "invite") else "channel",
                    "open_until": float(stored.get("open_until") or 0),
                    "words": list(stored.get("words") or []), "blocked": dict(stored.get("blocked") or {}),
                    "screen": screen, "video_behind": bool(stored.get("video_behind")),
                    "open_vote": stored.get("open_vote"),        # to close it if the app is restarted mid-vote
                    "reminders": clean_reminders(stored.get("reminders")),
                    "talk": talk.normalize(stored.get("talk")),      # the private channel that is read out through REAPER
                }
            return self._cfg

    def save(self):
        with self.lock:
            tmp = _config_path() + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.cfg, f, indent=2)
            os.replace(tmp, _config_path())

    def configured(self) -> bool:
        return bool(self.cfg["token"] and self.cfg["channel_id"])

    def qr_link(self) -> str:
        """What the QR code opens: the channel itself (for people already in the server), or the invite (anyone can join)."""
        c = self.cfg
        if c["qr_mode"] == "channel" and c["guild_id"] and c["channel_id"]:
            return f"https://discord.com/channels/{c['guild_id']}/{c['channel_id']}"
        return c["join_url"]

    # ── Discord's push connection (discord_gateway.py) ───────────────────────
    @staticmethod
    def gateway_url() -> str:
        if GATEWAY is not None:
            return GATEWAY
        return "wss://gateway.discord.gg" if API.startswith("https://discord.com/") else ""

    def followed(self) -> set:
        c = self.cfg
        voice = c["talk"]["channel_id"] if c["talk"]["enabled"] else ""
        return {i for i in (c["channel_id"], voice) if i}

    def on_push(self, channel: str):
        if channel == self.cfg["channel_id"]:
            self.wake.set()
        if channel == self.cfg["talk"]["channel_id"]:
            self.talk.wake.set()

    def channel_messages(self, channel: str) -> tuple:
        """(the newest messages, newest first; the id they are complete from). From the push connection's copy when
        it can be relied on, else asked for."""
        known = self.gateway.read(channel)
        if known:
            return known
        self.gateway.expect(channel)
        batch = discord(self.cfg["token"], f"/channels/{channel}/messages?limit=50")
        self.gateway.fill(channel, batch, 50)
        return batch, min((int(m["id"]) for m in batch), default=0) if len(batch) == 50 else 0

    def is_open(self) -> bool:
        return self.cfg["open_until"] > time.time()

    # ── what goes to the screen ──────────────────────────────────────────────
    def emit(self, event: dict):
        with self.lock:
            self.seq += 1
            self.events.append({**event, "seq": self.seq})

    def clean(self, text: str) -> str:
        for word in self.cfg["words"]:
            if word.strip():
                text = re.sub(re.escape(word.strip()), "***", text, flags=re.IGNORECASE)
        return text

    def add_item(self, key: str, item: dict):
        with self.lock:
            self.items[key] = item
            self.trim()

    def trim(self):
        """Forgets the oldest once there is too much: pictures still waiting for an OK go last, the newest one never."""
        def oldest(wanted):
            older = [k for k in list(self.items)[:-1] if wanted(k)]
            return next((k for k in older if not self.items[k].get("pending")), older[0] if older else None)

        def forget(key):
            self.items.pop(key, None)
            return len(self.media.pop(key, (b"",))[0])

        while len(self.items) > KEEP_ITEMS:
            forget(oldest(lambda k: True))
        size = sum(len(data) for data, _ in self.media.values())
        while size > KEEP_MEDIA:
            key = oldest(lambda k: k in self.media)
            if key is None:
                break
            size -= forget(key)

    def drop(self, keys: List[str]):
        with self.lock:
            for key in keys:
                self.items.pop(key, None)
                self.media.pop(key, None)
                self.emit({"type": "remove", "id": key})

    def start_highlight_round(self):
        """The next highlight is picked from what comes in after this, once the chosen time has passed."""
        self.picked_up_to, self.highlight_from = self.chats, time.time()

    def highlight(self) -> bool:
        """Puts up big one chat message, picked at random from those since the last highlight. False if none."""
        with self.lock:
            fresh = [k for k, it in self.items.items()
                     if it["kind"] == "chat" and it.get("live") and it["n"] > self.picked_up_to]
            if not fresh:
                return False
            key = random.choice(fresh)
            self.start_highlight_round()
            screen = self.cfg["screen"]
            self.emit({"type": "highlight", "id": key, "name": self.items[key]["name"], "parts": self.items[key]["parts"],
                       "secs": screen["highlight_secs"]})
        return True

    # ── reminders: a message the bot posts in the channel, or a note that shows on the screen only, every so often ──
    def send_reminder(self, r: dict) -> None:
        """Sends one reminder now. Raises DiscordError when Discord won't take it."""
        if r["kind"] == "chat":
            cfg = self.cfg
            # every reminder goes out under the same fun, bold heading
            # laid out like the vote message: a big heading, then the words in large type
            words = [f"## {ln.strip()}" for ln in r["text"].splitlines() if ln.strip()]
            body = "\n".join([REMINDER_HEAD, ""] + words)
            discord(cfg["token"], f"/channels/{cfg['channel_id']}/messages",
                    {"content": body[:2000], "allowed_mentions": {"parse": []}})
        else:
            self.emit({"type": "notice", "id": f"rem-{r['id']}-{int(time.time())}", "text": r["text"], "secs": r["secs"]})
        self.note_sent(r)

    def note_sent(self, r: dict) -> None:
        """Keeps a trace of every reminder that goes out (shown in the controls, and in sent.log next to the settings)."""
        where = "Discord chat" if r["kind"] == "chat" else "screen only"
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S')}  reminder -> {where}: {' '.join(r['text'].split())[:80]}"
        self.rem_sent = "Last sent " + line
        try:
            path = os.path.join(os.path.dirname(pairing.CONFIG_FILE), "sent.log")
            if os.path.exists(path) and os.path.getsize(path) > SENT_LOG_MAX:
                os.remove(path)
            with open(path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass

    def reminders_due(self):
        """Sends each switched-on reminder whose time has come (only while the show is open)."""
        if not self.is_open():
            return
        now = time.time()
        for r in self.cfg["reminders"]:
            if not r["enabled"] or not r["text"]:
                continue
            last = self.rem_last.setdefault(r["id"], now)       # the timer starts when first seen
            if now - last < r["every"] * 60:
                continue
            if r["kind"] == "screen" and (self.cfg["screen"]["hidden"] or self.votes.announcing()):
                continue                                         # (try again in a moment)
            self.rem_last[r["id"]] = now
            try:
                self.send_reminder(r)
                self.rem_error = ""
            except DiscordError as e:
                self.rem_error = str(e)
                print(f"audience reminder: {e}")

    def highlight_if_due(self):
        screen = self.cfg["screen"]
        every = screen["highlight_every"]
        if (every and screen["chat"] and not screen["hidden"] and self.is_open() and not self.votes.announcing()
                and time.time() - self.highlight_from >= every):
            self.highlight()

    def name_of(self, author: dict) -> str:
        """Their name in this server: the nickname if they have one, else the name on the message itself."""
        uid = author["id"]
        nick, at = self.names.get(uid, ("", 0.0))
        if time.time() - at > 60:             # people rename themselves, so look again now and then
            try:
                nick = discord(self.cfg["token"], f"/guilds/{self.cfg['guild_id']}/members/{uid}").get("nick") or ""
            except DiscordError:
                pass                          # left the server, or a hiccup
            self.names[uid] = (nick, time.time())
        return self.clean(nick or author.get("global_name") or author.get("username") or "Someone")[:28]

    def readable(self, message: dict) -> str:
        """Discord's markup, as something fit for a screen."""
        text = message.get("content") or ""
        for user in message.get("mentions") or []:
            shown = self.names.get(user["id"], ("", 0))[0] or user.get("global_name") or user.get("username") or "someone"
            text = re.sub(f"<@!?{user['id']}>", "@" + shown.replace("\\", ""), text)
        text = re.sub(r"<@&\d+>", "@role", text)
        text = re.sub(r"<#\d+>", "#channel", text)
        text = re.sub(r"<t:\d+(?::\w)?>", "", text)
        text = re.sub(r"\|\|.*?\|\|", "▮▮▮", text, flags=re.DOTALL)          # spoilers stay spoilers
        text = re.sub(r"\[([^\]]+)\]\(<?https?://[^)]+\)", r"\1", text)
        text = re.sub(r"<?https?://\S+>?", "", text)
        text = re.sub(r"(\*\*|__|~~|`+)", "", text)
        text = re.sub(r"^\s*(?:>{1,3}|#{1,3}|-#)\s+", "", text, flags=re.MULTILINE)
        return self.clean(" ".join(text.split()))[:180]

    def refresh_emojis(self):
        if time.time() - self.emojis_at < 300:
            return
        self.emojis_at = time.time()
        try:
            self.emojis = {e["id"] for e in discord(self.cfg["token"], f"/guilds/{self.cfg['guild_id']}/emojis")}
        except DiscordError:
            pass

    def is_mod(self, user_id: str) -> bool:
        known = self.mods.get(user_id)
        if known and time.time() - known[1] < 120:
            return known[0]
        token, gid = self.cfg["token"], self.cfg["guild_id"]
        if not self.guild or time.time() - self.guild_at > 120:
            self.guild, self.guild_at = discord(token, f"/guilds/{gid}"), time.time()
        mod = self.guild.get("owner_id") == user_id
        if not mod:
            try:
                theirs = set(discord(token, f"/guilds/{gid}/members/{user_id}").get("roles") or []) | {gid}
            except DiscordError as e:
                if e.status != 404:
                    raise
                theirs = set()                                    # not in the server
            mod = any(int(r.get("permissions") or 0) & MOD_PERMISSIONS
                      for r in self.guild.get("roles") or [] if r["id"] in theirs)
        self.mods[user_id] = (mod, time.time())
        return mod

    def mod_reacted(self, message: dict, emoji: str) -> bool:
        """Has a moderator put this reaction on the message? Only asks Discord when the count moved."""
        count = next((r.get("count", 0) for r in message.get("reactions") or []
                      if (r.get("emoji") or {}).get("name") == emoji), 0)
        if not count:
            return False
        key = (message["id"], emoji)
        seen = self.reacted.get(key)
        if seen and seen[0] == count and time.time() - seen[1] < 15:
            return False
        self.reacted[key] = (count, time.time())
        users = discord(self.cfg["token"], f"/channels/{self.cfg['channel_id']}/messages/{message['id']}"
                                           f"/reactions/{urllib.parse.quote(emoji)}?limit=50")
        return any(not u.get("bot") and self.is_mod(u["id"]) for u in users)

    def show_picture(self, key: str) -> bool:
        """Puts a waiting picture on screen. False if it can't go up right now."""
        with self.lock:
            item = self.items.get(key)
            if not item or not item.get("pending") or not self.is_open() or self.cfg["screen"]["hidden"]:
                return False
            item["pending"] = False
            self.emit({"type": "photo", "id": key, "name": item["name"], "video": item.get("video", False)})
        return True

    def check_approvals(self, batch: list):
        """Waiting pictures that a moderator has ticked or crossed in Discord."""
        waiting = {}
        with self.lock:
            for key, item in self.items.items():
                if item.get("pending"):
                    waiting.setdefault(item["msg"], []).append(key)
        if not waiting or not self.is_open():
            return
        messages = {m["id"]: m for m in batch}
        for mid, keys in waiting.items():
            message = messages.get(mid)
            if message is None:                                   # pushed out of the last 50 by the chat
                try:
                    message = discord(self.cfg["token"], f"/channels/{self.cfg['channel_id']}/messages/{mid}")
                except DiscordError as e:
                    if e.status != 404:
                        raise
                    self.drop(keys)
                    continue
            if self.mod_reacted(message, REJECT):                  # a cross wins over a tick
                with self.lock:
                    self.removed.update(keys)
                    self.drop(keys)
            elif self.mod_reacted(message, APPROVE):
                for key in keys:
                    self.show_picture(key)

    def only_emojis(self, text: str) -> list:
        """The emojis of a message that is nothing else, or []."""
        found = [{"img": custom_emoji_url(m[3], bool(m[1]))} for m in CUSTOM_EMOJI.finditer(text) if m[3] in self.emojis]
        rest = CUSTOM_EMOJI.sub("", text)
        found += [{"emoji": e} for e in UNICODE_EMOJI.findall(rest)]
        return found if found and not UNICODE_EMOJI.sub("", rest).strip() else []

    def parts(self, text: str) -> list:
        """Text with the server's own emojis as pictures."""
        out, last = [], 0
        for m in CUSTOM_EMOJI.finditer(text):
            if m.start() > last:
                out.append({"t": text[last:m.start()]})
            picture = {"img": custom_emoji_url(m[3], bool(m[1]))} if m[3] in self.emojis else {}
            out.append({**picture, "t": f":{m[2]}:"})     # another server's emoji stays as its name
            last = m.end()
        if last < len(text):
            out.append({"t": text[last:]})
        return out

    @staticmethod
    def pictures(message: dict) -> list:
        """(url, kind) for the photos (kind "upload"), GIF button GIFs and stickers of a message."""
        found = []
        for a in message.get("attachments") or []:
            kind = (a.get("content_type") or "").split(";")[0]
            if not kind.startswith("image/") or kind == "image/gif" or a.get("filename", "").startswith("SPOILER_"):
                continue
            url = a.get("proxy_url") or a.get("url") or ""
            if url:                                  # a screen-sized copy (and iPhone formats become viewable)
                url += ("&" if "?" in url else "?") + "format=webp"
                w, h = a.get("width") or 0, a.get("height") or 0
                if max(w, h) > 1200:
                    k = 1200 / max(w, h)
                    url += f"&width={int(w * k)}&height={int(h * k)}"
            found.append((url, "upload"))
        for e in message.get("embeds") or []:
            # link previews from anywhere else are never shown
            for part in (e.get("video"), e.get("image"), e.get("thumbnail")):
                if part and from_gif_button(part.get("url")):
                    found.append((part.get("proxy_url") or part["url"], "gif"))
                    break
        for s in message.get("sticker_items") or []:
            ext = {1: "png", 2: "png", 4: "gif"}.get(s.get("format_type"))
            if ext:
                found.append((f"https://media.discordapp.net/stickers/{s['id']}.{ext}?size=320", "sticker"))
        return [(u, k) for u, k in found if u and allowed_media(u)][:4]

    def fetch_picture(self, key: str, url: str, kind: str, item: dict, show: bool):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": AGENT})
            with urllib.request.urlopen(req, timeout=20) as r:
                if not allowed_media(r.geturl()):
                    return
                ctype = r.headers.get_content_type()
                data = r.read(MAX_MEDIA + 1)
        except (urllib.error.URLError, OSError, ValueError):
            return
        video = ctype == "video/mp4"
        if len(data) > MAX_MEDIA or not (video or (ctype.startswith("image/") and "svg" not in ctype)):
            return
        if kind == "upload" and (video or is_animated(data)):
            return                                           # an uploaded animation: only the GIF button's are allowed
        with self.lock:
            if key in self.removed or item["msg"] not in self.seen:
                return                                       # removed or deleted while it was downloading
            self.media[key] = (data, ctype)
            live = show and self.is_open()
            pending = live and self.cfg["screen"]["approve"]        # waits for a tap in the controls
            self.add_item(key, {**item, "video": video, "pending": pending})
            if live and not pending:
                self.emit({"type": "photo", "id": key, "name": item["name"], "video": video})

    def queue_pictures(self, message: dict, show: bool, skip: int = 0):
        author = message["author"]
        base = {"msg": message["id"], "user": author["id"], "name": self.name_of(author),
                "at": time.time() - age_of(message), "kind": "photo", "text": ""}
        for n, (url, kind) in list(enumerate(self.pictures(message), 1))[skip:]:
            self.downloads.submit(self.fetch_picture, f"{message['id']}-{n}", url, kind, base, show)

    def take(self, message: dict, show: bool):
        """A message seen for the first time."""
        if not from_a_person(message) or message["author"]["id"] in self.cfg["blocked"]:
            return
        mid, age = message["id"], age_of(message)
        show = show and age < FRESH_SECONDS and self.is_open()
        name = self.name_of(message["author"])
        emojis = self.only_emojis(message.get("content") or "")
        if emojis:
            if show:
                for e in emojis[:6]:
                    self.emit({"type": "emoji", "name": name, "n": max(3, 12 // len(emojis)) if len(emojis) < 4 else 3, **e})
        else:
            text = self.readable(message)
            if text:
                self.chats += 1
                self.add_item(mid, {"n": self.chats, "msg": mid, "user": message["author"]["id"], "name": name, "at": time.time() - age,
                                    "kind": "chat", "text": CUSTOM_EMOJI.sub(r":\2:", text),
                                    "parts": self.parts(text), "live": show})
                if show:
                    self.emit({"type": "chat", "id": mid, "name": name, "parts": self.parts(text)})
        if self.pictures(message):
            self.queue_pictures(message, show)

    def update(self, message: dict, record: dict):
        """A message seen before: new reactions float up, edits replace the text, late GIF previews get fetched."""
        if not from_a_person(message) or message["author"]["id"] in self.cfg["blocked"]:
            return
        mid = message["id"]
        for r in message.get("reactions") or []:
            e = r.get("emoji") or {}
            ident = e.get("id") or e.get("name")
            if e.get("id") and e["id"] not in self.emojis:
                continue
            more = r.get("count", 0) - record["reactions"].get(ident, 0)
            if ident in (APPROVE, REJECT) and self.cfg["screen"]["approve"] and record["pictures"]:
                continue
            if more > 0 and self.is_open():
                pic = {"img": custom_emoji_url(e["id"], e.get("animated", False))} if e.get("id") else {"emoji": ident}
                self.emit({"type": "emoji", "name": "", "n": min(more, 10), **pic})
        if (message.get("content") or "") != record["content"] and mid in self.items:
            text = self.readable(message)
            with self.lock:
                self.items[mid].update(text=CUSTOM_EMOJI.sub(r":\2:", text), parts=self.parts(text))
            self.emit({"type": "edit", "id": mid, "parts": self.parts(text)})
        if len(self.pictures(message)) > record["pictures"]:      # Discord adds GIF previews a moment after posting
            self.queue_pictures(message, age_of(message) < FRESH_SECONDS, skip=record["pictures"])

    def remember(self, message: dict) -> dict:
        return {"content": message.get("content") or "", "pictures": len(self.pictures(message)),
                "reactions": {(r["emoji"].get("id") or r["emoji"].get("name")): r.get("count", 0)
                              for r in message.get("reactions") or []}}

    def poll_once(self):
        self.refresh_emojis()
        channel = self.cfg["channel_id"]
        batch, floor = self.channel_messages(channel)
        if channel != self.cfg["channel_id"]:
            return                                           # the channel was changed while we were asking
        present = {m["id"] for m in batch}
        # deleted in Discord: gone from the stretch of the channel this batch covers
        for mid in [mid for mid in self.seen if mid not in present and int(mid) >= floor]:
            self.seen.pop(mid, None)
            self.drop([k for k, it in list(self.items.items()) if it["msg"] == mid])
        for message in sorted(batch, key=lambda m: int(m["id"])):
            mid = message["id"]
            record = self.seen.get(mid)
            self.seen[mid] = self.remember(message)
            voter = from_a_person(message) and message["author"]["id"] not in self.cfg["blocked"]
            if from_a_person(message) and self.votes.count(message, voter):
                continue                                # a vote: counted, not put up as chat
            if record is None:
                self.take(message, show=self.primed)
            elif self.primed:
                self.update(message, record)
        if self.cfg["screen"]["approve"]:
            self.check_approvals(batch)
        while len(self.seen) > 400:
            self.seen.popitem(last=False)
        self.primed = True
        # Without the Message Content Intent, Discord hands over people's messages with everything blanked out.
        people = [m for m in batch if from_a_person(m)]
        if people and not any(m.get(k) for m in people for k in ("content", "attachments", "sticker_items", "embeds")):
            self.status, self.message = "error", "Messages arrive empty: turn on Message Content Intent for the bot."
        else:
            self.status = "ok"
            self.message = (f"Connected to #{self.cfg['channel_name']} in {self.cfg['guild_name']}"
                            + (" (live updates)" if self.gateway.live else ""))

    def clear_screen(self):
        with self.lock:
            self.removed.update(self.items)
            self.items.clear(); self.media.clear()
            self.emit({"type": "clear"})

    def wipe_channel(self):
        """Deletes the live-show channel's messages in Discord, for everyone. Pinned messages and an open vote stay."""
        token, channel = self.cfg["token"], self.cfg["channel_id"]
        state = self.wiping

        def call(path, body=None, method=None):
            while True:
                try:
                    return discord(token, f"/channels/{channel}/messages{path}", body, method)
                except DiscordError as e:
                    if e.status != 429:
                        raise
                    time.sleep(e.retry_after + .2)

        try:
            before = ""
            while True:
                batch = call("?limit=100" + (f"&before={before}" if before else ""))
                if not batch:
                    break
                before = batch[-1]["id"]                    # newest first, so this walks back through the history
                vote = self.votes.current
                keep = vote["message"] if vote and not vote["closed"] else None
                doomed = [m for m in batch if not m.get("pinned") and m["id"] != keep]
                recent = [m["id"] for m in doomed if age_of(m) < BULK_MAX_AGE]
                if len(recent) < 2:
                    recent = []
                else:
                    call("/bulk-delete", {"messages": recent})
                    state["deleted"] += len(recent)
                for mid in [m["id"] for m in doomed if m["id"] not in recent]:
                    try:
                        call(f"/{mid}", method="DELETE")
                        state["deleted"] += 1
                    except DiscordError as e:
                        if e.code == 50013 or e.status not in (400, 403, 404):
                            raise                           # (else: a note of Discord's own that can't be deleted)
            self.clear_screen()
        except DiscordError as e:
            state["error"] = ("The bot isn't allowed to delete messages. In Discord, give it Manage Messages in "
                              "this channel (or add it again with the Add bot link).") if e.status == 403 else str(e)
        except Exception as e:
            state["error"] = f"unexpected: {e}"
        finally:
            state["running"] = False
            self.wake.set()

    def poll_forever(self):
        while True:
            delay = 2.0
            try:
                if self.configured():
                    self.poll_once()
                    self.highlight_if_due()
                    self.reminders_due()
                    self.votes.watch(*self.transport())
                    self.votes.tick()
                    delay = 1.5 if self.is_open() or self.votes.running() else 5.0
                else:
                    self.status = "setup"
                    self.message = "Choose the channel" if self.cfg["token"] else "Not set up yet"
            except DiscordError as e:
                self.status, self.message = "error", str(e)
                delay = max(e.retry_after, 15.0 if e.status in (401, 403, 404) else 4.0)
            except Exception as e:                           # never let the reader thread die mid-show
                self.status, self.message = "error", f"unexpected: {e}"
                delay = 4.0
            if self.wake.wait(delay):
                time.sleep(.2)                       # a burst of reactions is taken in one go
            self.wake.clear()

    def reset(self):
        with self.lock:
            self.items.clear(); self.media.clear(); self.seen.clear(); self.names.clear(); self.removed.clear()
            self.emojis, self.emojis_at = set(), 0.0
            self.guild, self.mods, self.reacted = None, {}, {}
            self.votes.clear()
            self.gateway.forget()
            self.primed = False
            self.emit({"type": "clear"})
        self.wake.set()


hub = Audience()


def song_started(setlists_path: str, item_id: str, child_index: Optional[int], start: float, end: float,
                 region: str = "") -> bool:
    """Told by the app's Play: posts or lines up whatever votes go with the song that just started. True when it is
    the results region, so the app is to ask which song won when it ends."""
    try:
        if not (hub.configured() and hub.is_open()) or not hub.cfg["screen"].get("voting", True):
            return False                                 # (voting switched off: songs just play)
        with open(setlists_path, "r", encoding="utf-8") as f:
            setlists = json.load(f)
        item, results = votes.find_item(setlists, item_id), None
        if item and (child_index is None or child_index < 0) and votes.same_name(
                region or item.get("name"), hub.cfg["screen"]["results_region"]):
            results = [k.get("name") for k in item.get("children") or []]
        return hub.votes.song_started(item_id, child_index, votes.cue(setlists, item_id, child_index),
                                      start, end, results)
    except Exception as e:                               # a vote must never get in the way of playing
        print(f"audience vote error: {e}")
        return False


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
    words: Optional[List[str]] = None


class ScreenChange(BaseModel):
    hidden: Optional[bool] = None
    chat: Optional[bool] = None
    photos: Optional[bool] = None
    emojis: Optional[bool] = None
    qr: Optional[bool] = None
    qr_pos: Optional[Literal["tl", "tr", "bl", "br"]] = None
    photo_secs: Optional[int] = Field(None, ge=3, le=120)
    chat_secs: Optional[int] = Field(None, ge=0, le=600)        # 0: stays until newer messages push it off
    approve: Optional[bool] = None
    votes: Optional[bool] = None
    voting: Optional[bool] = None                                # False: no votes at all (nothing posted, songs just play)
    highlight_every: Optional[int] = Field(None, ge=0, le=1800)   # seconds; 0: never
    highlight_secs: Optional[int] = Field(None, ge=5, le=60)
    results_region: Optional[str] = Field(None, max_length=200)   # the region after which the winner plays


class VoteStart(BaseModel):
    item_id: str = ""
    question: str = ""
    options: List[str]
    folder: bool = False
    when: str = "before"
    after: int = 10


class VideoChange(BaseModel):
    behind: bool


class TalkSetup(BaseModel):
    enabled: Optional[bool] = None
    guild_id: Optional[str] = None
    channel_id: Optional[str] = None                # "" clears it
    track: Optional[str] = Field(None, max_length=80)
    voice: Optional[str] = Field(None, max_length=80)
    rate: Optional[float] = Field(None, ge=0.5, le=2.0)
    volume: Optional[float] = Field(None, ge=0.0, le=1.0)
    character: Optional[bool] = None                # BT Jones pops out on the screen while it is spoken
    corner: Optional[Literal["left", "right"]] = None
    lead: Optional[float] = Field(None, ge=0.0, le=10.0)         # seconds BT Jones is on screen before the voice starts
    size: Optional[float] = Field(None, ge=0.5, le=2.5)         # how big BT Jones is (1 = normal)
    lag: Optional[float] = Field(None, ge=-0.5, le=1.5)   # seconds: line the mouth up with what is heard


class ReminderIn(BaseModel):
    id: Optional[str] = None
    kind: Literal["chat", "screen"] = "chat"
    text: str = Field("", max_length=500)
    every: int = Field(10, ge=1, le=720)            # minutes
    secs: int = Field(12, ge=3, le=120)             # how long a screen note stays
    enabled: bool = True


class ReminderList(BaseModel):
    reminders: List[ReminderIn] = Field(default_factory=list, max_length=20)


class ReminderSend(BaseModel):
    id: str


class TokenSetup(BaseModel):
    token: str


class ChannelSetup(BaseModel):
    guild_id: str
    channel_id: str


class LinkSetup(BaseModel):
    join_url: Optional[str] = None
    qr_mode: Optional[Literal["channel", "invite"]] = None


def _ui(name: str):
    return FileResponse(os.path.join(UI_DIR, name), headers={"Cache-Control": "no-cache"})


def _ask(token: str, path: str, body: Optional[dict] = None):
    try:
        return discord(token, path, body)
    except DiscordError as e:
        raise HTTPException(502, str(e))


def register(app, valid_token):
    """Adds the overlay, the control page and their API to the app, and starts reading the channel."""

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
            screen = hub.cfg["screen"]
            shown = screen["votes"] and not screen["hidden"]
            vote = hub.votes.on_screen() if shown else None
            return {"seq": hub.seq, "events": fresh, "screen": screen, "vote": vote,
                    "join_url": hub.qr_link(), "page": page_stamp}

    @local.get("/overlay/bt/{name}")
    def overlay_bt(name: str):
        if name not in ("body.png", "lid.png", "bt.json"):
            raise HTTPException(404)
        return _ui(os.path.join("bt", name))

    @local.get("/overlay/media/{key}")
    def overlay_media(key: str):
        data = hub.media.get(key)
        if not data:
            raise HTTPException(404)
        # no-store: OBS's browser keeps no copy of fans' pictures on the disk
        return Response(data[0], media_type=data[1], headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"})

    @local.get("/overlay/qr.svg")
    def overlay_qr():
        import qrcode, qrcode.image.svg
        link = hub.qr_link()
        if not link:
            raise HTTPException(404)
        buf = io.BytesIO()
        qrcode.make(link, image_factory=qrcode.image.svg.SvgPathImage, border=2).save(buf)
        return Response(buf.getvalue(), media_type="image/svg+xml")

    # the control page is just a page: everything it shows comes from the guarded calls below
    @app.get("/audience-panel")
    def panel_page():
        return _ui("panel.html")

    @control.get("/status")
    def status(request: Request):
        cfg = hub.cfg
        with hub.lock:
            rows = [{"id": key, "kind": it["kind"], "name": it["name"], "text": it["text"],
                     "video": it.get("video", False), "pending": it.get("pending", False),
                     "age": int(time.time() - it["at"])} for key, it in hub.items.items()]
            waiting = [r for r in rows if r["pending"]]                   # oldest first: it's a queue
            items = waiting[:SHOW_ITEMS] + [r for r in reversed(rows) if not r["pending"]][:SHOW_ITEMS]
            out = {"configured": hub.configured(), "status": hub.status, "message": hub.message,
                   "server": {"open": hub.is_open(), "words": cfg["words"], "blocked": len(cfg["blocked"])},
                   "screen": cfg["screen"], "join_url": cfg["join_url"], "qr_mode": cfg["qr_mode"], "qr_link": hub.qr_link(), "items": items, "waiting": len(waiting),
                   "vote": hub.votes.snapshot(), "vote_error": hub.votes.error,
                   "video_behind": cfg["video_behind"], "local": is_local(request), "regions": hub.regions(),
                   "wiping": hub.wiping, "channel_name": cfg["channel_name"],
                   "reminders": cfg["reminders"], "reminder_error": hub.rem_error, "reminder_sent": hub.rem_sent,
                   "talk": {**cfg["talk"], "error": hub.talk.error, "spoken": hub.talk.spoken, "timing": hub.talk.timing},
                   "tracks": hub.tracks()}
        if out["local"]:           # the bot token itself is never sent back
            out |= {"has_token": bool(cfg["token"]), "guild_id": cfg["guild_id"], "channel_id": cfg["channel_id"],
                    "overlay_url": f"http://127.0.0.1:{request.url.port or 80}/overlay"}
        return out

    @control.get("/photo/{key}")
    def photo(key: str):
        return overlay_media(key)

    @control.post("/show")
    def show(change: ShowChange):
        with hub.lock:
            if change.open is not None:
                if change.open and not hub.is_open():
                    hub.votes.new_show()                  # every marked song gets its vote again
                    hub.rem_last.clear()                  # reminders count from the start of the show
                hub.cfg["open_until"] = time.time() + OPEN_HOURS * 3600 if change.open else 0
                hub.start_highlight_round()
            if change.words is not None:
                hub.cfg["words"] = [w.strip() for w in change.words if w.strip()][:200]
            hub.save()
        hub.wake.set()
        return {"status": "ok"}

    @control.post("/screen")
    def screen(change: ScreenChange):
        with hub.lock:
            hub.cfg["screen"].update({k: v for k, v in change.model_dump().items() if v is not None})
            hub.save()
            if change.hidden:
                hub.emit({"type": "clear"})
        if change.voting is False:                      # switched off: close what is open, drop what was lined up
            hub.votes.armed, hub.votes.results = None, None
            threading.Thread(target=hub.votes.end, daemon=True).start()
            hub.wake.set()
        return {"status": "ok"}

    @control.post("/talk", dependencies=[Depends(require_local)])
    def set_talk(req: TalkSetup):
        """The private voice channel: switch it on/off, pick its channel, the REAPER track and the voice."""
        token = hub.cfg["token"]
        new = dict(hub.cfg["talk"])
        if req.channel_id is not None:
            if not (req.guild_id and req.guild_id.isdigit() and req.channel_id.isdigit()):
                new.update(guild_id="", channel_id="", channel_name="", private=None, enabled=False)
            else:
                chan = _ask(token, f"/channels/{req.channel_id}")
                _ask(token, f"/channels/{req.channel_id}/messages?limit=1")          # can the bot read there?
                if req.channel_id == hub.cfg["channel_id"]:
                    raise HTTPException(400, "That is the live show channel: pick a different, private one.")
                # private = the @everyone role (its id is the server's id) may not see it
                hidden = any(o.get("id") == req.guild_id and int(o.get("deny") or 0) & 1024
                             for o in chan.get("permission_overwrites") or [])
                new.update(guild_id=req.guild_id, channel_id=req.channel_id, channel_name=chan.get("name", ""), private=hidden)
        for k in ("enabled", "track", "voice", "rate", "volume", "character", "corner", "lag", "size", "lead"):
            v = getattr(req, k)
            if v is not None:
                new[k] = v
        with hub.lock:
            hub.cfg["talk"] = talk.normalize(new)
            hub.save()
        return {"status": "ok", "talk": hub.cfg["talk"]}

    @control.post("/talk/preview", dependencies=[Depends(require_local)])
    def talk_preview():
        """Shows BT Jones talking on the screen for a few seconds (no sound, nothing goes to REAPER)."""
        c = hub.cfg["talk"]
        env = [round(abs(math.sin(i * 0.55)) * (0.35 + 0.65 * abs(math.sin(i * 0.17))), 2) if (i % 24) < 19 else 0.0
               for i in range(30 * 5)]
        hub.emit({"type": "bt", "act": "in", "corner": c["corner"], "size": c["size"]})
        def talk_now():
            hub.emit({"type": "bt", "act": "speak", "corner": c["corner"], "size": c["size"], "env": env, "fps": 30, "lag": 0, "secs": 5, "text": "Hello Lame Genie fans! Welcome to the show, make some noise!"})
        threading.Timer(c["lead"], talk_now).start()
        threading.Timer(c["lead"] + 6.5, lambda: hub.emit({"type": "bt", "act": "out", "corner": c["corner"], "size": c["size"]})).start()
        return {"status": "ok"}

    @control.get("/talk/voices", dependencies=[Depends(require_local)])
    def talk_voices():
        import announcer
        return {"voices": announcer.list_voices()}

    @control.post("/reminders")
    def set_reminders(req: ReminderList):
        with hub.lock:
            hub.cfg["reminders"] = clean_reminders([r.model_dump() for r in req.reminders])
            hub.rem_last.clear()                          # new timings start counting now
            hub.save()
        return {"status": "ok", "reminders": hub.cfg["reminders"]}

    @control.post("/reminders/send")
    def send_reminder_now(req: ReminderSend):
        """The "Send now" button: one reminder goes out right away."""
        r = next((r for r in hub.cfg["reminders"] if r["id"] == req.id), None)
        if not r or not r["text"]:
            raise HTTPException(404, "Write the message first")
        if r["kind"] == "chat" and not hub.configured():
            raise HTTPException(409, "Set up the Discord channel first")
        try:
            hub.send_reminder(r)
        except DiscordError as e:
            raise HTTPException(502, str(e))
        hub.rem_last[r["id"]] = time.time()
        return {"status": "sent"}

    @control.post("/video")
    def video(change: VideoChange):
        with hub.lock:
            hub.cfg["video_behind"] = change.behind
            hub.save()
        video_window.tidy(change.behind)
        return {"status": "ok"}

    @control.post("/vote")
    def vote_now(req: VoteStart):
        """Post a vote right away (the "Send now" button)."""
        if not hub.configured():
            raise HTTPException(409, "Set up the Discord channel first")
        if not hub.is_open():
            raise HTTPException(409, "Open the show first")
        if not hub.cfg["screen"].get("voting", True):
            raise HTTPException(409, "Voting is switched off: turn it on first")
        vote = votes.clean(req.model_dump())
        if not vote:
            raise HTTPException(400, "A vote needs at least two different choices")
        if not hub.votes.start(req.item_id or f"now-{time.time()}", vote):
            raise HTTPException(502, hub.votes.error)
        return {"status": "posted"}

    @control.post("/vote/end")
    def vote_end():
        hub.votes.end()
        hub.wake.set()
        return {"status": "ended"}

    @control.post("/highlight")
    def highlight():
        if not hub.is_open() or hub.cfg["screen"]["hidden"] or not hub.cfg["screen"]["chat"]:
            raise HTTPException(409, "Open the show, with chat on screen, first")
        if not hub.highlight():
            raise HTTPException(404, "No new chat message since the last highlight")
        return {"status": "shown"}

    @control.post("/approve/{key}")
    def approve(key: str):
        with hub.lock:
            item = hub.items.get(key)
            if not item or not item.get("pending"):
                raise HTTPException(404, "Already gone")
            if not hub.show_picture(key):
                raise HTTPException(409, "Open the show and unhide the screen first")
        return {"status": "shown"}

    @control.post("/hide/{key}")
    def hide(key: str):
        with hub.lock:
            hub.removed.add(key)
            hub.drop([key])
        return {"status": "removed"}

    @control.post("/block/{key}")
    def block(key: str):
        with hub.lock:
            item = hub.items.get(key)
            if not item:
                raise HTTPException(404, "Already gone")
            hub.cfg["blocked"][item["user"]] = item["name"]
            hub.save()
            theirs = [k for k, it in hub.items.items() if it["user"] == item["user"]]
            hub.removed.update(theirs)
            hub.drop(theirs)
            hub.emit({"type": "clear"})            # their emojis and queued pictures too
        return {"status": "blocked"}

    @control.post("/unblock")
    def unblock():
        with hub.lock:
            hub.cfg["blocked"] = {}
            hub.save()
        return {"status": "ok"}

    @control.post("/clear")
    def clear():
        """Empties the screen and the list here. Discord keeps everything."""
        hub.clear_screen()
        return {"status": "cleared"}

    @control.post("/discord/delete-all")
    def delete_all():
        """Empties the live-show channel itself. Can't be undone: the controls ask twice."""
        if not hub.configured():
            raise HTTPException(409, "Set up the Discord channel first")
        with hub.lock:
            if not hub.wiping["running"]:
                hub.wiping = {"running": True, "deleted": 0, "error": ""}
                threading.Thread(target=hub.wipe_channel, daemon=True).start()
        return {"status": "deleting"}

    @control.post("/test")
    def test():
        """Sample chat, emojis and a photo on the screen only, for placing it in OBS."""
        from PIL import Image, ImageDraw
        img = Image.new("RGB", (640, 480), (30, 20, 50))
        d = ImageDraw.Draw(img)
        for i, color in enumerate(((236, 72, 153), (250, 204, 21), (59, 130, 246), (34, 197, 94))):
            d.ellipse((60 + i * 90, 110 + i * 30, 320 + i * 90, 370 + i * 30), fill=color)
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=80)
        with hub.lock:
            hub.media["test"] = (buf.getvalue(), "image/jpeg")
        hub.emit({"type": "chat", "id": "test-chat", "name": "Test",
                  "parts": [{"t": "This is where the audience chat shows up 🤘"}]})
        hub.emit({"type": "emoji", "name": "Test", "emoji": "🔥", "n": 8})
        hub.emit({"type": "photo", "id": "test", "name": "Test photo", "video": False})
        hub.emit({"type": "highlight", "id": "test-highlight", "name": "Test", "secs": hub.cfg["screen"]["highlight_secs"],
                  "parts": [{"t": "A highlighted message looks like this"}]})
        return {"status": "sent"}

    # ── setup, on the PC only ──
    @control.post("/setup/token", dependencies=[Depends(require_local)])
    def setup_token(req: TokenSetup):
        token = req.token.strip().removeprefix("Bot ").strip()
        if token:
            _ask(token, "/users/@me")                      # refuse a token Discord doesn't accept
        with hub.lock:
            hub.cfg.update(token=token, guild_id="", guild_name="", channel_id="", channel_name="")
            hub.save()
        hub.status, hub.message = "setup", "Choose the channel" if token else "Not set up yet"
        hub.reset()
        return {"status": "saved"}

    @control.get("/setup/channels", dependencies=[Depends(require_local)])
    def setup_channels():
        token = hub.cfg["token"]
        if not token:
            raise HTTPException(400, "Paste the bot token first.")
        info = _ask(token, "/oauth2/applications/@me")
        guilds = []
        for g in _ask(token, "/users/@me/guilds"):
            chans = _ask(token, f"/guilds/{g['id']}/channels")
            guilds.append({"id": g["id"], "name": g["name"], "channels": [
                {"id": c["id"], "name": c["name"]}
                for c in sorted(chans, key=lambda c: c.get("position", 0)) if c.get("type") in (0, 2, 13)]})
        return {"guilds": guilds,
                "content_intent": bool(info.get("flags", 0) & MESSAGE_CONTENT_FLAGS),
                "add_bot_url": "https://discord.com/oauth2/authorize?"
                               + urllib.parse.urlencode({"client_id": info["id"], "scope": "bot",
                                                         "permissions": BOT_PERMISSIONS})}

    @control.post("/setup/channel", dependencies=[Depends(require_local)])
    def setup_channel(req: ChannelSetup):
        """Use this channel, and make its never-expiring invite link for the QR code."""
        token = hub.cfg["token"]
        if not (req.guild_id.isdigit() and req.channel_id.isdigit()):
            raise HTTPException(400, "Choose a channel.")
        chan = _ask(token, f"/channels/{req.channel_id}")
        guild = _ask(token, f"/guilds/{req.guild_id}")
        _ask(token, f"/channels/{req.channel_id}/messages?limit=1")          # can it actually read there?
        note = ""
        try:
            invite = discord(token, f"/channels/{req.channel_id}/invites",
                             {"max_age": 0, "max_uses": 0, "unique": False})
            link = f"https://discord.gg/{invite['code']}"
        except DiscordError:
            link, note = "", "Couldn't make an invite link: create one in Discord and paste it below."
        with hub.lock:
            hub.cfg.update(guild_id=req.guild_id, guild_name=guild["name"], channel_id=req.channel_id,
                           channel_name=chan["name"], join_url=link)
            hub.save()
        hub.reset()
        return {"status": "saved", "join_url": link, "note": note}

    @control.post("/setup/link", dependencies=[Depends(require_local)])
    def setup_link(req: LinkSetup):
        with hub.lock:
            if req.join_url is not None:
                link = req.join_url.strip()
                if link and not link.startswith("https://"):
                    link = "https://" + link.removeprefix("http://")
                hub.cfg["join_url"] = link
            if req.qr_mode:
                hub.cfg["qr_mode"] = req.qr_mode
            hub.save()
        return {"status": "saved"}

    app.include_router(local)
    app.include_router(control)
    threading.Thread(target=hub.poll_forever, daemon=True).start()
    hub.talk.start()
    hub.gateway.start()
