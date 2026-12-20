"""
Audience votes. A choose-your-own (key command) folder, or a setlist item marked as a vote, posts a numbered list to the audience channel; the audience types
1, 2, 3… in the chat, the numbers are counted here and the running count is shown over the video. (Discord's own
polls were tried and dropped: too fiddly for a live crowd.)

Voting opens during the song before the marked one (a few seconds in, or halfway), with the "vote now" notice on
screen, and closes as the marked song starts; only numbers typed in between count, one per person (the latest).
It can instead open when the marked song starts, and then closes at the next one. A marked folder ("pick a cover")
offers the songs inside it. If the music goes somewhere else while voting is open, the vote is cancelled.
The count stays on screen while voting is open and while the marked song plays.

In a "choose your own song" folder (a song is picked by key), the picked song is the song before the next one: the
folder's own waiting loop is not, and posts nothing. Playing the song before again after its vote has closed starts
a new one; while it's open, the same one stays.

The results region (named "- Results -" unless changed in the controls): put the vote on that folder. When the region
ends, the app starts the winning song from inside the folder.
"""
import re, threading, time

# headings saved on items by earlier versions: they get the "up next" one, like an empty heading
OLD_DEFAULT_QUESTIONS = ("What should we play next?", "VOTE FOR THE NEXT SONG NOW! CHECK DISCORD",
                         "VOTE FOR THE NEXT SONG NOW!")
MAX_CHOICES, MAX_CHOICE_LEN, MAX_QUESTION_LEN = 10, 55, 200
RESULT_SECS = 20            # after "End vote now", how long the result stays up
FINAL_WAIT_SECS = 3         # after closing, time for the last numbers to be read
ANNOUNCE_SECS = 8           # how long "vote now" fills the screen when a vote opens
NUMBERS = [f"{n}\ufe0f\u20e3" for n in range(1, 10)] + ["\U0001F51F"]        # 1️⃣ … 9️⃣ 🔟
CLOSED_NOTE = "\n\n**\U0001F512 VOTING IS CLOSED**"
DISCORD_EPOCH_MS = 1420070400000


def up_next(choices: list) -> str:
    """The heading of the notice and of the Discord message: "UP NEXT: A OR B?"."""
    text = f"UP NEXT: {', '.join(choices[:-1])} OR {choices[-1]}?"
    return text if len(text) <= 80 else "UP NEXT: WHICH SONG?"       # (the choices are listed underneath anyway)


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
    return {"question": up_next(choices[:MAX_CHOICES]) if question in ("", *OLD_DEFAULT_QUESTIONS) else question,
            "options": choices[:MAX_CHOICES], "folder": bool(vote.get("folder")),
            # "before": halfway through the song before; "early": `after` seconds into it; "start": as it starts
            "when": when if when in ("start", "early") else "before",
            "after": min(300, max(1, number("after", 10)))}


def message_text(question: str, options: list) -> str:
    """The message the audience reads."""
    def plain(text):
        return re.sub(r"([\\*_~`|>\[\]])", r"\\\1", " ".join(text.split()))
    lines = [f"# {plain(question)}", "**Type a number in this chat to vote:**", ""]
    lines += [f"## {NUMBERS[i]}  {plain(name)}" for i, name in enumerate(options)]
    lines += ["", "-# One vote each. Send another number to change it."]
    return "\n".join(lines)


def ballot(text: str) -> int:
    """The number someone voted for, if that is all their message says (0 otherwise)."""
    s = (text or "").strip().replace("\ufe0f", "").replace("\u20e3", "")
    if s == "\U0001F51F":
        return 10
    found = re.fullmatch(r"#?\s*(\d{1,2})\s*[!.)]*", s)
    number = int(found.group(1)) if found else 0
    return number if 1 <= number <= MAX_CHOICES else 0


def play_order(items) -> list:
    """The setlist as it plays: sections opened up (sections can be inside sections), switched-off sections left out."""
    out = []
    for item in items or []:
        if item.get("isContainer"):
            if not item.get("disabled"):
                out.extend(play_order(item.get("children")))
        else:
            out.append(item)
    return out


def vote_of(item: dict) -> "dict | None":
    """The item's vote. A folder's choices are the songs inside it, whatever was typed before. A choose-your-own
    (key command) folder is a vote without being marked: it opens a few seconds into the song before."""
    vote = item.get("vote")
    if not isinstance(vote, dict):
        if not (item.get("isFolder") and item.get("keycommand")):
            return None
        vote = {"when": "early", "after": 10}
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
    it when voting for that one should open during this one, "first" whether nothing comes before it, "chooser"
    whether it is a choose-your-own folder, "waiting" whether that folder's loop is playing, nothing picked yet."""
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
        chooser = bool(item.get("keycommand") and kids)
        return {"here": here, "first": at == 0, "chooser": chooser, "waiting": chooser and not picked,
                "next": (after.get("id"), upcoming) if upcoming and upcoming["when"] != "start" else None}
    return {"here": None, "first": False, "next": None, "chooser": False, "waiting": False}


class Votes:
    def __init__(self, hub, ask):
        self.hub, self.ask = hub, ask            # ask(token, path, body=None, method=None): Discord's REST API
        self.lock = threading.RLock()            # one vote is opened, counted or closed at a time
        self.current = None
        self.done = set()                        # items that have had their vote during this show
        self.armed = None                        # the next song's vote, waiting for its moment
        self.playing = None                      # (item id, child) of the song the app last started
        self.past = {}                           # item id -> the last vote run for it during this show
        self.results = None                      # the vote to read while the results region plays
        self.error = ""

    def clear(self):
        self.current, self.armed, self.playing, self.error, self.results = None, None, None, "", None
        self.done.clear()
        self.past.clear()

    def new_show(self):
        self.done.clear()
        self.past.clear()
        self.armed, self.error, self.results = None, "", None

    def stopped(self):
        self.playing = None

    def post(self, item_id: str, vote: dict):
        """Posts the item's vote, unless it has one already (so pause, resume or a restart don't post it twice)."""
        if not (self.hub.configured() and self.hub.is_open()) or item_id in self.done:
            return
        v = self.current
        if v and v["item"] == item_id and not v["closed"]:      # it is open already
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
        """Is the open vote still the one for where the music is? `here` and `nxt` are (item id, vote) of the song
        starting and of the one after it."""
        for pair in (here, nxt):
            if pair and pair[0] == v["item"]:
                return v["question"] == pair[1]["question"] and [o["text"] for o in v["options"]] == pair[1]["options"]
        return v["when"] == "start"     # opened during its own song: the next song simply ends it

    def cancel(self, v: dict):
        """Takes the vote off the video, to be marked closed in Discord. Its song can have a new one later."""
        self.current = None
        self.done.discard(v["item"])
        self.past.pop(v["item"], None)
        self.hub.wake.set()

    def count(self, message: dict, voter: bool = True) -> bool:
        """Takes a chat message as a vote if it is one: a number on the list, typed while voting was open.
        True when it is (it then stays off the on-screen chat). `voter`: from a person who isn't blocked."""
        with self.lock:
            v = self.current
            number = ballot(message.get("content"))
            if not v or not 1 <= number <= len(v["options"]):
                return False
            sent = int(message["id"])              # Discord's ids run with time, so they say when it was typed
            if sent <= int(v["message"]) or (v["cutoff"] and sent >= v["cutoff"]):
                return False
            if voter and not v["final"]:
                user = message["author"]["id"]
                if sent >= v["ballots"].get(user, (0, 0))[0]:
                    v["ballots"][user] = (sent, number - 1)
                    picks = [choice for _, choice in v["ballots"].values()]
                    for i, o in enumerate(v["options"]):
                        o["votes"] = picks.count(i)
            return True

    def _closed_message(self, left: dict) -> bool:
        """Marks a vote's message as closed. False if Discord couldn't be reached (to be tried again)."""
        try:
            self.ask(self.hub.cfg["token"], f"/channels/{left['channel']}/messages/{left['message']}",
                     {"content": left["text"] + CLOSED_NOTE, "allowed_mentions": {"parse": []}}, "PATCH")
        except Exception as e:
            if getattr(e, "status", 0) not in (400, 401, 403, 404):
                return False                                   # (deleted and the like: nothing left to mark)
        return True

    def forget(self, message_id):
        """That vote is marked closed: nothing left to do about it after a restart."""
        left = self.hub.cfg.get("open_vote")
        if left and left["message"] == message_id:
            self.hub.cfg["open_vote"] = None
            self.hub.save()

    def close_leftover(self):
        """Closes a vote that nothing is showing: cancelled, or left open when the companion was closed or updated."""
        v, left = self.current, self.hub.cfg.get("open_vote")
        if not left or (v and v["message"] == left["message"]):
            return
        if self._closed_message(left):
            self.forget(left["message"])

    def winner_for(self, item_id: str) -> dict:
        """Which song inside the folder to start now that its results region is over ({} if there was no vote).
        Settled once, so every device starts the same one. A tie (or no votes): the first listed."""
        r = self.results
        if not r or r["vote"]["item"] != item_id:
            return {}
        if r["winner"] is None:
            counts = [o["votes"] for o in r["vote"]["options"]]
            r["winner"] = counts.index(max(counts))
        name = r["vote"]["options"][r["winner"]]["text"]
        child = next((i for i, n in enumerate(r["names"])
                      if same_name(str(n or "").strip()[:MAX_CHOICE_LEN], name)), None)
        return {} if child is None else {"child_index": child, "name": name}

    def song_started(self, item_id: str, child_index, what: dict, start: float, end: float, results=None) -> bool:
        """The app pressed play (or restart) on a setlist song; `what` is cue()'s answer for it, and `results` the
        names inside the folder when this is the results region. True if the app should ask for a winner at its end."""
        self.results = None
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
        vote = self.past.get(item_id) if results is not None else None
        if vote:
            if vote is self.current and not vote["closed"]:      # (opened during its own song)
                threading.Thread(target=self.end, args=(vote,), daemon=True).start()
            self.armed = None                                    # the next vote waits for the winning song
            self.results = {"vote": vote, "names": results, "winner": None}
            return True
        # Nothing before it to vote during: post as it starts. Not for a choose-your-own folder's own vote, though:
        # picking a song would end it straight away.
        own_chooser = bool(here and what["chooser"] and here[0] == item_id)
        if here and (here[1]["when"] == "start" or what["first"]) and not own_chooser:
            self.post(here[0], {**here[1], "when": "start"})
        arm = nxt and not what["waiting"]          # a short loop waiting for a key isn't the song to vote during
        if arm:                                    # back to the song before a finished vote: it gets a new one
            last = self.past.get(nxt[0])
            if last and last["closed"]:
                self.done.discard(nxt[0])
        self.armed = {"item": nxt[0], "vote": nxt[1], "start": start, "end": end} if arm else None
        return False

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
            self.close_leftover()
            cfg = self.hub.cfg
            text = message_text(vote["question"], vote["options"])
            try:
                message = self.ask(cfg["token"], f"/channels/{cfg['channel_id']}/messages",
                                   {"content": text, "allowed_mentions": {"parse": []}})
            except Exception as e:
                self.done.discard(item_id)                   # so it can be tried again
                if getattr(e, "status", 0) == 403:
                    self.error = (f"The bot isn't allowed to post in #{cfg['channel_name']}. In Discord, give it "
                                  "Send Messages (or add it again with the Add bot link).")
                else:
                    self.error = f"Couldn't post the vote: {e}"
                return False
            self.error = ""
            self.done.add(item_id)
            self.current = {"channel": cfg["channel_id"], "message": message["id"], "text": text,
                            "question": vote["question"], "item": item_id, "folder": vote["folder"],
                            # posted during its own song (Send now): that song can't be what ends it
                            "when": "start" if (self.playing or ("",))[0] == item_id else vote["when"],
                            "during": self.playing, "started": time.time(),
                            "options": [{"text": t, "votes": 0} for t in vote["options"]],
                            "ballots": {}, "cutoff": 0, "closed": 0.0, "marked": False, "final": False}
            self.past[item_id] = self.current
            cfg["open_vote"] = {"channel": cfg["channel_id"], "message": message["id"], "text": text}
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
                # the id a message typed right now would get, going by Discord's clock rather than this PC's
                posted = (int(v["message"]) >> 22) + DISCORD_EPOCH_MS
                now = posted + int((v["closed"] - v["started"]) * 1000)
                v["cutoff"] = (now - DISCORD_EPOCH_MS) << 22
            if not v["marked"] and self._closed_message({"channel": v["channel"], "message": v["message"],
                                                         "text": v["text"]}):
                v["marked"] = True
                self.forget(v["message"])

    def tick(self):
        """Called by the channel reader, after it has counted what's new: closes and settles the vote."""
        with self.lock:
            self.close_leftover()
            v = self.current
            if not v or v["final"]:
                return
            if v["closed"] or not self.hub.is_open():
                self.end()
            if v["closed"] and time.time() - v["closed"] > FINAL_WAIT_SECS:
                v["final"], v["closed"] = True, time.time()
                self.error = ""

    def running(self) -> bool:
        return bool(self.current and not self.current["final"])

    def snapshot(self) -> "dict | None":
        v = self.current
        if not v:
            return None
        best = max(o["votes"] for o in v["options"])
        return {"id": v["message"], "age": time.time() - v["started"], "question": v["question"],
                "options": [{"text": o["text"], "votes": o["votes"]} for o in v["options"]],
                "total": sum(o["votes"] for o in v["options"]),
                "ended": bool(v["closed"]), "final": v["final"],
                "winners": [i for i, o in enumerate(v["options"]) if v["final"] and best and o["votes"] == best]}

    def announcing(self) -> bool:
        v = self.current
        return bool(v and not v["closed"] and time.time() - v["started"] < ANNOUNCE_SECS)

    def on_screen(self) -> "dict | None":
        """The count over the video: while voting is open, and while the voted song (or a song inside it) plays."""
        v = self.current
        if not v:
            return None
        song = self.playing
        if (not v["closed"] or (song and song[0] == v["item"])
                # "End vote now" during the song before: the result stays a moment
                or (song == v["during"] and time.time() - v["closed"] <= RESULT_SECS)):
            return self.snapshot()
        return None
