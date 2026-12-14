"""
Audience votes. A setlist item marked as a vote posts a Discord poll to the audience channel, and the running count
is shown over the video. The voting itself happens in Discord.

The poll opens during the song before the marked one (a few seconds in, or halfway) and closes as the marked song
starts. It can instead open when the marked song starts, and then closes at the next one. A marked folder ("pick a
cover") offers the songs inside it.
"""
import threading, time

ANNOUNCE = "VOTE FOR THE NEXT SONG NOW! CHECK DISCORD"   # also the banner over the video (overlay.html)
DEFAULT_QUESTION = "What should we play next?"
MAX_CHOICES, MAX_CHOICE_LEN, MAX_QUESTION_LEN = 10, 55, 300      # Discord's limits for a poll
RESULT_SECS = 20            # how long the result stays on screen
FINAL_WAIT_SECS = 10        # longest wait for Discord to finish counting after a vote is closed
ANNOUNCE_SECS = 8           # how long "vote now" fills the screen when a vote opens


def clean(vote) -> "dict | None":
    """A usable vote from what was saved on a setlist item (or sent by the app), or None."""
    if not isinstance(vote, dict):
        return None
    choices = []
    for c in vote.get("options") or []:
        c = str(c).strip()[:MAX_CHOICE_LEN]
        if c and c.lower() not in [x.lower() for x in choices]:
            choices.append(c)
    if len(choices) < 2:
        return None
    def number(key, default):
        try:
            return int(vote.get(key) or default)
        except (TypeError, ValueError):
            return default
    when = vote.get("when")
    return {"question": str(vote.get("question") or "").strip()[:MAX_QUESTION_LEN] or DEFAULT_QUESTION,
            "options": choices[:MAX_CHOICES], "folder": bool(vote.get("folder")),
            # "before": halfway through the song before; "early": `after` seconds into it; "start": as it starts
            "when": when if when in ("start", "early") else "before",
            "after": min(300, max(1, number("after", 10)))}


def play_order(items) -> list:
    """The setlist as it plays: sections opened up, switched-off sections left out."""
    out = []
    for item in items or []:
        if item.get("isContainer"):
            if not item.get("disabled"):
                out.extend(item.get("children") or [])
        else:
            out.append(item)
    return out


def vote_of(item: dict) -> "dict | None":
    """The item's vote. A folder's choices are the songs inside it, whatever was typed before."""
    vote = item.get("vote")
    if not isinstance(vote, dict):
        return None
    names = [k.get("name") for k in item.get("children") or [] if k.get("name")]
    if len(set(names)) >= 2:
        return clean({**vote, "options": names, "folder": True})
    return clean({**vote, "folder": False})


def cue(setlists, item_id: str, child_index) -> dict:
    """What starting this song means for votes: "here" is its own (item id, vote), "next" that of the song after
    it when voting for that one should open during this one, "first" whether nothing comes before it."""
    for setlist in setlists if isinstance(setlists, list) else []:
        order = play_order(setlist.get("items"))
        at = next((i for i, it in enumerate(order) if it.get("id") == item_id), None)
        if at is None:
            continue
        item = order[at]
        kids = item.get("children") or []
        picked = [kids[child_index]] if child_index is not None and 0 <= child_index < len(kids) else []
        here = next(((it.get("id"), vote_of(it)) for it in picked + [item] if vote_of(it)), None)
        after = order[at + 1] if at + 1 < len(order) else None
        upcoming = vote_of(after) if after else None
        return {"here": here, "first": at == 0,
                "next": (after.get("id"), upcoming) if upcoming and upcoming["when"] != "start" else None}
    return {"here": None, "first": False, "next": None}


class Votes:
    def __init__(self, hub, ask):
        self.hub, self.ask = hub, ask            # ask(token, path, body=None): Discord's REST API
        self.lock = threading.RLock()            # one vote is opened, counted or closed at a time
        self.current = None
        self.done = set()                        # items that have had their vote during this show
        self.armed = None                        # the next song's vote, waiting for its moment
        self.playing = None                      # (item id, child) of the song the app last started
        self.error = ""

    def clear(self):
        self.current, self.armed, self.playing, self.error = None, None, None, ""
        self.done.clear()

    def new_show(self):
        self.done.clear()
        self.armed, self.error = None, ""

    def post(self, item_id: str, vote: dict):
        """Posts the item's vote, once per show (so pause, resume or a restart don't post it again)."""
        if not (self.hub.configured() and self.hub.is_open()) or item_id in self.done:
            return
        self.done.add(item_id)
        threading.Thread(target=self.start, args=(item_id, vote), daemon=True).start()

    @staticmethod
    def moves_on(v: dict, key: tuple) -> bool:
        """Is this song "the next one", so that the vote is over?"""
        item, child = key
        if item == v["item"]:             # the marked song itself
            return v["when"] != "start" or (v["folder"] and child >= 0)
        return item != (v["during"] or (None,))[0]

    def song_started(self, item_id: str, child_index, what: dict, start: float, end: float):
        """The app pressed play on a setlist song; `what` is cue()'s answer for it."""
        key = (item_id, -1 if child_index is None else child_index)
        self.playing = key
        v, here = self.current, what["here"]
        if v and not v["closed"] and self.moves_on(v, key):
            threading.Thread(target=self.end, args=(v,), daemon=True).start()
        if here and (here[1]["when"] == "start" or what["first"]):        # nothing before it to vote during
            self.post(here[0], {**here[1], "when": "start"})
        nxt = what["next"]
        self.armed = {"item": nxt[0], "vote": nxt[1], "start": start, "end": end} if nxt else None

    def watch(self, playing: bool, position: float):
        """Opens the armed vote once the song before it has played long enough."""
        a = self.armed
        if not a:
            return
        opens = a["start"] + (a["end"] - a["start"]) / 2                 # halfway...
        if a["vote"]["when"] == "early":
            opens = min(opens, a["start"] + a["vote"]["after"])          # ...or sooner, never later
        if not playing or not opens <= position < a["end"]:
            return
        self.armed = None
        self.post(a["item"], a["vote"])

    def start(self, item_id: str, vote: dict) -> bool:
        with self.lock:
            self.end()                                       # one at a time
            cfg = self.hub.cfg
            body = {"content": f"**{ANNOUNCE}**",
                    "poll": {"question": {"text": vote["question"]},
                             "answers": [{"poll_media": {"text": c}} for c in vote["options"]],
                             "duration": 1, "allow_multiselect": False},   # hours; we close it much sooner
                    "allowed_mentions": {"parse": []}}
            try:
                message = self.ask(cfg["token"], f"/channels/{cfg['channel_id']}/messages", body)
            except Exception as e:
                self.done.discard(item_id)                   # so it can be tried again
                if getattr(e, "status", 0) == 403:
                    self.error = (f"The bot isn't allowed to post in #{cfg['channel_name']}. In Discord, give it "
                                  "Send Messages and Create Polls (or add it again with the Add bot link).")
                else:
                    self.error = f"Couldn't post the vote: {e}"
                return False
            answers = (message.get("poll") or {}).get("answers") or []
            ids = [a.get("answer_id") for a in answers] or range(1, len(vote["options"]) + 1)
            self.error = ""
            self.done.add(item_id)
            self.current = {"channel": cfg["channel_id"], "message": message["id"], "question": vote["question"],
                            "item": item_id, "folder": vote["folder"],
                            # posted during its own song (Send now): that song can't be what ends it
                            "when": "start" if (self.playing or ("",))[0] == item_id else vote["when"], "during": self.playing, "started": time.time(),
                            "options": [{"id": i, "text": t, "votes": 0} for i, t in zip(ids, vote["options"])],
                            "closed": 0.0, "expired": False, "final": False}
        self.hub.wake.set()
        return True

    def end(self, only=None):
        """Closes the running vote (the next song, "End vote now", or another vote starting)."""
        with self.lock:
            v = self.current
            if not v or v["final"] or (only is not None and v is not only):
                return
            if not v["closed"]:
                v["closed"] = time.time()
            if not v["expired"]:
                try:
                    self.ask(self.hub.cfg["token"], f"/channels/{v['channel']}/polls/{v['message']}/expire", {})
                    v["expired"] = True
                except Exception as e:
                    self.error = f"Couldn't close the poll in Discord yet: {e}"

    def tick(self):
        """Called by the channel reader: brings the count up to date (and closes the vote with the show)."""
        with self.lock:
            v = self.current
            if not v or v["final"]:
                return
            if v["closed"] or not self.hub.is_open():
                self.end()
            finalized = False
            try:
                message = self.ask(self.hub.cfg["token"], f"/channels/{v['channel']}/messages/{v['message']}")
                results = (message.get("poll") or {}).get("results") or {}
                counts = {c.get("id"): c.get("count", 0) for c in results.get("answer_counts") or []}
                for o in v["options"]:
                    o["votes"] = counts.get(o["id"], 0 if results else o["votes"])
                finalized = bool(results.get("is_finalized"))
                if finalized and not v["closed"]:            # Discord closed it itself (an hour is its limit)
                    v["closed"], v["expired"] = time.time(), True
            except Exception as e:
                if getattr(e, "status", 0) == 404:           # the poll was deleted in Discord
                    self.current = None
                    return
            if v["closed"] and (finalized or time.time() - v["closed"] > FINAL_WAIT_SECS):
                v["final"], v["closed"] = True, time.time()  # the result's time on screen starts now
                self.error = ""

    def running(self) -> bool:
        return bool(self.current and not self.current["final"])

    def snapshot(self) -> "dict | None":
        v = self.current
        if not v:
            return None
        best = max(o["votes"] for o in v["options"])
        return {"id": v["message"], "age": time.time() - v["started"], "question": v["question"], "options": [{"text": o["text"], "votes": o["votes"]} for o in v["options"]],
                "total": sum(o["votes"] for o in v["options"]),
                "ended": bool(v["closed"]), "final": v["final"],
                "winners": [i for i, o in enumerate(v["options"]) if v["final"] and best and o["votes"] == best]}

    def announcing(self) -> bool:
        v = self.current
        return bool(v and not v["closed"] and time.time() - v["started"] < ANNOUNCE_SECS)

    def on_screen(self) -> "dict | None":
        v = self.current
        if not v or (v["final"] and time.time() - v["closed"] > RESULT_SECS):
            return None
        return self.snapshot()
