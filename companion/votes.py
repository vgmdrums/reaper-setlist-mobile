"""
Audience votes. A setlist item marked as a vote posts a Discord poll to the audience channel, and the running count
is shown over the video. The voting itself happens in Discord.

The poll opens during the song before the marked one (a few seconds in, or halfway) and closes as the marked song
starts. It can instead open when the marked song starts, and then closes at the next one. A marked folder ("pick a
cover") offers the songs inside it. If the music goes somewhere else while a poll is open, the poll is cancelled.
While a marked song plays, its poll is kept off the video.

The results region (named "- Results -" unless changed in the controls): put the vote on that folder. As it plays,
the video reveals the winner, and the app then starts the winning song from inside the folder.
"""
import threading, time

DEFAULT_QUESTION = "VOTE FOR THE NEXT SONG NOW! CHECK DISCORD"     # the title in Discord's poll box
OLD_DEFAULT_QUESTION = "What should we play next?"      # saved on items made before; means "no question of my own"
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
    question = str(vote.get("question") or "").strip()[:MAX_QUESTION_LEN]
    return {"question": DEFAULT_QUESTION if question in ("", OLD_DEFAULT_QUESTION) else question,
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


def same_name(a, b) -> bool:
    return " ".join(str(a or "").split()).lower() == " ".join(str(b or "").split()).lower()


def find_item(setlists, item_id: str) -> "dict | None":
    for setlist in setlists if isinstance(setlists, list) else []:
        for item in play_order(setlist.get("items")):
            if item.get("id") == item_id:
                return item
    return None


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
        self.past = {}                           # item id -> the last poll posted for it during this show
        self.reveal = None                       # the result being shown while the results region plays
        self.error = ""

    def clear(self):
        self.current, self.armed, self.playing, self.error, self.reveal = None, None, None, "", None
        self.done.clear()
        self.past.clear()

    def new_show(self):
        self.done.clear()
        self.past.clear()
        self.armed, self.error, self.reveal = None, "", None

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

    @staticmethod
    def belongs(v: dict, here, nxt) -> bool:
        """Is the open poll still the one for where the music is? `here` and `nxt` are (item id, vote) of the song
        starting and of the one after it."""
        for pair in (here, nxt):
            if pair and pair[0] == v["item"]:
                return v["question"] == pair[1]["question"] and [o["text"] for o in v["options"]] == pair[1]["options"]
        return v["when"] == "start"     # opened during its own song: the next song simply ends it

    def cancel(self, v: dict):
        """Takes the poll off the video, to be closed in Discord. Its song can have a new one later."""
        self.current = None
        self.done.discard(v["item"])
        self.past.pop(v["item"], None)
        self.hub.wake.set()

    def over_its_song(self) -> bool:
        """Is the song this poll was for playing now?"""
        v, key = self.current, self.playing
        return bool(v and key and key[0] == v["item"] and self.moves_on(v, key))

    def forget(self, message_id):
        """That poll is closed (or gone): nothing left to do about it after a restart."""
        left = self.hub.cfg.get("open_poll")
        if left and left["message"] == message_id:
            self.hub.cfg["open_poll"] = None
            self.hub.save()

    def close_leftover(self):
        """Closes a poll that nothing is showing: cancelled, or left open when the companion was closed or updated."""
        v, left = self.current, self.hub.cfg.get("open_poll")
        if not left or (v and v["message"] == left["message"]):
            return
        try:
            self.ask(self.hub.cfg["token"], f"/channels/{left['channel']}/polls/{left['message']}/expire", {})
        except Exception as e:
            if getattr(e, "status", 0) not in (400, 401, 403, 404):
                return                                       # couldn't reach Discord: try again shortly
        self.forget(left["message"])

    def ready(self, r: dict) -> bool:
        """Has Discord finished counting (or had long enough to)?"""
        v = r["vote"]
        return v["final"] or v is not self.current or time.time() - r["at"] > FINAL_WAIT_SECS + 2

    @staticmethod
    def decide(r: dict) -> int:
        """The winner, settled once so the video and the music agree. A tie (or no votes): the first listed."""
        if r["winner"] is None:
            counts = [o["votes"] for o in r["vote"]["options"]]
            r["winner"] = counts.index(max(counts))
        return r["winner"]

    def winner_for(self, item_id: str) -> dict:
        """Which song inside the folder to start when its results region ends ({} if there was no vote)."""
        r = self.reveal
        if not r or r["vote"]["item"] != item_id:
            return {}
        name = r["vote"]["options"][self.decide(r)]["text"]
        child = next((i for i, n in enumerate(r["names"])
                      if same_name(str(n or "").strip()[:MAX_CHOICE_LEN], name)), None)
        return {} if child is None else {"child_index": child, "name": name}

    def reveal_on_screen(self) -> "dict | None":
        r = self.reveal
        if not r or not self.ready(r):
            return None
        winner = self.decide(r)
        r.setdefault("shown", time.time())
        options = [{"text": o["text"], "votes": o["votes"]} for o in r["vote"]["options"]]
        return {"id": f"{r['vote']['message']}-{r['at']}", "age": time.time() - r["shown"], "options": options,
                "total": sum(o["votes"] for o in options), "winner": winner}

    def stopped(self):
        self.reveal = None

    def song_started(self, item_id: str, child_index, what: dict, start: float, end: float, results=None) -> bool:
        """The app pressed play (or restart) on a setlist song; `what` is cue()'s answer for it, and `results` the
        names inside the folder when this is the results region. True if the app should ask for a winner at its end."""
        self.reveal = None
        here, nxt = what["here"], what["next"]
        # (a vote on a song inside a folder is known by that song's own id)
        key = (here[0] if here else item_id, -1 if child_index is None else child_index)
        self.playing = key
        v = self.current
        if v and not v["closed"]:
            if not self.belongs(v, here, nxt):
                self.cancel(v)
            elif not (nxt and nxt[0] == v["item"]) and self.moves_on(v, key):
                threading.Thread(target=self.end, args=(v,), daemon=True).start()
        poll = self.past.get(item_id) if results is not None else None
        if poll:
            if poll is self.current and not poll["closed"]:      # (opened during its own song)
                threading.Thread(target=self.end, args=(poll,), daemon=True).start()
            self.armed = None                                    # the next vote waits for the winning song
            self.reveal = {"vote": poll, "names": results, "winner": None, "at": time.time(), "start": start, "end": end}
            return True
        if here and (here[1]["when"] == "start" or what["first"]):        # nothing before it to vote during
            self.post(here[0], {**here[1], "when": "start"})
        self.armed = {"item": nxt[0], "vote": nxt[1], "start": start, "end": end} if nxt else None
        return False

    def watch(self, playing: bool, position: float):
        """Opens the armed vote once the song before it has played long enough."""
        r = self.reveal      # (REAPER moved somewhere else by itself; just after Play it may still report the old spot)
        if r and playing and time.time() - r["at"] > 3 and not r["start"] - 1 <= position <= r["end"] + 1:
            self.reveal = None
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
            self.close_leftover()
            cfg = self.hub.cfg
            body = {"poll": {"question": {"text": vote["question"]},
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
            self.past[item_id] = self.current
            self.hub.cfg["open_poll"] = {"channel": cfg["channel_id"], "message": message["id"]}
            self.hub.save()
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
                    self.forget(v["message"])
                except Exception as e:
                    self.error = f"Couldn't close the poll in Discord yet: {e}"

    def tick(self):
        """Called by the channel reader: brings the count up to date (and closes the vote with the show)."""
        with self.lock:
            self.close_leftover()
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
                    self.forget(v["message"])
            except Exception as e:
                if getattr(e, "status", 0) == 404:           # the poll was deleted in Discord
                    self.current = None
                    self.forget(v["message"])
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
