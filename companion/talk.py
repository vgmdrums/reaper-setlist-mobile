"""Private voice channel: whatever is typed in one (private) Discord channel is spoken (Windows voice, Microsoft David by
default) and played through REAPER on a track of your choice (the same way the announcer can play on a track).

The channel is chosen in the audience controls. Messages typed before the feature was switched on, or before the app
started, are never spoken; only new ones, in order, one after the other.
"""
import array, math, os, re, threading, time, wave

import announcer

DEFAULTS = {"enabled": False, "guild_id": "", "channel_id": "", "channel_name": "", "private": None,
            "track": "Announcer", "voice": "Microsoft David", "rate": 1.0, "volume": 1.0,
            "character": True, "corner": "right", "lag": 0.0, "size": 1.0, "lead": 1.0}
MAX_CHARS = 400
MAX_QUEUE = 8
ENV_FPS = 30
CORNERS = ("right", "left")


def envelope(path: str, fps: int = ENV_FPS) -> list:
    """How loud the voice is, fps times a second, 0..1 (the character's jaw follows this). [] if it can't be read."""
    try:
        with wave.open(path, "rb") as w:
            ch, width, rate, n = w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()
            raw = w.readframes(n)
        if width != 2 or not n:
            return []
        pcm = array.array("h"); pcm.frombytes(raw[: len(raw) // 2 * 2])
        if ch > 1:
            pcm = pcm[::ch]                                  # first channel is enough for loudness
        win = max(1, rate // fps)
        out = []
        for i in range(0, len(pcm) - win + 1, win):
            seg = pcm[i:i + win]
            out.append(math.sqrt(sum(v * v for v in seg) / win))
        if not out:
            return []
        ref = sorted(out)[int(len(out) * 0.95)] or max(out) or 1.0     # the loud syllables reach 1, the rest follow
        return [round(min(1.0, v / ref), 2) for v in out]
    except Exception:
        return []


def clean_text(text: str) -> str:
    """What is said: no links, mention tags or custom-emoji codes."""
    text = re.sub(r"https?://\S+", " link ", text or "")
    text = re.sub(r"<a?:(\w+):\d+>", r" \1 ", text)            # custom emoji -> its name
    text = re.sub(r"<(?:@[!&]?|#)\d+>", " ", text)
    text = re.sub(r"[*_~`|>]+", "", text)
    return " ".join(text.split())[:MAX_CHARS]


def normalize(raw) -> dict:
    cfg = dict(DEFAULTS)
    if isinstance(raw, dict):
        for k, d in DEFAULTS.items():
            v = raw.get(k)
            if isinstance(d, bool) and isinstance(v, bool):
                cfg[k] = v
            elif isinstance(d, float) and isinstance(v, (int, float)) and not isinstance(v, bool):
                cfg[k] = float(v)
            elif isinstance(d, str) and isinstance(v, str):
                cfg[k] = v
        if raw.get("private") in (True, False):
            cfg["private"] = raw["private"]
    if cfg["corner"] not in CORNERS:
        cfg["corner"] = "right"
    cfg["lag"] = max(-0.5, min(1.5, cfg["lag"]))
    cfg["size"] = max(0.5, min(2.5, cfg["size"]))
    cfg["lead"] = max(0.0, min(10.0, cfg["lead"]))
    cfg["rate"] = max(0.5, min(2.0, cfg["rate"]))
    cfg["volume"] = max(0.0, min(1.0, cfg["volume"]))
    cfg["track"] = (cfg["track"] or announcer.TRACK_NAME).strip()[:80]
    return cfg


class Talk:
    def __init__(self, hub, discord, from_a_person):
        self.hub, self.discord, self.from_a_person = hub, discord, from_a_person
        self.last = None                    # id of the newest message already seen in the channel (None: not read yet)
        self.chan = ""
        self.queue = []
        self.cv = threading.Condition()
        self.wake = threading.Event()       # set when the push connection has something for the channel
        self.error = ""
        self.spoken = 0
        self.timing = ""                    # how long the last line took, step by step (shown in the controls)
        self.on_screen = False              # BT Jones is up

    def cfg(self) -> dict:
        return self.hub.cfg["talk"]

    def start(self):
        threading.Thread(target=self._poll, daemon=True, name="talk-poll").start()
        threading.Thread(target=self._speak, daemon=True, name="talk-speak").start()

    def _poll(self):
        while True:
            self.wake.wait(1.2)
            self.wake.clear()
            try:
                c, token = self.cfg(), self.hub.cfg["token"]
                if not (c["enabled"] and c["channel_id"] and token):
                    self.last = None        # switched off: start afresh (nothing old is read) when it comes back on
                    continue
                announcer.warm_voice(c["voice"], c["rate"])
                if c["channel_id"] != self.chan:
                    self.chan, self.last = c["channel_id"], None
                batch = self._new_messages(c["channel_id"], token)
                if self.last is None:       # first look: remember where the channel is up to
                    self.last = max((m["id"] for m in batch), key=int, default="0")
                    self.error = ""
                    continue
                for m in sorted(batch, key=lambda m: int(m["id"])):
                    self.last = m["id"]
                    if not self.from_a_person(m):
                        continue
                    text = clean_text(m.get("content") or "")
                    if text:
                        with self.cv:
                            if len(self.queue) < MAX_QUEUE:
                                self.queue.append((text, time.time()))
                            self.cv.notify()
                self.error = ""
            except Exception as e:
                self.error = str(e)
                time.sleep(5)

    def _new_messages(self, channel: str, token: str) -> list:
        """What may be new in the channel. With the push connection up this asks Discord nothing."""
        if self.hub.gateway.live:
            batch = self.hub.channel_messages(channel)[0]
            return [m for m in batch if self.last is None or int(m["id"]) > int(self.last)]
        return self.discord(token, f"/channels/{channel}/messages?limit=20" + (f"&after={self.last}" if self.last else ""))

    def _show(self, act: str, **extra):
        if self.cfg().get("character"):
            self.hub.emit({"type": "bt", "act": act, "corner": self.cfg()["corner"], "size": self.cfg()["size"], **extra})

    def _speak(self):
        while True:
            with self.cv:
                while not self.queue:
                    self.cv.wait()
                text, heard = self.queue.pop(0)
            c = self.cfg()
            if not c["enabled"]:
                continue
            path = None
            try:
                waited = time.time() - heard              # (behind the line before it, if any)
                t0 = time.time()
                path = announcer.render_voice(text, c["voice"], c["rate"])
                if not path:
                    self.error = "Windows could not make the voice"
                    continue
                secs = announcer.wav_seconds(path)
                env = envelope(path)
                made = time.time() - t0
                pause = 0.0
                # He pops out once the voice is READY, so he stands there for exactly the chosen time before talking
                # (none when he is already up from the line before).
                if c["character"] and not self.on_screen:
                    self._show("in")
                    self.on_screen = True
                    pause = c["lead"]
                    time.sleep(pause)
                t1 = time.time()
                result = announcer.wait_status(announcer.send_track(path, c["track"], c["volume"]))
                reaper = time.time() - t1
                self.timing = (f"voice made in {made:.1f} s, waited {pause:.1f} s on screen, "
                               f"REAPER started it in {reaper:.1f} s" + (f" (queued {waited:.1f} s)" if waited > 1.5 else ""))
                print(f"[talk] {self.timing}")
                if result["ok"]:
                    self.error, self.spoken = "", self.spoken + 1
                    self._show("speak", env=env, fps=ENV_FPS, lag=c["lag"], secs=round(secs, 2), text=text)
                else:
                    self.error = result["msg"]
                time.sleep(secs + 0.3)      # one after the other: the next doesn't cut this one off
            except Exception as e:
                self.error = str(e)
            finally:
                if path:
                    try:
                        os.remove(path)     # (said once: nothing to keep)
                    except OSError:
                        pass
                with self.cv:
                    idle = not self.queue
                if idle:
                    self._show("out")
                    self.on_screen = False
