"""Announcer: says the name of each song as it starts, in a Windows voice (Microsoft Mark by default), out of the output you
pick (any output of your interface).

* What is said: the text you set for that REGION (right-click a song in Edit mode -> Announcer text...), else the
  region's name. The text belongs to the region NAME, so it is the same in every setlist and every project.
* The voice is Windows' own "OneCore" speech (Settings -> Time & language -> Speech), made by a PowerShell call (no extra
  install) into a .wav. Generating a voice takes ~1 s, so every region's announcement is made AHEAD of time (in the
  background, one PowerShell run for all of them) and kept in a cache: when a song starts, it plays at once.
* Where it goes: a Windows output (through PortAudio), or THROUGH REAPER (the bridge plays the .wav on any output of the
  audio device REAPER has open - an interface's channels beyond what Windows lists, mono outputs, ASIO - or on a REAPER
  track named "Announcer", with that track's fader/FX/routing; needs the SWS extension).
"""
import array, base64, hashlib, json, os, queue, subprocess, sys, threading, time, uuid, wave

import pairing

DEFAULTS = {"enabled": False, "voice": "Microsoft Mark", "rate": 1.0, "volume": 1.0, "prefix": "", "device": ""}
TRACK_NAME = "Announcer"
BRIDGE_MIN = 12                      # the bridge version that can play the announcement (genius_bridge.lua)

_lock = threading.Lock()
_play_gen = 0                        # a newer announcement cuts the older one off
_voices_cache: list = []
_pcm_cache: dict = {}                # (wav, rate, channels, volume) -> bytes ready for the output device
_render_lock = threading.Lock()      # one voice generation at a time

# Set by main.py: how to reach the REAPER bridge (send a request file / read its state).
bridge_send = None                   # fn(payload: dict) -> bool
bridge_state = None                  # fn() -> dict

_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0


def _file() -> str:
    return os.path.join(os.path.dirname(pairing.CONFIG_FILE), "announcer.json")


def _cache_dir() -> str:
    d = os.path.join(os.path.dirname(pairing.CONFIG_FILE), "announcer_cache")
    os.makedirs(d, exist_ok=True)
    return d


def key(name: str) -> str:
    """Texts are filed under the region's name, ignoring case and stray spaces."""
    return " ".join((name or "").split()).lower()


def _load() -> dict:
    try:
        with open(_file(), "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save(data: dict) -> None:
    os.makedirs(os.path.dirname(_file()), exist_ok=True)
    tmp = _file() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp, _file())


def get_config() -> dict:
    data = _load()
    cfg = dict(DEFAULTS)
    for k, d in DEFAULTS.items():
        v = data.get(k)
        if isinstance(d, bool):
            ok = isinstance(v, bool)
        elif isinstance(d, float):
            ok = isinstance(v, (int, float)) and not isinstance(v, bool)
        else:
            ok = isinstance(v, str)
        if ok:
            cfg[k] = v
    cfg["rate"] = max(0.5, min(2.0, float(cfg["rate"])))
    cfg["volume"] = max(0.0, min(1.0, float(cfg["volume"])))
    return cfg


def set_config(patch: dict) -> dict:
    data = _load()
    cur = get_config()
    for k in DEFAULTS:
        if k in patch and patch[k] is not None:
            cur[k] = patch[k]
    cur["rate"] = max(0.5, min(2.0, float(cur["rate"])))
    cur["volume"] = max(0.0, min(1.0, float(cur["volume"])))
    cur["prefix"] = str(cur["prefix"])[:80]
    for k in DEFAULTS:
        data[k] = cur[k]
    _save(data)
    _pcm_cache.clear()
    return cur


def get_texts() -> dict:
    texts = _load().get("texts")
    return texts if isinstance(texts, dict) else {}


def set_text(name: str, text: str, silent: bool) -> dict:
    k = key(name)
    if not k:
        return get_texts()
    data = _load()
    texts = data.get("texts") if isinstance(data.get("texts"), dict) else {}
    text = (text or "").strip()[:300]
    if text or silent:
        texts[k] = {"text": text, "silent": bool(silent), "name": " ".join((name or "").split())}
    else:
        texts.pop(k, None)
    data["texts"] = texts
    _save(data)
    cfg = get_config()
    words = what_to_say(name, cfg)
    if words:                    # ready before the song is played
        threading.Thread(target=_render_many, args=([words], cfg), daemon=True).start()
    return texts


def what_to_say(name: str, cfg: dict = None):
    """The words for a song, or None when this region is set to stay silent."""
    cfg = cfg or get_config()
    entry = get_texts().get(key(name)) or {}
    if entry.get("silent"):
        return None
    base = (entry.get("text") or "").strip() or (name or "").strip()
    if not base:
        return None
    return (cfg["prefix"].strip() + " " + base).strip() if cfg["prefix"].strip() else base


# ── Voice (Windows OneCore speech via PowerShell) ─────────────────────────────

_PRE = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Runtime.WindowsRuntime
[void][Windows.Media.SpeechSynthesis.SpeechSynthesizer, Windows.Media.SpeechSynthesis, ContentType = WindowsRuntime]
[void][Windows.Storage.Streams.DataReader, Windows.Storage.Streams, ContentType = WindowsRuntime]
$asTask = [System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
  $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' } | Select-Object -First 1
function Await($op, $type) { $t = $asTask.MakeGenericMethod($type).Invoke($null, @($op)); $t.Wait(-1) | Out-Null; $t.Result }
$synth = New-Object Windows.Media.SpeechSynthesis.SpeechSynthesizer
$picked = [Windows.Media.SpeechSynthesis.SpeechSynthesizer]::AllVoices | Where-Object { $_.DisplayName -eq $env:GSM_VOICE } | Select-Object -First 1
if (-not $picked) { $picked = [Windows.Media.SpeechSynthesis.SpeechSynthesizer]::AllVoices | Where-Object { $_.DisplayName -like ('*' + ($env:GSM_VOICE -replace '^Microsoft ', '') + '*') } | Select-Object -First 1 }
if ($picked) { $synth.Voice = $picked }
$synth.Options.SpeakingRate = [double]::Parse($env:GSM_RATE, [Globalization.CultureInfo]::InvariantCulture)
function Say($text, $out) {
  $stream = Await ($synth.SynthesizeTextToStreamAsync($text)) ([Windows.Media.SpeechSynthesis.SpeechSynthesisStream])
  $reader = New-Object Windows.Storage.Streams.DataReader($stream)
  Await ($reader.LoadAsync([uint32]$stream.Size)) ([uint32]) | Out-Null
  $bytes = New-Object byte[] $stream.Size
  $reader.ReadBytes($bytes)
  [System.IO.File]::WriteAllBytes($out, $bytes)
}
"""

# every item of a list (a JSON file) in one run: the slow part is starting PowerShell and the speech engine, once
_MANY = _PRE + r"""
$items = @((Get-Content -Raw -Encoding UTF8 $env:GSM_LIST | ConvertFrom-Json) | ForEach-Object { $_ })   # (5.1 hands a JSON array over as one object: unroll it)
foreach ($it in $items) { try { Say $it.text $it.out } catch { } }
"""

_LIST = r"""
[void][Windows.Media.SpeechSynthesis.SpeechSynthesizer, Windows.Media.SpeechSynthesis, ContentType = WindowsRuntime]
[Windows.Media.SpeechSynthesis.SpeechSynthesizer]::AllVoices | ForEach-Object { $_.DisplayName }
"""


def _powershell(script: str, env_extra: dict, timeout: float = 25.0) -> subprocess.CompletedProcess:
    enc = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    env = dict(os.environ)
    env.update(env_extra)
    return subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-EncodedCommand", enc],
                          capture_output=True, timeout=timeout, env=env, creationflags=_NO_WINDOW)


def list_voices() -> list:
    global _voices_cache
    if _voices_cache:
        return _voices_cache
    try:
        out = _powershell(_LIST, {}, 20).stdout.decode("utf-8", "replace")
        _voices_cache = [ln.strip() for ln in out.splitlines() if ln.strip()]
        return _voices_cache
    except Exception:
        return []


def _wav_path(text: str, cfg: dict) -> str:
    h = hashlib.sha1(f"{cfg['voice']}|{cfg['rate']:.2f}|{text}".encode("utf-8")).hexdigest()[:20]
    return os.path.join(_cache_dir(), h + ".wav")


def _have(path: str) -> bool:
    return os.path.exists(path) and os.path.getsize(path) > 100


def _render_many(texts, cfg: dict) -> int:
    """Make the voice for every text that isn't cached yet, in ONE PowerShell run. Returns how many were made."""
    todo = {}
    for t in texts:
        p = _wav_path(t, cfg)
        if t and not _have(p):
            todo[p] = t
    if not todo:
        return 0
    with _render_lock:
        todo = {p: t for p, t in todo.items() if not _have(p)}      # (another run may have just made them)
        if not todo:
            return 0
        lst = os.path.join(_cache_dir(), f"list_{uuid.uuid4().hex[:8]}.json")
        try:
            with open(lst, "w", encoding="utf-8") as f:
                json.dump([{"text": t, "out": p + ".part"} for p, t in todo.items()], f)    # (ASCII-escaped by json)
            r = _powershell(_MANY, {"GSM_LIST": lst, "GSM_VOICE": cfg["voice"], "GSM_RATE": f"{cfg['rate']:.2f}"},
                            timeout=30 + 3 * len(todo))
            made = 0
            for p in todo:
                if os.path.exists(p + ".part"):
                    os.replace(p + ".part", p)
                    made += 1
            if made < len(todo):
                print(f"[announcer] voice made {made}/{len(todo)}: {r.stderr.decode('utf-8', 'replace')[:300]}")
            return made
        except Exception as e:
            print(f"[announcer] voice failed: {e}")
            return 0
        finally:
            try:
                os.remove(lst)
            except OSError:
                pass


def _render(text: str, cfg: dict):
    """The .wav of `text` in the chosen voice (made once, then reused). None if the voice could not be made."""
    p = _wav_path(text, cfg)
    if not _have(p):
        _render_many([text], cfg)
    return p if _have(p) else None


# ── Output: a Windows device (PortAudio) ──────────────────────────────────────

def _sd():
    import sounddevice as sd
    return sd


def list_devices() -> list:
    """Output devices by name. Windows lists each one under several audio systems; WASAPI names are complete, so those
    are preferred (MME where there is no WASAPI)."""
    try:
        sd = _sd()
        apis = {i: a["name"] for i, a in enumerate(sd.query_hostapis())}
        want = "Windows WASAPI" if any(n == "Windows WASAPI" for n in apis.values()) else "MME"
        names = []
        for d in sd.query_devices():
            if d["max_output_channels"] > 0 and apis.get(d["hostapi"]) == want and d["name"] not in names:
                names.append(d["name"])
        return names
    except Exception as e:
        print(f"[announcer] cannot list outputs: {e}")
        return []


def _find_device(name: str):
    """(index, info) of the output called `name` (None -> the Windows default)."""
    sd = _sd()
    devices = sd.query_devices()
    apis = {i: a["name"] for i, a in enumerate(sd.query_hostapis())}
    if name:
        for pref in ("Windows WASAPI", "Windows DirectSound", "MME"):
            for i, d in enumerate(devices):
                if d["max_output_channels"] > 0 and apis.get(d["hostapi"]) == pref and (d["name"] == name or d["name"].startswith(name[:30])):
                    return i, d
    i = sd.default.device[1]
    if i is None or i < 0:
        i = next(j for j, d in enumerate(devices) if d["max_output_channels"] > 0)
    return i, devices[i]


def _read_wav(path: str):
    with wave.open(path, "rb") as w:
        ch, width, rate, n = w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()
        raw = w.readframes(n)
    if width != 2:
        raise ValueError(f"unexpected wav sample size {width}")
    a = array.array("h")
    a.frombytes(raw)
    if sys.byteorder == "big":
        a.byteswap()
    if ch > 1:                                  # to mono
        a = array.array("h", (sum(a[i:i + ch]) // ch for i in range(0, len(a), ch)))
    return a, rate


def _prepare(samples, src_rate: int, dst_rate: int, channels: int, volume: float) -> bytes:
    """Resample (linear) to what the device runs at, set the level, spread over `channels` (a pair)."""
    n_src = len(samples)
    if src_rate != dst_rate and n_src > 1:
        n_dst = int(n_src * dst_rate / src_rate)
        step = (n_src - 1) / max(n_dst - 1, 1)
        out = array.array("h")
        for i in range(n_dst):
            p = i * step
            j = int(p)
            f = p - j
            nxt = samples[j + 1] if j + 1 < n_src else samples[j]
            out.append(int((samples[j] * (1 - f) + nxt * f) * volume))
    else:
        out = array.array("h", (int(s * volume) for s in samples))
    if channels > 1:
        stereo = array.array("h")
        for s in out:
            stereo.extend([s] * channels)
        out = stereo
    if sys.byteorder == "big":
        out.byteswap()
    return out.tobytes()


def _pcm_for(path: str, cfg: dict, info: dict):
    """The sound ready for this output (converted once, then kept)."""
    out_rate = int(info["default_samplerate"]) or 48000
    channels = 1 if info["max_output_channels"] < 2 else 2
    k = (path, out_rate, channels, round(cfg["volume"], 2))
    pcm = _pcm_cache.get(k)
    if pcm is None:
        samples, rate = _read_wav(path)
        pcm = _prepare(samples, rate, out_rate, channels, cfg["volume"])
        if len(_pcm_cache) > 200:
            _pcm_cache.clear()
        _pcm_cache[k] = pcm
    return pcm, out_rate, channels


def _play_windows(path: str, cfg: dict, gen: int) -> None:
    sd = _sd()
    idx, info = _find_device(cfg["device"])
    pcm, out_rate, channels = _pcm_for(path, cfg, info)
    with _lock:
        if gen != _play_gen:                    # a newer announcement came while this one was prepared
            return
    stream = sd.RawOutputStream(samplerate=out_rate, device=idx, channels=channels, dtype="int16")
    with stream:
        # write in slices so a newer announcement can cut this one off
        step = out_rate * channels * 2 // 10
        for off in range(0, len(pcm), step):
            if gen != _play_gen:
                return
            stream.write(pcm[off:off + step])
        time.sleep(0.15)


# ── Output: through REAPER ────────────────────────────────────────────────────
# `device` is "reaper:out:<first channel, 0-based>:<mono|stereo>" (that output of REAPER's audio device) or
# "reaper:track" (the track named "Announcer").

def is_reaper(device: str) -> bool:
    return (device or "").startswith("reaper:")


def _stereo_variant(path: str) -> str:
    out = path[:-4] + "_st.wav"
    if not _have(out):
        samples, rate = _read_wav(path)
        st = array.array("h")
        for s in samples:
            st.extend([s, s])
        if sys.byteorder == "big":
            st.byteswap()
        with wave.open(out + ".part", "wb") as w:
            w.setnchannels(2); w.setsampwidth(2); w.setframerate(rate)
            w.writeframes(st.tobytes())
        os.replace(out + ".part", out)
    return out


def bridge_ready() -> bool:
    try:
        st = bridge_state() if bridge_state else {}
        return bool(st) and int(st.get("bridge_version") or 0) >= BRIDGE_MIN
    except Exception:
        return False


def _send_to_reaper(path: str, cfg: dict):
    """Ask the bridge to play `path`; returns the request id, or None if REAPER can't be reached."""
    if not bridge_send or not bridge_ready():
        return None
    dev = cfg["device"]
    req = {"id": str(uuid.uuid4()), "ts": int(time.time()), "gain": round(cfg["volume"], 3)}
    if dev == "reaper:track":
        req.update(mode="track", track=TRACK_NAME, file=path)
    else:
        try:
            _, _, ch, kind = dev.split(":")
            ch = int(ch)
        except ValueError:
            return None
        req.update(mode="out", ch=ch, mono=(kind == "mono"), file=path if kind == "mono" else _stereo_variant(path))
    return req["id"] if bridge_send(req) else None


def _wait_status(req_id: str, timeout: float = 3.0) -> dict:
    t0 = time.time()
    while time.time() - t0 < timeout:
        st = (bridge_state() if bridge_state else {}) or {}
        a = st.get("announce") or {}
        if a.get("id") == req_id:
            return {"ok": bool(a.get("ok")), "msg": a.get("msg") or ""}
        time.sleep(0.1)
    return {"ok": False, "msg": "REAPER did not answer"}


# ── Saying it ─────────────────────────────────────────────────────────────────

def speak(text: str, cfg: dict = None) -> None:
    """Say `text` now, without waiting (the song is already starting)."""
    global _play_gen
    if not text:
        return
    cfg = cfg or get_config()
    with _lock:
        _play_gen += 1
        gen = _play_gen

    def run():
        try:
            path = _render(text, cfg)
            if not path:
                return
            if is_reaper(cfg["device"]):
                if _send_to_reaper(path, cfg) is None:
                    print("[announcer] REAPER is not connected (or its bridge script is older than v12)")
            else:
                _play_windows(path, cfg, gen)
        except Exception as e:
            print(f"[announcer] could not play: {e}")

    threading.Thread(target=run, daemon=True).start()


def send_track(path: str, track: str, gain: float = 1.0):
    """Plays the .wav on the REAPER track called `track` (the bridge needs the SWS extension). Returns the request id."""
    if not bridge_send or not bridge_ready():
        return None
    req = {"id": str(uuid.uuid4()), "ts": int(time.time()), "gain": round(float(gain), 3),
           "mode": "track", "track": track or TRACK_NAME, "file": path}
    return req["id"] if bridge_send(req) else None


def wait_status(req_id, timeout: float = 3.0) -> dict:
    return _wait_status(req_id, timeout) if req_id else {"ok": False, "msg": "REAPER is not connected, or its bridge script is older than v12"}


def wav_seconds(path: str) -> float:
    try:
        with wave.open(path, "rb") as w:
            return w.getnframes() / float(w.getframerate() or 1)
    except Exception:
        return 2.0


# one speech engine kept running (starting PowerShell and the engine each time is the slow part): a request per line
_SERVE = _PRE.split("$synth = New-Object")[0] + r"""
$ProgressPreference = 'SilentlyContinue'
$synth = New-Object Windows.Media.SpeechSynthesis.SpeechSynthesizer
function Say($text, $out) {""" + _PRE.split("function Say($text, $out) {")[1] + r"""
while ($true) {
  $line = [Console]::In.ReadLine()
  if ($null -eq $line) { break }
  try {
    $q = $line | ConvertFrom-Json
    $all = [Windows.Media.SpeechSynthesis.SpeechSynthesizer]::AllVoices
    $picked = $all | Where-Object { $_.DisplayName -eq $q.voice } | Select-Object -First 1
    if (-not $picked) { $picked = $all | Where-Object { $_.DisplayName -like ('*' + ($q.voice -replace '^Microsoft ', '') + '*') } | Select-Object -First 1 }
    if ($picked) { $synth.Voice = $picked }
    $synth.Options.SpeakingRate = [double]$q.rate
    if ($q.text) { Say $q.text $q.out }
    [Console]::Out.WriteLine('GSM OK')
  } catch { [Console]::Out.WriteLine('GSM ERR') }
  [Console]::Out.Flush()
}
"""


class _Engine:
    def __init__(self):
        self.lock = threading.Lock()
        self.proc = None
        self.replies = None

    def _start(self):
        enc = base64.b64encode(_SERVE.encode("utf-16-le")).decode("ascii")
        self.proc = subprocess.Popen(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                                      "-EncodedCommand", enc], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, creationflags=_NO_WINDOW)
        self.replies = queue.Queue()

        def read(out, into):
            for line in iter(out.readline, b""):
                if line.startswith(b"GSM "):
                    into.put(line.strip() == b"GSM OK")
            into.put(False)

        threading.Thread(target=read, args=(self.proc.stdout, self.replies), daemon=True).start()

    def ask(self, text: str, voice: str, rate: float, out: str, timeout: float = 12.0) -> bool:
        """Writes `text` spoken to `out` ("" just gets the engine ready). False if the engine can't."""
        with self.lock:
            try:
                if self.proc is None or self.proc.poll() is not None:
                    self._start()
                line = json.dumps({"text": text, "voice": voice, "rate": rate, "out": out}) + "\n"   # (ASCII-escaped)
                self.proc.stdin.write(line.encode("ascii"))
                self.proc.stdin.flush()
                return self.replies.get(timeout=timeout)
            except Exception as e:
                print(f"[announcer] speech engine: {e}")
                if self.proc is not None:
                    self.proc.kill()
                self.proc = None
                return False


_engine = _Engine()


def warm_voice(voice: str, rate: float = 1.0) -> None:
    """Have the speech engine up before the first line is wanted."""
    if _engine.proc is None or _engine.proc.poll() is not None:
        _engine.ask("", voice or "Microsoft David", rate, "")


def _say_quickly(text: str, cfg: dict):
    """The .wav from the running engine, or None."""
    path = _wav_path(text, cfg)
    if _have(path):
        return path
    part = f"{path}.{uuid.uuid4().hex[:6]}.part"
    if _engine.ask(text, cfg["voice"], cfg["rate"], part) and os.path.exists(part):
        os.replace(part, path)
        return path if _have(path) else None
    return None


def render_voice(text: str, voice: str, rate: float = 1.0):
    """The .wav of `text` in the voice `voice` (the announcer's own voice settings aren't used). None if it can't be made."""
    cfg = {**get_config(), "voice": voice or "Microsoft David", "rate": max(0.5, min(2.0, float(rate or 1.0)))}
    return _say_quickly(text, cfg) or _render(text, cfg)      # (the one-off way if the engine is in trouble)


def speak_with(text: str, voice: str, rate: float = 1.0) -> dict:
    """Say `text` now in `voice`, out of the announcer's chosen output (a quick listen)."""
    cfg = {**get_config(), "voice": voice or "Microsoft David", "rate": max(0.5, min(2.0, float(rate or 1.0)))}
    path = _render(text, cfg)
    if not path:
        return {"ok": False, "msg": "Windows could not make the voice"}
    if is_reaper(cfg["device"]):
        if not bridge_ready():
            return {"ok": False, "msg": "REAPER is not connected, or its bridge script is older than v12"}
        rid = _send_to_reaper(path, cfg)
        return _wait_status(rid) if rid else {"ok": False, "msg": "Could not reach REAPER"}
    speak(text, cfg)
    return {"ok": True, "msg": "speaking"}


# ── A voice file: the text, spoken, written over a .wav that REAPER uses (the venue's name, say) ──

TTS_SLOTS = ("city", "venue")


def _suggest_path(slot: str) -> str:
    """Where this show's file probably is: bt_jones_<slot>.wav in the open project's media folder, if it is there."""
    try:
        proj = (bridge_state() or {}).get("proj_path") or ""
        if proj:
            cand = os.path.join(os.path.dirname(proj), "media", f"bt_jones_{slot}.wav")
            if os.path.isfile(cand):
                return os.path.normpath(cand)
    except Exception:
        pass
    return ""


def get_tts_file() -> dict:
    """Two voice files, done first at every show: the city and the venue. Each has its own text and the .wav it replaces."""
    data = _load()
    d = data.get("tts_files")
    if not isinstance(d, dict):                       # (one file, from v1.8.6: it was the venue)
        old = data.get("tts_file") if isinstance(data.get("tts_file"), dict) else {}
        d = {"voice": old.get("voice"), "venue": {"text": old.get("text"), "path": old.get("path")}}
    out = {"voice": str(d.get("voice") or "Microsoft David")}
    for slot in TTS_SLOTS:
        v = d.get(slot) if isinstance(d.get(slot), dict) else {}
        out[slot] = {"text": str(v.get("text") or ""), "path": str(v.get("path") or ""), "suggest": _suggest_path(slot)}
    return out


def set_tts_file(slot: str, text: str, voice: str, path: str) -> dict:
    if slot not in TTS_SLOTS:
        return get_tts_file()
    cur = get_tts_file()
    data = _load()
    files = {"voice": voice or cur["voice"]}
    for k in TTS_SLOTS:
        files[k] = {"text": cur[k]["text"], "path": cur[k]["path"]}
    files[slot] = {"text": (text or "").strip()[:500], "path": (path or "").strip().strip('"')}
    data["tts_files"] = files
    _save(data)
    return get_tts_file()


def _backup_dir() -> str:
    d = os.path.join(os.path.dirname(pairing.CONFIG_FILE), "tts_backups")
    os.makedirs(d, exist_ok=True)
    return d


def make_file(text: str, voice: str, path: str, rate: float = 1.0) -> dict:
    """Speaks `text` and writes it over the .wav at `path`, keeping that file's sample rate and channels so REAPER takes
    it as the same kind of file. The first time, the original is copied to the app's backup folder."""
    text, path = (text or "").strip(), (path or "").strip().strip('"')
    if not text:
        return {"ok": False, "msg": "Type the text to speak"}
    if not path:
        return {"ok": False, "msg": "Give the path of the file to replace"}
    if not path.lower().endswith(".wav"):
        return {"ok": False, "msg": "The file to replace must be a .wav"}
    folder = os.path.dirname(path)
    if not os.path.isdir(folder):
        return {"ok": False, "msg": f"That folder doesn't exist: {folder}"}
    src = render_voice(text, voice, rate)
    if not src:
        return {"ok": False, "msg": "Windows could not make the voice"}
    rate_out, channels = 0, 1
    if os.path.isfile(path):
        try:
            with wave.open(path, "rb") as w:
                rate_out, channels = w.getframerate(), max(1, min(2, w.getnchannels()))
        except Exception:
            pass                                    # (not a plain PCM wav: written at the voice's own rate)
        try:
            back = os.path.join(_backup_dir(), hashlib.sha1(path.lower().encode("utf-8")).hexdigest()[:10] + "_" + os.path.basename(path))
            if not os.path.exists(back):
                import shutil
                shutil.copy2(path, back)
        except OSError as e:
            return {"ok": False, "msg": f"Could not keep a copy of the original first: {e}"}
    samples, src_rate = _read_wav(src)
    rate_out = rate_out or 44100
    pcm = _prepare(samples, src_rate, rate_out, channels, 1.0)
    tmp = path + ".tts_part"
    try:
        with wave.open(tmp, "wb") as w:
            w.setnchannels(channels); w.setsampwidth(2); w.setframerate(rate_out)
            w.writeframes(pcm)
        os.replace(tmp, path)
    except OSError as e:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return {"ok": False, "msg": f"Could not write the file ({e}). Is it open in another program?"}
    secs = len(pcm) / (2.0 * channels * rate_out)
    return {"ok": True, "msg": f"Replaced {os.path.basename(path)} ({secs:.1f} s, {rate_out} Hz)", "seconds": round(secs, 2)}


def test(text: str) -> dict:
    """Say `text` now and report what happened (waits for REAPER's answer when it goes through REAPER)."""
    cfg = get_config()
    path = _render(text, cfg)
    if not path:
        return {"ok": False, "msg": "Windows could not make the voice"}
    if is_reaper(cfg["device"]):
        if not bridge_ready():
            return {"ok": False, "msg": "REAPER is not connected, or its bridge script is older than v12 (it updates itself within a few seconds of the app starting)"}
        rid = _send_to_reaper(path, cfg)
        return _wait_status(rid) if rid else {"ok": False, "msg": "Could not reach REAPER"}
    speak(text, cfg)
    return {"ok": True, "msg": "speaking"}


def announce_song(name: str) -> None:
    """A setlist song started: say it (when the announcer is on)."""
    cfg = get_config()
    if not cfg["enabled"]:
        return
    text = what_to_say(name, cfg)
    if text:
        speak(text, cfg)


def devices_and_voices() -> dict:
    st = (bridge_state() if bridge_state else {}) or {}
    return {"voices": list_voices(), "devices": list_devices(),
            "reaper_outputs": st.get("audio_outputs") or [], "reaper_ready": bridge_ready(),
            "has_sws": bool(st.get("has_sws")), "track_name": TRACK_NAME}


# ── Ahead of time ─────────────────────────────────────────────────────────────

def prewarm(names) -> int:
    """Make (and convert for the chosen output) the announcement of every region, so nothing is made while a song starts."""
    cfg = get_config()
    texts = sorted({w for w in (what_to_say(n, cfg) for n in names) if w})
    made = _render_many(texts, cfg)
    if not is_reaper(cfg["device"]):
        try:
            idx, info = _find_device(cfg["device"])
            for t in texts:
                p = _wav_path(t, cfg)
                if _have(p):
                    _pcm_for(p, cfg, info)
        except Exception as e:
            print(f"[announcer] prepare failed: {e}")
    return made


def start_prewarm(region_names, every: float = 5.0) -> None:
    """Background: whenever the announcer is on and the regions or what is said changed, make every announcement."""
    def loop():
        last = None
        while True:
            time.sleep(every)
            try:
                cfg = get_config()
                if not cfg["enabled"]:
                    last = None
                    continue
                names = list(region_names() or [])
                sig = (tuple(names), cfg["voice"], cfg["rate"], cfg["prefix"], cfg["device"], cfg["volume"],
                       json.dumps(get_texts(), sort_keys=True))
                if sig != last:
                    last = sig
                    prewarm(names)
            except Exception as e:
                print(f"[announcer] prewarm: {e}")
    threading.Thread(target=loop, daemon=True, name="announcer-prewarm").start()
