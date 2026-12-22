"""
The set runs HERE, on the PC.

Phones, tablets and browser windows only ask for things (play this, stop) and show what's going on. Which song comes
next, loops, key command folders, soundcheck stops and the vote results region are all decided by this module, so a
device that drops off the Wi-Fi changes nothing about the show.

`Sequencer.tick()` is given REAPER's state many times a second and answers with what to do now (or None):
    {"do": "play", "item_id", "child", "sub", "sub_choice"}
    {"do": "winner", "item_id"}
    {"do": "loop", "pos"}
    {"do": "stop", "ended": bool}       (ended: the set is over, nothing is current any more)

The TIE BREAKER: a list of regions saved per REAPER project, offered as the last choice of every song choice. A "play"
action with "tie": k is its k-th song; after the last one the set goes back to the choice it was started from
("after_tie") to wait for a pick again. A tie breaker song marked "infiniteLoop" repeats until somebody presses Next. The arrows / Next / Prev move between its songs, never to another setlist song.
"""
import json
import os
import time

AUTO_LEAD = 0.08         # move on this long before the region's end (the bridge acts on its next cycle, ~30 ms)
LOOP_LEAD = 0.3          # a loop seeks early, before REAPER can stop at the region's end
SOUNDCHECK_LEAD = 0.15


# ── regions ──────────────────────────────────────────────────────────────────
def _name(value) -> str:
    return " ".join(str(value or "").split()).lower()


def find_region(item: dict, regions: list) -> "dict | None":
    """The region a setlist entry stands for, however REAPER's regions have been moved or reordered since. By the
    region's own identity (GUID, then REAPER's region number), never by where it sits in the list. Same rules as
    findRegion() in the web app's setlistTree.js."""
    if not item or not regions:
        return None
    guid, rid = item.get("guid"), item.get("rid")
    if guid:
        hit = next((r for r in regions if r.get("guid") == guid), None)
        if hit:
            return hit
    name = _name(item.get("name"))
    if rid is not None:
        hit = next((r for r in regions if r.get("rid") == rid and _name(r.get("name")) == name), None)
        if hit:
            return hit
    named = [r for r in regions if name and _name(r.get("name")) == name]
    if named:
        hit = next((r for r in named if r.get("id") == item.get("region_id")), None)
        if hit:
            return hit
        was = item.get("start")
        return min(named, key=lambda r: abs(r.get("start", 0) - was)) if was is not None else named[0]
    # the region was renamed: its number still says which it is. (With a GUID that didn't match, the number alone
    # proves nothing: REAPER gives a deleted region's number to the next new one.)
    if rid is not None and not (guid and any(r.get("guid") for r in regions)):
        hit = next((r for r in regions if r.get("rid") == rid), None)
        if hit:
            return hit
    return next((r for r in regions if r.get("id") == item.get("region_id")), None)


# ── the setlist tree (mirrors setlistTree.js) ────────────────────────────────
def play_order(items, soundcheck: bool = False) -> list:
    """[(item, is it a soundcheck song)] in playing order: sections opened up, switched-off ones left out."""
    out = []
    for node in items or []:
        if node.get("isContainer"):
            if not node.get("disabled"):
                out.extend(play_order(node.get("children"), soundcheck or bool(node.get("isSoundcheck"))))
        else:
            out.append((node, soundcheck))
    return out


def sequence(node) -> list:
    if not node:
        return []
    if not node.get("isContainer"):
        return [node]
    out = []
    for child in node.get("children") or []:
        if not (child.get("isContainer") and child.get("disabled")):
            out.extend(sequence(child))
    return out


def _at(items, index):
    return items[index] if isinstance(index, int) and 0 <= index < len(items) else None


def target_of(item: dict, child: int, sub: int = 0, sub_choice: int = -1):
    """The song that is playing: the item itself, or its choice (and the song inside that choice)."""
    if not item or child is None or child < 0:
        return item
    choice = _at(item.get("children") or [], child)
    if not choice:
        return item
    if not choice.get("isContainer"):
        return choice
    songs = sequence(choice)
    if not songs:
        return None
    at = songs[min(max(0, sub or 0), len(songs) - 1)]
    if at.get("isFolder") and sub_choice >= 0:
        return _at(at.get("children") or [], sub_choice) or at
    return at


def locate(setlists, item_id: str, setlist_id: str = None):
    """(setlist, playing order, position in it) for a top-level playing entry, or None."""
    lists = [s for s in setlists or [] if isinstance(s, dict)]
    lists.sort(key=lambda s: s.get("id") != setlist_id)          # the one it was started from, first
    for setlist in lists:
        order = play_order(setlist.get("items"))
        for i, (item, _) in enumerate(order):
            if item.get("id") == item_id:
                return setlist, order, i
    return None


# ── the run of the show ──────────────────────────────────────────────────────
def tie_songs(entries, regions) -> list:
    """[(entry, region)] of the tie breaker as REAPER has it now; entries whose region is gone are left out."""
    found = ((entry, find_region(entry, regions)) for entry in entries or [] if isinstance(entry, dict))
    return [(entry, region) for entry, region in found if region]


class Sequencer:
    def __init__(self, setlists_fn, state_file=None, tie_fn=None):
        self.setlists = setlists_fn          # () -> the saved setlists
        self.tie_entries = tie_fn or (lambda project: [])     # (project path) -> its tie breaker
        self._state_file = state_file        # (a path, or a function giving it) remembers what is playing over a restart
        self.now = None

    @property
    def state_file(self):
        return self._state_file() if callable(self._state_file) else self._state_file

    # what a device asked for
    def started(self, item_id, child, sub, sub_choice, start, end, setlist_id=None, proj_path="", results=False,
                tie=None):
        """A setlist song was started. Anything else REAPER is asked to play goes through clear()."""
        self.now = {"item_id": item_id, "child": -1 if child is None else child, "sub": sub or 0,
                    "sub_choice": -1 if sub_choice is None else sub_choice, "start": start, "end": end,
                    "setlist_id": setlist_id, "proj_path": proj_path, "results": bool(results), "tie": tie}
        self._arm(time.monotonic())
        self._remember()

    def set_results(self, results: bool):
        if self.now:
            self.now["results"] = bool(results)
            self._remember()

    def clear(self):
        self.now = None
        self._remember()

    def _arm(self, t):
        self.t0 = t
        self.confirmed = False       # REAPER has been seen inside the new song
        self.fired = False           # its end has been dealt with
        self.last = None             # (time, position) while playing

    def _remember(self):
        if not self.state_file:
            return
        try:
            if self.now is None:
                if os.path.exists(self.state_file):
                    os.remove(self.state_file)
            else:
                with open(self.state_file, "w", encoding="utf-8") as f:
                    json.dump({**self.now, "saved": time.time()}, f)
        except OSError:
            pass

    def restore(self, state: dict) -> bool:
        """After the app restarts mid-show: carry on, if REAPER is still playing the song we were on."""
        try:
            with open(self.state_file, "r", encoding="utf-8") as f:
                saved = json.load(f)
        except (OSError, ValueError, TypeError):
            return False
        pos = state.get("position", 0.0)
        if (not state.get("is_playing") or time.time() - saved.pop("saved", 0) > 3600
                or saved.get("proj_path") != state.get("proj_path", "")
                or not saved.get("start", 0) <= pos < saved.get("end", 0)):
            return False
        self.now = saved
        self._arm(time.monotonic() - (pos - saved["start"]))
        return True

    # what is playing, looked up fresh each time (the setlist may have been edited, a region moved)
    def _context(self, regions):
        n = self.now
        found = locate(self.setlists(), n["item_id"], n.get("setlist_id"))
        if not found:
            return None
        setlist, order, i = found
        item, soundcheck = order[i]
        active = target_of(item, n["child"], n["sub"], n["sub_choice"])
        if not active:
            return None
        region = find_region(active, regions)
        if n.get("tie") is not None:                      # a tie breaker song is playing
            songs = tie_songs(self.tie_entries(n.get("proj_path", "")), regions)
            song = _at(songs, n["tie"])
            active, region = ({}, None) if not song else (song[0], song[1])
            soundcheck = False
        start = region["start"] if region else active.get("start", n["start"])
        end = region["end"] if region else active.get("end", n["end"])
        return {"setlist": setlist, "order": order, "i": i, "item": item, "soundcheck": soundcheck,
                "active": active, "start": start, "end": end}

    def tick(self, state: dict, t: float = None):
        n = self.now
        if not n:
            return None
        t = time.monotonic() if t is None else t
        if state.get("proj_path", "") != n.get("proj_path", ""):
            self.clear()                                  # another project was opened
            return None
        ctx = self._context(state.get("regions") or [])
        if not ctx or ctx["end"] is None or ctx["start"] is None or ctx["end"] <= ctx["start"]:
            return None
        item, active, start, end = ctx["item"], ctx["active"], ctx["start"], ctx["end"]
        children = item.get("children") or []
        tie = n.get("tie")
        results = tie is None and n["child"] == -1 and n["results"] and bool(children)
        loops = bool(active.get("infiniteLoop"))
        lead = LOOP_LEAD if (loops or results) else SOUNDCHECK_LEAD if ctx["soundcheck"] else AUTO_LEAD

        pos = state.get("position", 0.0)
        playing, paused = bool(state.get("is_playing")), bool(state.get("is_paused"))
        inside = start - 0.05 <= pos < end - lead

        # Somebody moved REAPER's cursor somewhere else (working in the project): leave REAPER alone until it is
        # back in this song. Playback simply running on, however late we look, is not that.
        if playing and self.last:
            moved, passed = pos - self.last[1], t - self.last[0]
            if (moved < -0.5 or moved > passed * 2 + 0.75) and not (start - 0.5 <= pos <= end + 0.1):
                self.confirmed = False
        previous, self.last = self.last, ((t, pos) if playing else self.last)

        if not self.confirmed:
            # for a moment after a song change REAPER still reports the old place: wait until it is where a song
            # that has just started would be
            elapsed = t - self.t0
            if playing and inside and (pos - start <= elapsed * 1.5 + 0.5 or elapsed > 5):
                self.confirmed = True
            return None
        if self.fired:
            if inside:
                self.fired = False
            return None

        ended = playing and pos >= end - lead
        if not playing and not paused and previous and previous[1] >= end - max(lead, 0.3):
            ended = True                                  # REAPER stopped by itself at the end (end of the project)
        if not ended:
            return None
        self.fired = True

        def play(child, sub=0, sub_choice=-1, item_id=None):
            return {"do": "play", "item_id": item_id or item["id"], "child": child, "sub": sub,
                    "sub_choice": sub_choice, "setlist_id": ctx["setlist"].get("id")}

        def next_song():
            after = _at(ctx["order"], ctx["i"] + 1)
            return play(-1, item_id=after[0]["id"]) if after else {"do": "stop", "ended": True}

        if tie is not None:
            if loops:
                self._arm(t)
                return {"do": "loop", "pos": start}
            return self.tie_step(state.get("regions") or [])
        if results:                                       # the results region plays once, then the winner
            return {"do": "winner", "item_id": item["id"]}
        if loops:
            self._arm(t)
            return {"do": "loop", "pos": start}
        if ctx["soundcheck"]:
            return {"do": "stop", "ended": False}

        child = n["child"]
        if item.get("isFolder") and child == -1 and children:
            # a key command folder waits for a pick; another folder plays its selected song
            return None if item.get("keycommand") else play(item.get("selectedChildIdx") or 0)
        if child >= 0:
            choice = _at(children, child)
            songs = sequence(choice) if choice and choice.get("isContainer") else []
            here = _at(songs, n["sub"])
            if here and here.get("isFolder") and n["sub_choice"] == -1 and here.get("children"):
                if here.get("keycommand"):
                    return None
                return play(child, n["sub"], here.get("selectedChildIdx") or 0)
            if choice and choice.get("isContainer") and n["sub"] + 1 < len(songs):
                return play(child, n["sub"] + 1)
            return next_song()
        if ctx["setlist"].get("autoAdvance", True):
            return next_song()
        return {"do": "stop", "ended": False}

    def tie_step(self, regions: list, by: int = 1):
        """The tie breaker song one on (by=1) or one back (by=-1) from the one playing; on from the last is back to the
        choice. None when no tie breaker is playing, or there is nothing before the first. (On from a song is also the
        only way out of one that loops.)"""
        n = self.now
        if not n or n.get("tie") is None or (by < 0 and n["tie"] <= 0):
            return None
        at = n["tie"] + (1 if by > 0 else -1)
        more = at < len(tie_songs(self.tie_entries(n.get("proj_path", "")), regions))
        action = {"do": "play", "item_id": n["item_id"], "child": n["child"], "sub": n["sub"],
                  "sub_choice": n["sub_choice"], "setlist_id": n.get("setlist_id")}
        action.update({"tie": at} if more else {"after_tie": True})
        return action

    def song(self, action: dict, regions: list, proj_path: str = ""):
        """For a "play" action: what to start, {"start", "end", "name", "region_id"} or None."""
        found = locate(self.setlists(), action["item_id"], action.get("setlist_id"))
        if not found:
            return None
        _, order, i = found
        if action.get("tie") is not None:
            song = _at(tie_songs(self.tie_entries(proj_path), regions), action["tie"])
            if not song:
                return None
            region = song[1]
            return {"start": region["start"], "end": region["end"], "name": region.get("name") or "",
                    "region_id": region.get("id") or ""}
        target = target_of(order[i][0], action["child"], action["sub"], action["sub_choice"])
        if not target:
            return None
        region = find_region(target, regions)
        if region:
            return {"start": region["start"], "end": region["end"], "name": region.get("name") or "",
                    "region_id": region.get("id") or ""}
        if target.get("start") is None or target.get("end") is None:
            return None
        return {"start": target["start"], "end": target["end"], "name": target.get("name") or "",
                "region_id": target.get("region_id") or ""}

    def selected_child(self, item_id: str) -> int:
        found = locate(self.setlists(), item_id, (self.now or {}).get("setlist_id"))
        return (found[1][found[2]][0].get("selectedChildIdx") or 0) if found else 0
