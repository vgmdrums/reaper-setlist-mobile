"""Discord's push connection (the "Gateway"): it tells us about each new message, edit, reaction and deletion, so the
channels don't have to be downloaded over and over.

It keeps a copy, in memory only and never more than KEEP messages a channel, of the newest messages of the channels
being watched. A channel's copy is filled once over the ordinary
(REST) API and then kept current from the events. Whenever the copy can't be trusted (not connected, or a fresh
connection that may have missed something) there is none, and the caller asks the REST API as it always did; so chat
keeps working on a network that won't hold a connection open.
"""
import json
import random
import threading
import time
from collections import OrderedDict

GUILDS, GUILD_MESSAGES, GUILD_MESSAGE_REACTIONS, MESSAGE_CONTENT = 1 << 0, 1 << 9, 1 << 10, 1 << 15
INTENTS = GUILDS | GUILD_MESSAGES | GUILD_MESSAGE_REACTIONS | MESSAGE_CONTENT
KEEP = 50                   # messages held per channel: what one REST request for the channel returned
REFRESH = 300               # seconds: fill a channel afresh now and then, in case an event went missing
REFUSED = {4004, 4010, 4011, 4012, 4013, 4014}     # closes that trying again soon cannot mend


class _Channel:
    def __init__(self):
        self.messages = {}          # id -> message
        self.gone = set()           # deleted while the copy was being filled
        self.floor = 0              # the copy holds every message from this id on
        self.filled_at = 0.0        # 0: not filled, so not to be relied on


class Gateway:
    def __init__(self, url, token, wanted, changed):
        """url() -> the Gateway's address ("" for none); token() -> the bot token; wanted() -> the channel ids to
        follow (none: stay disconnected); changed(channel id) is called after each event about a followed channel."""
        self.url, self.token, self.wanted, self.changed = url, token, wanted, changed
        self.lock = threading.RLock()
        self.channels = {}
        self.live = False
        self.session, self.resume_url, self.seq, self.used_token = "", "", None, ""
        self.note = ""

    def start(self):
        threading.Thread(target=self._run, daemon=True, name="discord-gateway").start()

    # ── the copy ─────────────────────────────────────────────────────────────
    def read(self, channel: str):
        """(newest messages first, the id the copy is complete from), or None if the caller has to ask REST."""
        with self.lock:
            state = self.channels.get(channel)
            if not (self.live and state and state.filled_at and time.time() - state.filled_at < REFRESH):
                return None
            ids = sorted(state.messages, key=int, reverse=True)
            return [self._copy(state.messages[i]) for i in ids], state.floor

    def expect(self, channel: str):
        """Call before asking REST for a channel: events arriving meanwhile are kept, to be laid over the answer."""
        wanted = self.wanted()                      # (asked before taking the lock: it takes the app's own lock)
        with self.lock:
            for old in [c for c in self.channels if c != channel and c not in wanted]:
                del self.channels[old]              # a channel no longer chosen
            state = self.channels.setdefault(channel, _Channel())
            if state.filled_at and time.time() - state.filled_at >= REFRESH:
                self.channels[channel] = _Channel()

    def fill(self, channel: str, batch: list, limit: int):
        """What REST answered (up to `limit` messages). Anything an event told us since is newer, and stays."""
        with self.lock:
            state = self.channels.get(channel)
            if not state or not self.live:
                return
            for message in batch:
                if message["id"] not in state.gone:
                    state.messages.setdefault(message["id"], self._copy(message))
            state.floor = min((int(m["id"]) for m in batch), default=0) if len(batch) == limit else 0
            state.filled_at = time.time()
            state.gone.clear()
            self._trim(state)

    @staticmethod
    def _copy(message: dict) -> dict:
        return {**message, "reactions": [dict(r) for r in message.get("reactions") or []]}

    @staticmethod
    def _trim(state):
        if len(state.messages) > KEEP:
            for mid in sorted(state.messages, key=int)[:-KEEP]:
                del state.messages[mid]
            state.floor = max(state.floor, min(int(i) for i in state.messages))

    def forget(self):
        with self.lock:
            self.channels.clear()

    # ── events ───────────────────────────────────────────────────────────────
    def _event(self, name: str, data: dict):
        channel = data.get("channel_id")
        with self.lock:
            state = self.channels.get(channel)
            if state is None:
                return
            if name == "MESSAGE_CREATE":
                state.messages[data["id"]] = data
                self._trim(state)
            elif name == "MESSAGE_UPDATE":
                if data["id"] in state.messages:
                    state.messages[data["id"]] = {**state.messages[data["id"]], **data}
            elif name in ("MESSAGE_DELETE", "MESSAGE_DELETE_BULK"):
                for mid in data.get("ids") or [data.get("id")]:
                    state.messages.pop(mid, None)
                    if not state.filled_at and len(state.gone) < 500:
                        state.gone.add(mid)
            elif name.startswith("MESSAGE_REACTION_"):
                message = state.messages.get(data.get("message_id"))
                if message is None:
                    return
                self._react(message, name, data.get("emoji") or {})
            else:
                return
        self.changed(channel)

    @staticmethod
    def _react(message: dict, name: str, emoji: dict):
        reactions = [dict(r) for r in message.get("reactions") or []]
        ident = emoji.get("id") or emoji.get("name")
        found = next((r for r in reactions if ((r.get("emoji") or {}).get("id") or (r.get("emoji") or {}).get("name")) == ident), None)
        if name == "MESSAGE_REACTION_ADD":
            if found:
                found["count"] = found.get("count", 0) + 1
            else:
                reactions.append({"emoji": emoji, "count": 1})
        elif name == "MESSAGE_REACTION_REMOVE" and found:
            found["count"] = found.get("count", 1) - 1
        elif name == "MESSAGE_REACTION_REMOVE_ALL":
            reactions = []
        elif name == "MESSAGE_REACTION_REMOVE_EMOJI" and found:
            found["count"] = 0
        message["reactions"] = [r for r in reactions if r.get("count", 0) > 0]

    # ── the connection ───────────────────────────────────────────────────────
    def _run(self):
        wait = 1.0
        while True:
            try:
                if not (self.url() and self.token() and self.wanted()):
                    self._drop(forget_session=True)
                    time.sleep(2)
                    continue
                started = time.time()
                self._connection()
                wait = 1.0 if time.time() - started > 60 else min(wait * 2, 60)
            except Exception as e:                       # no network, a dropped line, a refusal
                code = getattr(getattr(e, "rcvd", None), "code", None)
                self.note = f"{type(e).__name__} {code or ''}".strip()
                print(f"[gateway] {self.note}: {str(e)[:120]}")
                if code in REFUSED:
                    self.session = ""
                    wait = 300.0
                else:
                    if code in (4007, 4009):             # the session can't be picked up again
                        self.session = ""
                    wait = min(wait * 2, 60)
            self._drop()
            time.sleep(wait + random.random())

    def _drop(self, forget_session: bool = False):
        with self.lock:
            self.live = False
            if forget_session:
                self.session = ""
                self.channels.clear()

    def _connection(self):
        from websockets.sync.client import connect
        token = self.token()
        if token != self.used_token:
            self.session = ""
        resuming = bool(self.session)
        address = (self.resume_url if resuming else "") or self.url()
        with connect(f"{address.rstrip('/')}/?v=10&encoding=json", max_size=None, open_timeout=15) as ws:
            hello = json.loads(ws.recv(timeout=20))
            every = hello["d"]["heartbeat_interval"] / 1000
            if resuming:
                ws.send(json.dumps({"op": 6, "d": {"token": token, "session_id": self.session, "seq": self.seq}}))
            else:
                self.seq = None
                ws.send(json.dumps({"op": 2, "d": {"token": token, "intents": INTENTS, "properties": {
                    "os": "windows", "browser": "setlist", "device": "setlist"}}}))
            beat, acknowledged = time.time() + every * random.random(), True
            while True:
                if self.token() != token or not self.wanted():
                    self.session = ""
                    return
                if time.time() >= beat:
                    if not acknowledged:
                        ws.close(4000)                   # the line is dead: connect again and resume
                        return
                    ws.send(json.dumps({"op": 1, "d": self.seq}))
                    beat, acknowledged = time.time() + every, False
                try:
                    packet = json.loads(ws.recv(timeout=max(0.05, min(1.0, beat - time.time()))))
                except TimeoutError:
                    continue
                op, data, name = packet.get("op"), packet.get("d"), packet.get("t")
                if packet.get("s") is not None:
                    self.seq = packet["s"]
                if op == 11:
                    acknowledged = True
                elif op == 1:
                    ws.send(json.dumps({"op": 1, "d": self.seq}))
                elif op == 7:                            # Discord asks us to reconnect
                    ws.close(4000)                       # (a normal close would end the session)
                    return
                elif op == 9:                            # session no good
                    if not data:
                        self.session = ""
                    time.sleep(1 + random.random() * 4)
                    ws.close(4000)
                    return
                elif op == 0 and name == "READY":
                    self.session, self.resume_url = data["session_id"], data.get("resume_gateway_url", "")
                    self.used_token = token
                    with self.lock:
                        self.channels.clear()            # a new session may have missed things
                        self.live, self.note = True, ""
                elif op == 0 and name == "RESUMED":      # what was missed has just been replayed
                    with self.lock:
                        self.live, self.note = True, ""
                elif op == 0:
                    self._event(name, data or {})
