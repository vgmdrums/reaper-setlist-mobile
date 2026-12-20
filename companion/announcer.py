"""Announcer: says the name of each song as it starts, in a Windows voice (Microsoft Mark by default), out of the audio
output you pick (any output on your interface).

* What is said: the text you set for that REGION (right-click a song in Edit mode -> Announcer text...), else the
  region's name. The text belongs to the region NAME, so it is the same in every setlist and every project.
* The voice is Windows' own "OneCore" speech (Settings -> Time & language -> Speech), made by a short PowerShell call
  (no extra install) into a .wav that is cached, so a song that was said before starts instantly.
* The sound goes out through PortAudio (sounddevice) to the output device you chose, so it can land on an interface
  output of its own (e.g. the in-ear mix), not the Windows default.
"""
import array, base64, hashlib, json, os, subprocess, sys, threading, time, wave

import pairing

DEFAULTS = {"enabled": False, "voice": "Microsoft Mark", "rate": 1.0, "volume": 1.0, "prefix": "", "device": ""}
_lock = threading.Lock()
_play_gen = 0                       # a newer announcement cuts the older one off
_voices_cache: list = []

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
    if text and not silent:      # ready before the song is played
        threading.Thread(target=_render, args=(cfg["prefix"] + text if cfg["prefix"] else text, cfg), daemon=True).start()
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

_SYNTH = r"""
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
$stream = Await ($synth.SynthesizeTextToStreamAsync($env:GSM_TEXT)) ([Windows.Media.SpeechSynthesis.SpeechSynthesisStream])
$reader = New-Object Windows.Storage.Streams.DataReader($stream)
Await ($reader.LoadAsync([uint32]$stream.Size)) ([uint32]) | Out-Null
$bytes = New-Object byte[] $stream.Size
$reader.ReadBytes($bytes)
[System.IO.File]::WriteAllBytes($env:GSM_OUT, $bytes)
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
        names = [ln.strip() for ln in out.splitlines() if ln.strip()]
        _voices_cache = names
        return names
    except Exception:
        return []


def _render(text: str, cfg: dict):
    """The .wav of `text` in the chosen voice (made once, then reused). None if the voice could not be made."""
    h = hashlib.sha1(f"{cfg['voice']}|{cfg['rate']:.2f}|{text}".encode("utf-8")).hexdigest()[:20]
    path = os.path.join(_cache_dir(), h + ".wav")
    if os.path.exists(path) and os.path.getsize(path) > 100:
        return path
    tmp = path + ".part"
    try:
        r = _powershell(_SYNTH, {"GSM_TEXT": text, "GSM_OUT": tmp, "GSM_VOICE": cfg["voice"], "GSM_RATE": f"{cfg['rate']:.2f}"})
        if r.returncode != 0 or not os.path.exists(tmp):
            print(f"[announcer] voice failed: {r.stderr.decode('utf-8', 'replace')[:300]}")
            return None
        os.replace(tmp, path)
        return path
    except Exception as e:
        print(f"[announcer] voice failed: {e}")
        return None


# ── Output device (PortAudio) ─────────────────────────────────────────────────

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


def _play(path: str, cfg: dict, gen: int) -> None:
    sd = _sd()
    samples, rate = _read_wav(path)
    idx, info = _find_device(cfg["device"])
    out_rate = int(info["default_samplerate"]) or rate
    channels = 1 if info["max_output_channels"] < 2 else 2
    pcm = _prepare(samples, rate, out_rate, channels, cfg["volume"])
    with _lock:
        if gen != _play_gen:                    # a newer announcement came while this one was prepared
            return
        try:
            sd.stop()
        except Exception:
            pass
    stream = sd.RawOutputStream(samplerate=out_rate, device=idx, channels=channels, dtype="int16")
    with stream:
        # write in slices so a newer announcement can cut this one off
        step = out_rate * channels * 2 // 10
        for off in range(0, len(pcm), step):
            if gen != _play_gen:
                return
            stream.write(pcm[off:off + step])
        time.sleep(0.15)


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
            if path:
                _play(path, cfg, gen)
        except Exception as e:
            print(f"[announcer] could not play: {e}")

    threading.Thread(target=run, daemon=True).start()


def announce_song(name: str) -> None:
    """A setlist song started: say it (when the announcer is on)."""
    cfg = get_config()
    if not cfg["enabled"]:
        return
    text = what_to_say(name, cfg)
    if text:
        speak(text, cfg)


def devices_and_voices() -> dict:
    return {"voices": list_voices(), "devices": list_devices()}
