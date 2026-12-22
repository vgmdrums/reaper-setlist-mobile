-- Genius SetList Bridge Script v13 (regions carry their own ID and GUID; song changes land on the next quarter note, without a MIDI flam; timing diagnostics; tempo + beat position; updates itself; instance id; announcer audio through REAPER's own outputs)
-- Actions > Load ReaScript > genius_bridge.lua > Run
-- Optional: Actions > Add to startup actions

-- ── Singleton guard: only one instance at a time ────────────────────────────
-- Use a heartbeat timestamp so a crashed instance doesn't block restart.
-- The tick loop updates the heartbeat every cycle; if it's stale (>5s), assume crashed.
if reaper.GetExtState("GeniusSetList", "running") == "1" then
  local last_beat = tonumber(reaper.GetExtState("GeniusSetList", "heartbeat") or "0") or 0
  if os.time() - last_beat < 5 then
    return  -- live instance is running; silently ignore duplicate launch
  end
  -- Heartbeat is stale — previous instance crashed; take over
end
reaper.SetExtState("GeniusSetList", "running", "1", false)  -- false = session only, not persisted
reaper.atexit(function()
  reaper.SetExtState("GeniusSetList", "running", "0", false)
end)
-- ────────────────────────────────────────────────────────────────────────────

local STATE_FILE  = reaper.GetResourcePath() .. "/genius_state.json"
local CMD_FILE    = reaper.GetResourcePath() .. "/genius_cmd.json"
local last_cmd_id = ""
local _should_quit = false
-- Identifies this running copy in the state file, so the companion can tell if two copies are both writing it.
local INSTANCE = string.format("%x-%x", os.time(), math.floor(reaper.time_precise() * 1000) % 1000000)
local jump_diag, jump_verify = nil, nil                     -- timing diagnostics of the last beat-aligned jump
local last_tick_t, tick_gap_max, tick_gap_window_start = nil, 0, 0

local function write_file(path, data)
  local f = io.open(path, "w")
  if not f then return end
  f:write(data); f:close()
end

local function read_file(path)
  local f = io.open(path, "r")
  if not f then return nil end
  local s = f:read("*a"); f:close()
  return s
end

local function esc(s)
  return (s or ""):gsub('\\', '\\\\'):gsub('"', '\\"')
end

local function color_to_hex(color)
  if not color or color == 0 then return "#4a9eff" end
  -- Windows COLORREF = 0x00BBGGRR
  local r = color        & 0xFF
  local g = (color >> 8) & 0xFF
  local b = (color >>16) & 0xFF
  if r==0 and g==0 and b==0 then return "#4a9eff" end
  return string.format("#%02x%02x%02x", r, g, b)
end

local function collect_regions()
  local out, ri = {}, 0
  local i = 0
  while true do
    local retval, isrgn, pos, rend, name, number, color =
      reaper.EnumProjectMarkers3(0, i)
    if retval == 0 then break end
    if isrgn then
      -- Which region this is, however they are moved or reordered: REAPER's own GUID for it, and its region number.
      local ok, guid = pcall(function()
        local found, value = reaper.GetSetProjectInfo_String(0, "MARKER_GUID:" .. i, "", false)
        return found and value or ""
      end)
      out[#out+1] = string.format(
        '{"id":"r%d_%d","name":"%s","start":%.4f,"end":%.4f,"color":"%s","index":%d,"rid":%d,"guid":"%s"}',
        ri, math.floor(pos*1000), esc(name), pos, rend, color_to_hex(color), ri, number, ok and esc(guid) or "")
      ri = ri + 1
    end
    i = i + 1
  end
  return "[" .. table.concat(out, ",") .. "]"
end

local function collect_tracks()
  local out = {}
  local n = reaper.CountTracks(0)
  for i = 0, n-1 do
    local tr = reaper.GetTrack(0, i)
    local _, name = reaper.GetTrackName(tr)
    out[#out+1] = string.format('{"index":%d,"name":"%s"}', i, esc(name))
  end
  return "[" .. table.concat(out, ",") .. "]"
end

local function collect_peaks()
  local out = {}
  local n = reaper.CountTracks(0)
  for i = 0, n-1 do
    local tr = reaper.GetTrack(0, i)
    local peak = math.max(
      reaper.Track_GetPeakInfo(tr, 0),
      reaper.Track_GetPeakInfo(tr, 1)
    )
    out[#out+1] = string.format("%.4f", peak)
  end
  return "[" .. table.concat(out, ",") .. "]"
end

local function get_midi_bitmasks()
  -- Reaper stores enabled MIDI devices as bitmasks in the [reaper] section:
  --   midiins / midiins_h  — bit N = input device N enabled
  --   midiouts / midiouts_h — bit N = output device N enabled
  local ins, ins_h, outs, outs_h = 0, 0, 0, 0
  -- Wrap everything in pcall: io.open can succeed but f:lines() can still throw
  -- if Reaper locks reaper.ini between the open and the read.
  pcall(function()
    local ini = reaper.GetResourcePath() .. "/reaper.ini"
    local f = io.open(ini, "r")
    if not f then return end
    local in_section = false
    for line in f:lines() do
      line = line:gsub("\r", "")
      if line == "[reaper]" then
        in_section = true
      elseif line:match("^%[") then
        if in_section then break end
      elseif in_section then
        local v
        v = line:match("^midiins=(%d+)$");    if v then ins    = tonumber(v) end
        v = line:match("^midiins_h=(%d+)$");  if v then ins_h  = tonumber(v) end
        v = line:match("^midiouts=(%d+)$");   if v then outs   = tonumber(v) end
        v = line:match("^midiouts_h=(%d+)$"); if v then outs_h = tonumber(v) end
      end
    end
    f:close()
  end)
  return ins, ins_h, outs, outs_h
end

local function bit_enabled(lo, hi, idx)
  if idx < 32 then return ((lo >> idx) & 1) == 1
  else              return ((hi >> (idx - 32)) & 1) == 1
  end
end

local function collect_midi_devices()
  local ins, ins_h, outs, outs_h = get_midi_bitmasks()
  local out = {}
  local n = reaper.GetNumMIDIInputs()
  for i = 0, n-1 do
    local ok, name = reaper.GetMIDIInputName(i, "")
    if ok then
      out[#out+1] = string.format('{"index":%d,"name":"%s","type":"input","enabled":%s}',
        i, esc(name), bit_enabled(ins, ins_h, i) and "true" or "false")
    end
  end
  local m = reaper.GetNumMIDIOutputs()
  for i = 0, m-1 do
    local ok, name = reaper.GetMIDIOutputName(i, "")
    if ok then
      out[#out+1] = string.format('{"index":%d,"name":"%s","type":"output","enabled":%s}',
        i, esc(name), bit_enabled(outs, outs_h, i) and "true" or "false")
    end
  end
  return "[" .. table.concat(out, ",") .. "]"
end

local function diag_json()
  if not jump_diag then return "null" end
  local d = jump_diag
  return string.format('{"planned_wait_ms":%.1f,"beat_ms":%.1f,"skipped_beats":%d,"stop_late_ms":%.1f,"play_late_ms":%.1f,"calls_ms":%.1f,"start_lag_ms":%s}',
    d.planned_wait_ms, d.beat_ms, d.skipped_beats, d.stop_late_ms, d.play_late_ms, d.calls_ms,
    d.start_lag_ms and string.format("%.1f", d.start_lag_ms) or "null")
end

-- ── Announcer audio ─────────────────────────────────────────────────────────
-- The companion renders a spoken announcement to a .wav and asks for it here (genius_announce.json), so it can come
-- out of ANY output of the audio device REAPER already has open (ASIO included: an interface's channels beyond what
-- Windows shows, mono outputs, ...), or through a REAPER track (needs the SWS extension) to use that track's fader,
-- FX and routing. Starting a new one cuts the old one off.
local ANN_FILE = reaper.GetResourcePath() .. "/genius_announce.json"
local last_ann_id = ""
local ann_prev = nil                                   -- { kind = "xen" | "cf", h = <preview handle> }
local ann_status = { id = "", ok = true, msg = "" }    -- the outcome of the last request, shown in the app
local outputs_json_cache, outputs_json_at = "[]", -1000

function audio_outputs_json()
  local now = reaper.time_precise()
  if now - outputs_json_at < 5 then return outputs_json_cache end
  outputs_json_at = now
  local ok, out = pcall(function()
    local names = {}
    for i = 0, (reaper.GetNumAudioOutputs() or 0) - 1 do
      local nm = reaper.GetOutputChannelName(i)
      names[#names + 1] = '"' .. esc(nm or ("Output " .. (i + 1))) .. '"'
    end
    return "[" .. table.concat(names, ",") .. "]"
  end)
  if ok then outputs_json_cache = out end
  return outputs_json_cache
end

function announce_json()
  return string.format('{"id":"%s","ok":%s,"msg":"%s"}', esc(ann_status.id), ann_status.ok and "true" or "false", esc(ann_status.msg))
end

local function stop_announce()
  local p = ann_prev
  ann_prev = nil
  if not p then return end
  pcall(function()
    if p.kind == "xen" then reaper.Xen_StopSourcePreview(p.h) else reaper.CF_Preview_Stop(p.h) end
  end)
end

local function find_track(name)
  name = (name or ""):lower()
  for i = 0, reaper.CountTracks(0) - 1 do
    local tr = reaper.GetTrack(0, i)
    local _, n = reaper.GetSetMediaTrackInfo_String(tr, "P_NAME", "", false)
    if (n or ""):lower() == name then return tr end
  end
  return nil
end

local function run_announce(raw)
  local id   = raw:match('"id":"([^"]+)"') or ""
  local path = (raw:match('"file":"([^"]+)"') or ""):gsub("\\\\", "\\")
  local mode = raw:match('"mode":"(%a+)"') or "out"
  local ch   = math.tointeger(tonumber(raw:match('"ch":(%d+)')) or 0) or 0
  local mono = raw:match('"mono":true') ~= nil
  local gain = tonumber(raw:match('"gain":([%d%.]+)')) or 1.0
  local track_name = (raw:match('"track":"([^"]*)"') or ""):gsub("\\\\", "\\")
  local function result(ok, msg) ann_status = { id = id, ok = ok, msg = msg } end

  local f = io.open(path, "rb")
  if not f then return result(false, "REAPER can't open the announcement file") end
  f:close()
  stop_announce()
  local src = reaper.PCM_Source_CreateFromFile(path)   -- never destroyed: REAPER may still own it (a leak of a few KB beats a crash on stage)
  if not src then return result(false, "REAPER can't read the announcement file") end

  if mode == "track" then
    if not reaper.APIExists("CF_CreatePreview") then return result(false, "Playing through a track needs the SWS extension") end
    local tr = find_track(track_name)
    if not tr then return result(false, 'No track named "' .. track_name .. '" in this project') end
    local pv = reaper.CF_CreatePreview(src)
    if not pv then return result(false, "REAPER couldn't start the preview") end
    reaper.CF_Preview_SetOutputTrack(pv, 0, tr)
    reaper.CF_Preview_SetValue(pv, "D_VOLUME", gain)
    reaper.CF_Preview_Play(pv)
    ann_prev = { kind = "cf", h = pv }
    return result(true, 'playing on track "' .. track_name .. '"')
  end

  if not reaper.APIExists("Xen_StartSourcePreview") then return result(false, "This REAPER version can't play to an output") end
  local idx = ch
  if mono then idx = idx | 1024 end                    -- REAPER's preview output: low bits = first channel, 1024 = mono
  local h = reaper.Xen_StartSourcePreview(src, gain, false, idx)
  if not h then return result(false, "REAPER couldn't start the preview") end
  ann_prev = { kind = "xen", h = h }
  result(true, "playing on output " .. (ch + 1) .. (mono and "" or "+" .. (ch + 2)))
end

local function process_announce()
  local raw = read_file(ANN_FILE)
  if not raw or raw == "" then return end
  local id = raw:match('"id":"([^"]+)"')
  if not id or id == last_ann_id then return end
  last_ann_id = id
  local ts = tonumber(raw:match('"ts":(%d+)'))
  write_file(ANN_FILE, "")
  if ts and math.abs(os.time() - ts) > 5 then return end        -- stale: don't announce a song that's long gone
  local ok, err = pcall(run_announce, raw)
  if not ok then ann_status = { id = id, ok = false, msg = "error: " .. tostring(err) } end
end
-- ────────────────────────────────────────────────────────────────────────────

local function collect_state()
  local play = reaper.GetPlayState()
  local pos  = reaper.GetPlayPosition()
  -- Where we are in quarter notes, and the tempo there — the app pulses its "now playing" light on each quarter note.
  local beat_qn, beat_bpm = 0, 0
  pcall(function()
    beat_qn  = reaper.TimeMap2_timeToQN(0, pos) or 0
    beat_bpm = reaper.TimeMap_GetDividedBpmAtTime(pos) or 0
  end)
  local proj, proj_path = reaper.EnumProjects(-1, "")
  proj_path = proj_path or ""
  local proj_name = reaper.GetProjectName(proj, "") or ""
  if proj_name == "" and proj_path ~= "" then
    proj_name = proj_path:match("([^/\\]+)%.rpp$") or ""
  end
  return string.format(
    '{"bridge_version":13,"instance":"%s","is_playing":%s,"is_paused":%s,"position":%.4f,"proj_path":"%s","proj_name":"%s","regions":%s,"tracks":%s,"peaks":%s,"midi_devices":%s,"jump_diag":%s,"tick_gap_ms":%.1f,"qn":%.4f,"bpm":%.2f,"audio_outputs":%s,"has_sws":%s,"announce":%s}',
    INSTANCE,
    (play==1) and "true" or "false",
    (play==2) and "true" or "false",
    pos, esc(proj_path), esc(proj_name),
    collect_regions(), collect_tracks(), collect_peaks(), collect_midi_devices(), diag_json(), tick_gap_max * 1000, beat_qn, beat_bpm,
    audio_outputs_json(), reaper.APIExists("CF_CreatePreview") and "true" or "false", announce_json())
end

-- ── Song changes on the beat ────────────────────────────────────────────────
-- When a song change arrives while REAPER is playing, don't jump at once: wait for the
-- next quarter note of what's playing and seek then, so the new song's first beat lands
-- exactly on a beat of the old one. (Stopped or paused: nothing to line up with, so the
-- change happens straight away, as before.)
--
-- The jump itself is stop -> move cursor -> play, NOT a seek of the running transport:
-- a seek would be subject to REAPER's own "smooth seek" preference, which then holds the
-- jump until ITS boundary (next measure, end of the region...) on top of our wait — so the
-- change would land late. Stopping first takes smooth seek out of the picture, and the
-- quarter note is the only boundary that applies.
local pending_jump = nil   -- { pos = <project seconds to jump to>, stop_at / play_at = <time_precise() to stop / to start the new song> }

-- Flam guard. REAPER generates MIDI for a block of audio slightly AHEAD of what you hear (its
-- "processing" position, GetPlayPosition2, leads the audible one by the output latency), so by the
-- time the audible beat arrives, the old region's MIDI note ON that beat has long been sent — and
-- the new region's first note then fires too: a flam. To keep the old note from ever going out, the
-- transport is stopped FLAM_GUARD seconds before the processing position reaches the beat (that must
-- be more than one audio block), then playback of the new song is started exactly on the beat.
-- The old song's last few milliseconds before the beat are dropped; the new song's downbeat is on time.
local FLAM_GUARD = 0.025

-- Returns true if the jump is now scheduled, false if the caller should just do it now.
local function schedule_quantized_jump(pos)
  local ok, scheduled = pcall(function()
    if (reaper.GetPlayState() & 1) ~= 1 then return false end
    local rate = reaper.Master_GetPlayRate(0)
    if not rate or rate <= 0 then rate = 1 end
    local pp = reaper.GetPlayPosition2()                  -- where REAPER is generating audio/MIDI right now
    local qn0 = reaper.TimeMap2_timeToQN(0, pp)
    local next_qn = math.floor(qn0) + 1
    local wait_play, skipped = 0, 0
    for _ = 1, 3 do
      local t_beat = reaper.TimeMap2_QNToTime(0, next_qn)
      wait_play = (t_beat - pp) / rate                    -- wall seconds until processing reaches the beat
      if wait_play - FLAM_GUARD >= 0.005 then break end   -- too close to stop in time — take the next beat
      next_qn = next_qn + 1
      skipped = skipped + 1
    end
    local t0 = reaper.time_precise()
    local beat_len = (reaper.TimeMap2_QNToTime(0, next_qn + 1) - reaper.TimeMap2_QNToTime(0, next_qn)) / rate
    pending_jump = { pos = pos, stop_at = t0 + wait_play - FLAM_GUARD, play_at = t0 + wait_play,
                     planned_wait = wait_play, beat_len = beat_len, skipped = skipped }
    return true
  end)
  return ok and scheduled or false
end

-- Called every tick. REAPER's defer loop only runs ~30x a second, which would put the
-- jump up to ~30 ms off the beat — so once it's due within the next tick or so, wait out
-- the last few milliseconds right here (stop, then start on the beat: at most ~75 ms in all).
local function service_pending_jump()
  if not pending_jump then return end
  if (reaper.GetPlayState() & 1) ~= 1 then pending_jump = nil; return end   -- stopped in the meantime
  if pending_jump.stop_at - reaper.time_precise() > 0.05 then return end
  local j = pending_jump
  pending_jump = nil
  while reaper.time_precise() < j.stop_at do end
  local t_stop = reaper.time_precise()
  reaper.Main_OnCommand(1016, 0)           -- stop (before the old note's MIDI goes out; also ends smooth seek's say)
  reaper.SetEditCurPos(j.pos, true, false) -- cursor to the new song (stopped, so no smooth seek)
  while reaper.time_precise() < j.play_at do end
  local t_play = reaper.time_precise()
  reaper.Main_OnCommand(1007, 0)           -- play: the new song's first note lands on the beat
  local t_done = reaper.time_precise()
  -- Timing diagnostics (shown in genius_state.json as "jump_diag"): how long we waited, how far off
  -- the stop / play calls were from plan, how long the calls themselves took, and (filled in a
  -- moment later, see service_jump_verify) how late REAPER's audio actually started.
  jump_diag = { planned_wait_ms = j.planned_wait * 1000, beat_ms = j.beat_len * 1000, skipped_beats = j.skipped,
                stop_late_ms = (t_stop - j.stop_at) * 1000, play_late_ms = (t_play - j.play_at) * 1000,
                calls_ms = (t_done - t_stop) * 1000, start_lag_ms = nil }
  jump_verify = { at = t_play + 0.25, t_play = t_play, pos = j.pos }
end

-- A quarter of a second after the new song was started, see where REAPER's audio really is.
-- If it is behind where it should be, REAPER was slow to start (loading the new position from disk).
local function service_jump_verify()
  if not jump_verify or reaper.time_precise() < jump_verify.at then return end
  local v = jump_verify
  jump_verify = nil
  local ok, lag = pcall(function()
    if (reaper.GetPlayState() & 1) ~= 1 then return nil end
    local rate = reaper.Master_GetPlayRate(0)
    if not rate or rate <= 0 then rate = 1 end
    local expected = v.pos + (reaper.time_precise() - v.t_play) * rate
    return (expected - reaper.GetPlayPosition2()) / rate * 1000
  end)
  if jump_diag then jump_diag.start_lag_ms = (ok and lag) or nil end
end
-- ────────────────────────────────────────────────────────────────────────────

local function process_command()
  local raw = read_file(CMD_FILE)
  if not raw or raw == "" then return end
  local cmd_id = raw:match('"id":"([^"]+)"')
  if not cmd_id or cmd_id == last_cmd_id then return end
  last_cmd_id = cmd_id

  -- A command that sat in the file for a few seconds (REAPER or this script wasn't running when it was written) is
  -- stale: don't act on it now, so nothing queued while disconnected fires all at once on reconnect.
  local ts = tonumber(raw:match('"ts":(%d+)'))
  if ts and math.abs(os.time() - ts) > 5 then write_file(CMD_FILE, ""); return end

  -- Quit command: stops the defer loop so Reaper releases the script file
  if raw:match('"quit":true') then
    _should_quit = true
    write_file(CMD_FILE, "")
    return
  end

  local pos      = raw:match('"pos":([%d%.%-]+)')
  local action   = raw:match('"action":(%d+)')
  local loop_pos = raw:match('"loop_pos":([%d%.%-]+)')
  local quantize = raw:match('"quantize":true') ~= nil

  -- A new command (stop, another song, a loop seek...) replaces a jump still waiting for its beat.
  pending_jump = nil

  -- Song change while playing: line it up with the next quarter note (and we're already playing).
  if quantize and pos and schedule_quantized_jump(tonumber(pos)) then
    write_file(CMD_FILE, "")
    return
  end

  if loop_pos then
    -- Seek to loop start; if Reaper already stopped at region end, restart playback
    reaper.SetEditCurPos(tonumber(loop_pos), true, true)
    if reaper.GetPlayState() ~= 1 then
      reaper.Main_OnCommand(1007, 0)  -- restart play from new cursor position
    end
  end

  if pos then
    reaper.Main_OnCommand(1016, 0)
    reaper.SetEditCurPos(tonumber(pos), true, false)
  end

  if action then
    reaper.Main_OnCommand(tonumber(action), 0)
  end

  local open_proj = raw:match('"open_project":"([^"]+)"')
  if open_proj then
    reaper.Main_OnCommand(40026, 0)  -- save current
    open_proj = open_proj:gsub("\\\\", "\\")
    reaper.Main_openProject(open_proj)
  end

  write_file(CMD_FILE, "")
end

-- ── Self-update ─────────────────────────────────────────────────────────────
-- The companion app copies a newer genius_bridge.lua over this file whenever it starts. REAPER keeps running
-- the copy it loaded, so every ~2 seconds look at the file: if it changed (and still compiles), hand over to
-- the new copy — no need to restart the script or REAPER. A broken copy is ignored; this one keeps running.
local SCRIPT_PATH = reaper.GetResourcePath() .. "/Scripts/genius_bridge.lua"
local loaded_src = read_file(SCRIPT_PATH)
local last_src_check = 0

local function check_for_update()
  local now = reaper.time_precise()
  if now - last_src_check < 2 then return false end
  last_src_check = now
  local src = read_file(SCRIPT_PATH)
  if not src or src == "" or src == loaded_src then return false end
  local fn = load(src, "=genius_bridge.lua")
  if not fn then return false end                         -- doesn't compile: keep running this one
  _should_quit = true                                     -- this loop ends…
  reaper.SetExtState("GeniusSetList", "running", "0", false)   -- …so the new copy's "already running" check passes
  reaper.defer(function() fn() end)                       -- …and the new copy starts on the next cycle
  return true
end
-- ────────────────────────────────────────────────────────────────────────────

local function tick()
  if check_for_update() then return end
  -- longest gap between ticks in the last couple of seconds (a slow bridge loop = late jumps)
  local now = reaper.time_precise()
  if last_tick_t then
    local gap = now - last_tick_t
    if now - tick_gap_window_start > 2 then tick_gap_max, tick_gap_window_start = 0, now end
    if gap > tick_gap_max then tick_gap_max = gap end
  else
    tick_gap_window_start = now
  end
  last_tick_t = now
  service_pending_jump()
  service_jump_verify()
  process_command()
  pcall(process_announce)
  if _should_quit then return end  -- stop deferring; Reaper releases the file
  reaper.SetExtState("GeniusSetList", "heartbeat", tostring(os.time()), false)
  write_file(STATE_FILE, collect_state())
  reaper.defer(tick)
end

reaper.defer(tick)
