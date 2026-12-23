import { useState, useEffect, useRef, useCallback, useReducer } from "react";
import React from "react";
import {
  DndContext, closestCenter, pointerWithin, PointerSensor, KeyboardSensor,
  useSensor, useSensors, DragOverlay, useDraggable, useDroppable,
} from "@dnd-kit/core";
import {
  arrayMove, SortableContext, verticalListSortingStrategy,
  sortableKeyboardCoordinates, useSortable,
} from "@dnd-kit/sortable";
import { CSS } from "@dnd-kit/utilities";
import "./App.css";
import {
  MAX_NEST, findNode, updateNode, removeNode, insertNode, insertAfter, isInside, canNest, canAddSection,
  playOrder, sequence, targetOf, itemsOf, sections, mapSections, moveNode, dropSpot, isBranch, findRegion, withRegion, syncRegions,
} from "./setlistTree";
import { buildSetlistEmail } from "./setlistEmail";

// ─────────────────────────────────────────────────────────────────────────────
// Pairing token — the Android WebView navigates here as .../?token=<token>
// after the user scans the companion's QR code. Read it once, remember it in
// localStorage (so a plain reload doesn't need the query string again), then
// strip it from the address bar. Every REST call and the WS connection send
// it back so the companion's require_token() dependency accepts them.
// ─────────────────────────────────────────────────────────────────────────────
const urlToken = new URLSearchParams(window.location.search).get("token");
if (urlToken) {
  localStorage.setItem("pairToken", urlToken);
  const url = new URL(window.location.href);
  url.searchParams.delete("token");
  window.history.replaceState({}, "", url.toString());
}
const PAIR_TOKEN = urlToken || localStorage.getItem("pairToken") || "";

// Stable per-install identifier — lets the tray app designate exactly one
// connected device as "admin" (Edit mode allowed); every other device is
// held to Stage view. Generated once and reused for the life of this
// browser/WebView install; unrelated to the pairing token.
function getOrCreateDeviceId() {
  let id = localStorage.getItem("deviceId");
  if (!id) {
    id = (crypto.randomUUID ? crypto.randomUUID() : `dev_${Date.now()}_${Math.random().toString(36).slice(2)}`);
    localStorage.setItem("deviceId", id);
  }
  return id;
}
const DEVICE_ID = getOrCreateDeviceId();

// A real, human-chosen name — not a guessed "iPhone · Safari" — so the tray's
// admin picker is actually legible ("Kyle's Phone" vs. three identical
// "Android · Chrome" entries with no way to tell them apart). The Android app
// asks for this on its native pairing screen and passes it here as
// ?device_label=...; a plain-browser connection gets asked by DeviceNameGate
// below instead. Either way it's required — there's no auto-guess fallback
// used as the actual label, only as a suggested starting point to edit.
//
// Unlike the pair token, this only SEEDS localStorage if it's empty — once
// set (by either this seed or a rename in the Console drawer), it sticks.
// Otherwise Android would silently clobber a Console-drawer rename back to
// its own stored name on every app relaunch.
const urlDeviceLabel = new URLSearchParams(window.location.search).get("device_label");
if (urlDeviceLabel && !localStorage.getItem("deviceLabel")) {
  localStorage.setItem("deviceLabel", urlDeviceLabel);
}
if (new URL(window.location.href).searchParams.has("device_label")) {
  const url = new URL(window.location.href);
  url.searchParams.delete("device_label");
  window.history.replaceState({}, "", url.toString());
}
const HAS_DEVICE_LABEL = !!localStorage.getItem("deviceLabel");

function guessDeviceLabel() {
  const ua = navigator.userAgent || "";
  const platform = /iPhone|iPad/.test(ua) ? "iPhone/iPad"
    : /Android/.test(ua) ? "Android"
    : /Macintosh/.test(ua) ? "Mac"
    : /Windows/.test(ua) ? "Windows"
    : "Device";
  const browser = /CriOS|Chrome/.test(ua) ? "Chrome"
    : /Safari/.test(ua) ? "Safari"
    : /Firefox/.test(ua) ? "Firefox"
    : "Browser";
  return `${platform} · ${browser}`;
}
function getDeviceLabel() {
  return localStorage.getItem("deviceLabel") || guessDeviceLabel();
}

// Every fetch() call in this file targets the companion API with a relative
// path — rather than threading the Authorization header through every call
// site, attach it once here so existing fetch(...) calls need no changes.
const _rawFetch = window.fetch.bind(window);
// The live WebSocket session (set when the companion says hello, cleared when the socket closes). Play/stop/seek
// need one: while disconnected they're dropped on the spot — not held up in the network to fire all at once when the
// connection comes back — and each one is stamped so the companion can refuse it if it nevertheless arrives late.
const LIVE = { sid: null, at: 0 };
const TRANSPORT_PATH = /^\/(play|pause|stop|seek|play-selected|loop-seek|tiebreak|tiebreak\/step|midi\/send-cc|midi-reset)(\?|$)/;
window.fetch = (input, init = {}) => {
  const headers = { ...(init.headers || {}), "X-Device-Id": DEVICE_ID };
  if (PAIR_TOKEN) headers["Authorization"] = `Bearer ${PAIR_TOKEN}`;
  if (typeof input === "string" && TRANSPORT_PATH.test(input)) {
    if (!LIVE.sid) {
      return Promise.resolve(new Response(JSON.stringify({ detail: "Not connected — ignored" }),
        { status: 409, headers: { "Content-Type": "application/json" } }));
    }
    headers["X-Session"] = LIVE.sid;
    headers["X-Session-Age"] = String(Math.round(performance.now() - LIVE.at));
  }
  return _rawFetch(input, { ...init, headers });
};

const API = "";
// In dev (port 3000) webpack-dev-server claims /ws for HMR — connect directly to the backend instead
const wsParams = new URLSearchParams({ device_id: DEVICE_ID, device: getDeviceLabel() });
if (PAIR_TOKEN) wsParams.set("token", PAIR_TOKEN);
const WS_URL = (window.location.port === "3000"
  ? "ws://127.0.0.1:9760/ws"
  : `ws://${window.location.host}/ws`) + `?${wsParams.toString()}`;

// ─────────────────────────────────────────────────────────────────────────────
// Helpers
// ─────────────────────────────────────────────────────────────────────────────
const fmt = s => { const m = Math.floor(s/60), sec = Math.floor(s%60); return `${m}:${sec.toString().padStart(2,"0")}`; };
const fmtClock = s => { const t = Math.max(0, s); const m = Math.floor(t/60), sec = Math.floor(t%60); return `${m.toString().padStart(2,"0")}:${sec.toString().padStart(2,"0")}`; };
const rppName = path => path ? path.replace(/\\/g, "/").split("/").pop().replace(/\.rpp$/i, "") : "";
const uid = () => `sl_${Date.now()}_${Math.random().toString(36).slice(2)}`;

// ─────────────────────────────────────────────────────────────────────────────
// Setlist persistence — saved to disk via backend API (survives rebuilds)
// ─────────────────────────────────────────────────────────────────────────────
async function loadAllSetlistsFromDisk() {
  try {
    const data = await fetch(`${API}/setlists`).then(r => r.json());
    return Array.isArray(data) ? data : [];
  } catch { return []; }
}

async function saveAllSetlistsToDisk(lists) {
  try {
    await fetch(`${API}/setlists`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ setlists: lists }),
    });
  } catch (e) { console.error("Failed to save setlists:", e); }
}
function makeNewSetlist(name = "New Setlist", rppPath = "") {
  return { id: uid(), name, rppPath, items: [], midiDevices: [], createdAt: Date.now() };
}

// A copy of a setlist with everything in it. Every song and section gets an id of its own: votes look songs up by id
// across all setlists, so a copy must not share them with the original.
function copySetlist(source, name, rppPath) {
  const renumber = nodes => (nodes || []).map(n => ({ ...n, id: uid(), ...(n.children ? { children: renumber(n.children) } : {}) }));
  const { lastUsed, ...rest } = JSON.parse(JSON.stringify(source));
  return { ...rest, id: uid(), name, rppPath, items: renumber(rest.items), createdAt: Date.now() };
}

function copyName(name, lists) {
  const taken = new Set(lists.map(s => s.name));
  let next = `${name} copy`;
  for (let n = 2; taken.has(next); n++) next = `${name} copy ${n}`;
  return next;
}

// ─────────────────────────────────────────────────────────────────────────────
// DeviceNameGate — blocks the whole app until this device has a real name.
// Only shown when HAS_DEVICE_LABEL is false; on submit, saves the name and
// reloads so every module-level const that bakes the label into a URL
// (WS_URL, etc.) picks it up fresh rather than needing live re-computation.
// ─────────────────────────────────────────────────────────────────────────────
function DeviceNameGate() {
  const [name, setName] = useState(guessDeviceLabel());
  function submit() {
    const trimmed = name.trim();
    if (!trimmed) return;
    localStorage.setItem("deviceLabel", trimmed);
    window.location.reload();
  }
  return (
    <div className="overlay welcome-overlay">
      <div className="welcome-modal" onClick={e => e.stopPropagation()}>
        <div className="welcome-header">
          <span className="logo-gem">◈</span>
          <span className="welcome-title">NAME THIS DEVICE</span>
        </div>
        <div className="welcome-body">
          <p className="welcome-subtitle">
            Whoever's running the show needs to tell devices apart at a glance —
            give this one a name (e.g. "Kyle's Phone", "Stage Left Tablet").
          </p>
          <input className="modal-input" autoFocus value={name} maxLength={40}
            onChange={e => setName(e.target.value)}
            onKeyDown={e => e.key === "Enter" && submit()}
            placeholder="Device name" spellCheck={false} />
        </div>
        <div className="welcome-footer">
          <button className="welcome-start-btn" onClick={submit} disabled={!name.trim()}>CONTINUE</button>
        </div>
      </div>
    </div>
  );
}

// ─────────────────────────────────────────────────────────────────────────────
// RegionRow (browser panel)
// ─────────────────────────────────────────────────────────────────────────────
// The one line the band sees under NOW PLAYING while the audience votes: who's ahead.
function voteLine(v) {
  if (!v) return null;
  const best = Math.max(...v.options.map(o => o.votes));
  const ahead = best > 0 ? v.options.filter(o => o.votes === best).map(o => o.text) : [];
  return { final: v.final, ended: v.ended, leading: ahead.length ? `${ahead.join(" / ")} · ${best}` : "No votes yet" };
}

// Turns a setlist item into an audience vote: what's asked, the choices and how long it stays open.
const OLD_QUESTIONS = ["What should we play next?", "VOTE FOR THE NEXT SONG NOW! CHECK DISCORD", "VOTE FOR THE NEXT SONG NOW!"];   // earlier defaults
function VoteEditor({ item, songNames, onSave, onRemove, onClose }) {
  const [question, setQuestion] = useState(item.vote?.question && !OLD_QUESTIONS.includes(item.vote.question) ? item.vote.question : "");
  // a folder ("pick a cover") offers the songs inside it, so there's nothing to type
  const folderSongs = [...new Set((item.children || []).map(c => c.name))].slice(0, 10);
  const isFolder = folderSongs.length > 1;
  const [options, setOptions] = useState(item.vote?.options?.length ? item.vote.options : ["", ""]);
  const chooser = !!(item.isFolder && item.keycommand);   // a vote without being marked (votes.py)
  const [when, setWhen] = useState(item.vote?.when || (chooser ? "early" : "before"));
  const [after, setAfter] = useState(item.vote?.after || 10);
  const [note, setNote] = useState("");
  const vote = { question: question.trim(), options: isFolder ? folderSongs : options.map(o => o.trim()).filter(Boolean), when, after };
  const usable = new Set(vote.options.map(o => o.toLowerCase())).size >= 2;
  const upNext = usable ? `UP NEXT: ${vote.options.slice(0, -1).join(", ")} OR ${vote.options[vote.options.length - 1]}?` : "UP NEXT: …";
  const setOption = (i, text) => setOptions(list => list.map((o, k) => (k === i ? text : o)));
  function addSong(name) {
    if (!name) return;
    setOptions(list => {
      const free = list.findIndex(o => !o.trim());
      if (free >= 0) return list.map((o, k) => (k === free ? name.slice(0, 55) : o));
      return list.length < 10 ? [...list, name.slice(0, 55)] : list;
    });
  }
  async function sendNow() {
    setNote("Posting…");
    try {
      const r = await fetch(`${API}/audience/vote`, { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ item_id: item.id, folder: isFolder, ...vote }) });
      const d = await r.json().catch(() => ({}));
      if (!r.ok) { setNote(typeof d.detail === "string" ? d.detail : "Couldn't post the vote"); return; }
      onSave(vote);
    } catch (e) { setNote("Can't reach the PC"); }
  }
  return (
    <div className="overlay confirm-overlay" onClick={onClose}>
      <div className="confirm-dlg vote-dlg" onClick={e => e.stopPropagation()}>
        <div className="confirm-title">AUDIENCE VOTE · {item.name}</div>
        <p className="vote-hint">Posted in the Discord chat while the show is open. People vote by typing 1, 2, 3…</p>
        <label className="modal-label">VOTING STARTS</label>
        <select className="modal-input" value={when} onChange={e => setWhen(e.target.value)}>
          <option value="early">A few seconds into the song before</option>
          <option value="before">Halfway through the song before</option>
          <option value="start">When this song starts</option>
        </select>
        {when === "early" && (
          <select className="modal-input" value={after} onChange={e => setAfter(Number(e.target.value))} aria-label="Seconds into the song before">
            {[5, 10, 15, 20, 30, 45, 60].map(n => <option key={n} value={n}>{n} seconds in</option>)}
          </select>
        )}
        <p className="vote-hint">{isFolder ? "Voting stays open until one of these songs starts." : "Voting stays open until the next song starts."}</p>
        <label className="modal-label">HEADING</label>
        <input className="modal-input" value={question} maxLength={200} placeholder={upNext} onChange={e => setQuestion(e.target.value)} />
        <label className="modal-label">CHOICES{isFolder ? " · THE SONGS IN THIS FOLDER" : ""}</label>
        {isFolder ? (
          <ul className="vote-songs">{folderSongs.map(n => <li key={n}>{n}</li>)}</ul>
        ) : (<>
          {options.map((o, i) => (
            <div className="vote-opt" key={i}>
              <input className="modal-input" value={o} maxLength={55} placeholder={`Choice ${i + 1}`} onChange={e => setOption(i, e.target.value)} />
              {options.length > 2 && <button className="sl-btn remove" onClick={() => setOptions(list => list.filter((_, k) => k !== i))} title="Remove choice">✕</button>}
            </div>
          ))}
          <div className="vote-add">
            <select className="modal-input" value="" onChange={e => addSong(e.target.value)}>
              <option value="">+ Add a song…</option>
              {songNames.map(n => <option key={n} value={n}>{n}</option>)}
            </select>
            {options.length < 10 && <button className="modal-cancel" onClick={() => setOptions(list => [...list, ""])}>+ Choice</button>}
          </div>
        </>)}
        {note && <p className="vote-hint">{note}</p>}
        <div className="confirm-actions vote-actions">
          {item.vote && <button className="modal-cancel" onClick={onRemove}>{chooser ? "Use defaults" : "Not a vote"}</button>}
          <button className="modal-cancel" disabled={!usable} onClick={sendNow}>Send now</button>
          <button className="modal-cancel" onClick={onClose}>Cancel</button>
          <button className="modal-confirm" disabled={!usable} onClick={() => onSave(vote)}>Save</button>
        </div>
      </div>
    </div>
  );
}

// One more row of the region list that can be dragged into a section or folder of the setlist.
function DraggableRegionRow(props) {
  const { attributes, listeners, setNodeRef, isDragging } = useDraggable({ id: "region:" + props.region.id, data: { region: props.region } });
  return <RegionRow {...props} dragRef={setNodeRef} dragProps={{ ...attributes, ...listeners }} dragging={isDragging} />;
}

// The words the announcer will say for a song, under its name.
function SayLine({ say }) {
  if (!say) return null;
  return <span className={`region-row-say${say.custom ? " custom" : ""}${say.silent ? " silent" : ""}`} title="What the announcer says">
    {say.silent ? "🔇 Not announced" : `🔊 ${say.text}`}
  </span>;
}

function RegionRow({ region, highlighted, added, onClick, onAdd, onPlay, dragRef, dragProps, dragging, say, onMenu }) {
  return (
    <div
      ref={dragRef} {...dragProps}
      className={`region-row${highlighted ? " hl" : ""}${added ? " added" : ""}${dragging ? " dragging" : ""}`}
      style={{ "--rc": region.color }}
      onClick={onClick}
      onContextMenu={onMenu ? e => { e.preventDefault(); onMenu(region, e); } : undefined}
    >
      <span className="region-dot" style={{ background: region.color }} />
      <div className="region-row-info">
        <span className="region-row-name">{region.name}</span>
        <span className="region-row-time">{fmt(region.start)}–{fmt(region.end)} · {fmt(region.end - region.start)}</span>
        <SayLine say={say} />
      </div>
      {onPlay && <button className="row-play" onClick={e => { e.stopPropagation(); onPlay(region); }} title="Play in Reaper">▶</button>}
      <button className="row-add" onClick={e => { e.stopPropagation(); onAdd(region); }} title="Add to setlist">{added ? "✓" : "+"}</button>
    </div>
  );
}

// ─────────────────────────────────────────────────────────────────────────────
// Child row (inside a folder item)
// ─────────────────────────────────────────────────────────────────────────────
function ChildRow({ child, parentIdx, childIdx, isSelected, isCurrent, isPlaying, editMode, onSelect, onRemove, onPlay, onPause, onReplace, position, dragAttrs, dragListeners, onEditVote, say }) {
  const live = child; // caller passes getLiveItem(child) already
  const dur = live.end - live.start;
  const progress = isCurrent && dur > 0 ? Math.max(0, Math.min(1, (position - live.start) / dur)) : 0;
  return (
    <div className={"child-row" + (isCurrent ? " current" : "") + (isCurrent && isPlaying ? " playing" : "")}
      onContextMenu={editMode && onReplace ? e => { e.preventDefault(); onReplace(child, e); } : undefined}>
      {isCurrent && progress > 0 && <div className="sl-progress-fill" style={{width: (progress*100)+"%"}} />}
      <div className="child-connector" />
      {editMode && dragListeners && (
        <div className="sl-drag child-drag" {...dragAttrs} {...dragListeners} title="Drag to reorder">⣿</div>
      )}
      <div className="sl-color" style={{background: live.color}} />
      <div className="sl-info">
        <div className="sl-name-col">
          <span className="sl-name">{live.name}</span>
          <SayLine say={say} />
        </div>
        {live.vote && <span className="sl-badge vote-badge">VOTE</span>}
        <span className="sl-dur">{fmt(live.end - live.start)}</span>
      </div>
      <div className="sl-actions">
        {editMode ? (<>
          <button className={"sl-btn" + (isSelected ? " sel-child" : "")} onClick={onSelect} title="Use this for total time">●</button>
          {onEditVote && <button className={"sl-btn" + (live.vote || (live.isFolder && live.keycommand) ? " vote-on" : "")} onClick={() => onEditVote(live)} title="Audience vote">🗳</button>}
          <button className="sl-btn remove" onClick={onRemove} title="Remove">✕</button>
        </>) : (
          isCurrent && isPlaying
            ? <button className="sl-btn pause" onClick={onPause} title="Pause">⏸</button>
            : <button className="sl-btn play" onClick={onPlay} title="Play">▶</button>
        )}
      </div>
    </div>
  );
}

// ─────────────────────────────────────────────────────────────────────────────
// ContainerHeader component
// ─────────────────────────────────────────────────────────────────────────────
function ContainerHeader({ item, editMode, highlighted, onCollapse, onRename, onRemove, onAddChild, onAddSection, onToggleSoundcheck, onToggleDisabled, onSelectFirst, activeChildName, hasPACWaiting, totalTime, dragAttrs, dragListeners }) {
  const [editing, setEditing] = React.useState(false);
  const [name, setName] = React.useState(item.name);
  function commit() { setEditing(false); onRename(item.id, name); }
  // dropping a song (or a section) on the header puts it into the section
  const { setNodeRef, isOver } = useDroppable({ id: "hdr:" + item.id, disabled: !editMode });
  return (
    <div ref={setNodeRef} className={`container-header${item.isSoundcheck ? " soundcheck-hdr" : ""}${item.disabled ? " disabled-hdr" : ""}${highlighted ? " highlighted" : ""}${isOver ? " drop-over" : ""}`}
      onClick={e => { if (!editing && !e.target.closest("button, input")) onSelectFirst?.(); }}>
      {editMode && (
        <div className="container-drag" {...dragAttrs} {...dragListeners} title="Drag to reorder">⣿</div>
      )}
      <button className="container-collapse-btn" onClick={() => onCollapse(item.id)}>
        {item.collapsed ? "▶" : "▼"}
      </button>
      {editing ? (
        <input className="container-name-input" autoFocus value={name}
          onChange={e => setName(e.target.value)}
          onBlur={commit}
          onKeyDown={e => { if(e.key==="Enter") commit(); if(e.key==="Escape") setEditing(false); }} />
      ) : (
        <span className="container-name"
          onDoubleClick={() => editMode && setEditing(true)}>
          {item.name}
          {activeChildName && <span style={{color:'var(--blue)',marginLeft:8,fontWeight:400,textTransform:'none',fontSize:'0.85em'}}>→ {activeChildName}</span>}
        </span>
      )}
      {totalTime && <span className="container-total-time" title="Length of this section">{totalTime}</span>}
      {hasPACWaiting && <span className="waiting-input-flash">WAITING</span>}
      {editMode && (
        <div className="container-actions">
          <button className="container-btn" onClick={() => onAddChild(item.id)} title="Add highlighted region">+ Region</button>
          {onAddSection && <button className="container-btn" onClick={() => onAddSection(item.id)} title="Add a section inside this one">+ Section</button>}
          <button
            className={`container-btn sq${item.isSoundcheck ? " soundcheck-active" : ""}`}
            onClick={() => onToggleSoundcheck(item.id)}
            title="Toggle soundcheck (manual play only, excluded from auto-advance)">
            SC
          </button>
          <button
            className={`container-btn sq${item.disabled ? " disabled-off" : " disabled-on"}`}
            onClick={() => onToggleDisabled(item.id)}
            title="Disable section (hidden in stage view, excluded from playback)">
            {item.disabled ? "OFF" : "ON"}
          </button>
          <button className="container-btn sq remove" onClick={() => onRemove(item.id)} title="Remove section">✕</button>
        </div>
      )}
    </div>
  );
}

// ─────────────────────────────────────────────────────────────────────────────
// Sortable container block wrapper
// ─────────────────────────────────────────────────────────────────────────────
function SortableContainerBlock({ id, editMode, className, children }) {
  const { attributes, listeners, setNodeRef, transform, transition, isDragging, isOver } =
    useSortable({ id, disabled: !editMode });
  return (
    <div
      ref={setNodeRef}
      style={{ transform: CSS.Transform.toString(transform), transition, opacity: isDragging ? 0.2 : 1 }}
      className={`container-block${className ? " " + className : ""}${isOver && !isDragging ? " drop-before" : ""}`}
    >
      {children({ dragAttrs: attributes, dragListeners: listeners })}
    </div>
  );
}

// ─────────────────────────────────────────────────────────────────────────────
// Sortable PAC leaf wrapper
// ─────────────────────────────────────────────────────────────────────────────
function SortableLeafItem({ id, disabled, children }) {
  const { attributes, listeners, setNodeRef, transform, transition, isDragging, isOver } =
    useSortable({ id, disabled });
  return (
    <div
      ref={setNodeRef}
      className={isOver && !isDragging ? "drop-before" : undefined}
      style={{ transform: CSS.Transform.toString(transform), transition, opacity: isDragging ? 0.2 : 1 }}
    >
      {children(attributes, listeners)}
    </div>
  );
}

// The strip at the end of a section's or folder's list (and of the whole setlist) that a dragged song is dropped on
// to go in there. Only there while something is being dragged.
function DropZone({ id, label, dragging }) {
  const { setNodeRef, isOver } = useDroppable({ id });
  if (!dragging) return null;
  return <div ref={setNodeRef} className={"drop-zone" + (isOver ? " over" : "")}>{label}</div>;
}

// ─────────────────────────────────────────────────────────────────────────────
// The tie breaker: one list of regions per REAPER project, offered as the last choice of every song choice in every
// setlist of that project. The PC plays it through and then goes back to the choice (companion/sequencer.py).
function TieBreakerPanel({ items, regions, project, dragging, onChange }) {
  const { setNodeRef, isOver } = useDroppable({ id: "tiebreak" });
  const [open, setOpen] = useState(false);
  const move = (i, by) => {
    const next = [...items];
    [next[i], next[i + by]] = [next[i + by], next[i]];
    onChange(next);
  };
  return (
    <div ref={setNodeRef} className={"tie-panel" + (dragging ? " dragging" : "") + (isOver && dragging ? " over" : "")}>
      <button className="tie-hdr" onClick={() => setOpen(o => !o)}>
        <span>{open ? "▼" : "▶"} ⚖ TIE BREAKER</span>
        <span className="tie-count">{dragging ? "drop a region here" : items.length ? `${items.length} song${items.length > 1 ? "s" : ""}` : "not built yet"}</span>
      </button>
      {open && (!project
        ? <p className="tie-hint">Open the project in REAPER to build its tie breaker.</p>
        : <div className="tie-body">
            <p className="tie-hint">Built once for this REAPER project. It is the last choice of every song choice: these play in order, then the choice comes back. A section switched to ∞ repeats until you press Next. While it plays, Next / Prev and the arrow keys move between these sections.</p>
            {items.map((it, i) => {
              const r = findRegion(it, regions);
              return (
                <div key={it.id} className="tie-row">
                  <span className="tie-num">{i + 1}</span>
                  <span className="sl-color" style={{ background: r?.color || it.color }} />
                  <span className={"tie-name" + (r ? "" : " missing")}>{r ? r.name : `${it.name} (not in REAPER)`}</span>
                  <button className={"sl-flag-btn tie-loop" + (it.infiniteLoop ? " active" : "")} aria-pressed={!!it.infiniteLoop}
                    onClick={() => onChange(items.map((x, k) => k === i ? { ...x, infiniteLoop: !x.infiniteLoop } : x))}
                    title="Infinite loop: repeats until you press Next">∞</button>
                  <button className="sl-btn" disabled={i === 0} onClick={() => move(i, -1)} title="Move up">▲</button>
                  <button className="sl-btn" disabled={i === items.length - 1} onClick={() => move(i, 1)} title="Move down">▼</button>
                  <button className="sl-btn remove" onClick={() => onChange(items.filter((_, k) => k !== i))} title="Remove">✕</button>
                </div>
              );
            })}
            <select className="sd-select tie-add" value="" onChange={e => {
              const r = regions.find(x => String(x.id) === e.target.value);
              if (r) onChange([...items, tieEntry(r)]);
            }}>
              <option value="">+ Add a region…</option>
              {regions.map(r => <option key={r.id} value={r.id}>{r.name}</option>)}
            </select>
          </div>)}
    </div>
  );
}
// (no region_id: that one is made of the position, and a deleted entry mustn't become whatever sits there now)
const tieEntry = r => ({ id: uid(), rid: r.rid, guid: r.guid, name: r.name, start: r.start, end: r.end, color: r.color });

// ─────────────────────────────────────────────────────────────────────────────
// Sortable setlist row
// ─────────────────────────────────────────────────────────────────────────────
function SetlistRow({ item, index, displayIndex, isCurrent, isPlaying, editMode, onPlay, onPause, onRemove, onFocus, isFocused, position, onToggleLoop, onToggleFolder, onToggleCollapsed, onToggleKeycommand, onEditVote, onReplace, say }) {
  const { attributes, listeners, setNodeRef, transform, transition, isDragging, isOver } =
    useSortable({ id: item.id, disabled: !editMode });
  // a folder takes a dropped song in
  const { setNodeRef: setDropRef, isOver: isOverFolder } = useDroppable({ id: "hdr:" + item.id, disabled: !editMode || !item.isFolder });
  const ref = useRef(null);
  useEffect(() => { if (isFocused && ref.current) ref.current.focus(); }, [isFocused]);

  const dur = item.end - item.start;
  const progress = (isCurrent && dur > 0)
    ? Math.max(0, Math.min(1, (position - item.start) / dur))
    : 0;

  return (
    <div
      ref={el => { setNodeRef(el); setDropRef(el); ref.current = el; }}
      style={{ transform: CSS.Transform.toString(transform), transition, opacity: isDragging ? 0.2 : 1 }}
      className={"sl-row" + (isCurrent ? " current" : "") + (isCurrent && isPlaying ? " playing" : "") + (isFocused ? " focused" : "") + (isOverFolder ? " drop-over" : isOver && !isDragging ? " drop-before" : "")}
      tabIndex={0} onFocus={onFocus}
      onDoubleClick={() => onPlay(item, index)}
      onContextMenu={editMode && onReplace ? e => { e.preventDefault(); onReplace(item, e); } : undefined}
    >
      {isCurrent && progress > 0 && (
        <div className="sl-progress-fill" style={{ width: (progress * 100) + "%" }} />
      )}
      <div className="sl-num">{displayIndex ?? (index + 1)}</div>
      <div className="sl-color" style={{ background: item.color }} />
      {editMode && <div className="sl-drag" {...attributes} {...listeners} title="Drag">⣿</div>}
      <div className="sl-info">
        <div className="sl-name-col">
          <span className="sl-name">{item.name}</span>
          <SayLine say={say} />
        </div>
        {item.infiniteLoop && <span className="sl-badge loop-badge">∞</span>}
        {item.isFolder && <span className="sl-badge folder-badge">⊞ {(item.children||[]).length}</span>}
        {item.isFolder && item.keycommand && <span className="sl-badge kc-folder-badge">⌨</span>}
        {(item.vote || (item.isFolder && item.keycommand)) && <span className="sl-badge vote-badge">VOTE</span>}
        <span className="sl-dur">{fmt(item.end - item.start)}</span>
      </div>
      {editMode ? (
        <div className="sl-actions">
          {isCurrent && isPlaying
            ? <button className="sl-btn pause" onClick={onPause} title="Pause">⏸</button>
            : <button className="sl-btn play" onClick={() => onPlay(item, index)} title="Play">▶</button>}
          <button className="sl-btn remove" onClick={() => onRemove(item.id)} title="Remove">✕</button>
          <div className="sl-flags">
            <button className={"sl-flag-btn" + (item.infiniteLoop ? " active" : "")} onClick={e => { e.stopPropagation(); onToggleLoop(item.id); }} title="Infinite loop">∞</button>
            <button className={"sl-flag-btn" + (item.isFolder ? " active" : "")} onClick={e => { e.stopPropagation(); onToggleFolder(item.id); }} title="Folder/nested">⊞</button>
            {item.isFolder && <button className="sl-flag-btn" onClick={e => { e.stopPropagation(); onToggleCollapsed(item.id); }} title="Expand/collapse">{item.collapsed ? "▶" : "▼"}</button>}
            {item.isFolder && (
              <button className={"sl-flag-btn" + (item.keycommand ? " active" : "")}
                onClick={e => { e.stopPropagation(); onToggleKeycommand(item.id); }}
                title="Keycommand folder (1-9 triggers children)">⌨</button>
            )}
            {onEditVote && <button className={"sl-flag-btn" + (item.vote || (item.isFolder && item.keycommand) ? " active" : "")}
              onClick={e => { e.stopPropagation(); onEditVote(item); }} title="Audience vote">🗳</button>}
          </div>
        </div>
      ) : (
        <div className="sl-actions">
          {isCurrent && isPlaying
            ? <button className="sl-btn pause" onClick={onPause} title="Pause">⏸</button>
            : <button className="sl-btn play" onClick={() => onPlay(item, index)} title="Play">▶</button>}
        </div>
      )}
      {isCurrent && isPlaying && <div className="sl-playing-bar" />}
    </div>
  );
}

// ─────────────────────────────────────────────────────────────────────────────
// File Menu
// ─────────────────────────────────────────────────────────────────────────────
function FileMenu({ setlists, activeId, onNew, onDuplicate, onLoad, onRename, onDelete, onRelink, onClose }) {
  const [renaming, setRenaming] = useState(null);
  const [renameVal, setRenameVal] = useState("");
  const sorted = [...setlists].sort((a,b) => (b.lastUsed || b.createdAt||0) - (a.lastUsed || a.createdAt||0));

  function startRename(sl, e) { e.stopPropagation(); setRenaming(sl.id); setRenameVal(sl.name); }
  function commitRename(id) { if (renameVal.trim()) onRename(id, renameVal.trim()); setRenaming(null); }

  return (
    <div className="fm-overlay" onClick={onClose}>
      <div className="fm-drawer" onClick={e => e.stopPropagation()}>
        <div className="fm-header">
          <span>SETLISTS</span>
          <button className="fm-close" onClick={onClose}>✕</button>
        </div>
        <div className="fm-new-row">
          <button className="fm-new-btn" onClick={() => onNew()}>+ NEW SETLIST</button>
        </div>
        <div className="fm-list">
          {sorted.length === 0 && <div className="fm-empty">No setlists yet — create one!</div>}
          {sorted.map(sl => (
            <div key={sl.id} className={"fm-row" + (sl.id === activeId ? " active" : "")}>
              {renaming === sl.id ? (
                <input autoFocus className="fm-rename-input" value={renameVal}
                  maxLength={100}
                  onChange={e => setRenameVal(e.target.value)}
                  onBlur={() => commitRename(sl.id)}
                  onKeyDown={e => { if(e.key==="Enter") commitRename(sl.id); if(e.key==="Escape") setRenaming(null); }} />
              ) : (<>
                <div className="fm-row-info" onClick={() => { onLoad(sl.id); onClose(); }}>
                  <span className="fm-row-name">{sl.name}</span>
                  <span className="fm-row-meta">
                    {sl.items?.length || 0} items
                    {sl.rppPath ? " · " + sl.rppPath.split(/[\/]/).pop().replace(/\.rpp$/i,"") : ""}
                  </span>
                </div>
                <div className="fm-row-actions">
                  <button className="fm-btn" onClick={e => startRename(sl,e)} title="Rename">✎</button>
                  <button className="fm-btn" onClick={e => { e.stopPropagation(); onDuplicate(sl.id); }} title="Duplicate" aria-label={`Duplicate ${sl.name}`}>⧉</button>
                  <button className="fm-btn" onClick={e => { e.stopPropagation(); onRelink(sl); }} title="Change the linked REAPER project">🔗</button>
                  <button className="fm-btn danger" onClick={e => { e.stopPropagation(); onDelete(sl.id); }} title="Delete">✕</button>
                </div>
              </>)}
            </div>
          ))}
        </div>
      </div>
    </div>
  );
}

// ─────────────────────────────────────────────────────────────────────────────
// Project Drawer — link a .rpp file to the current setlist
// ─────────────────────────────────────────────────────────────────────────────
// ─────────────────────────────────────────────────────────────────────────────
// MidiDeviceBar — shows selected MIDI devices with connection indicator
// ─────────────────────────────────────────────────────────────────────────────
function MidiDeviceBar({ devices, availableDevices }) {
  const getStatus = (dev) => {
    const match = (availableDevices || []).find(d => d.name === dev.name && d.type === dev.type);
    if (!match) return "missing";       // not detected by Reaper at all
    if (match.enabled === false) return "disabled";  // detected but disabled in prefs
    return "connected";
  };

  const handleClick = (dev) => {
    if (dev.testCC != null && dev.testCC !== "" && dev.type === "output") {
      fetch(`${API}/midi/send-cc`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ device: dev.name, cc: parseInt(dev.testCC, 10), value: 127 }),
      }).catch(() => {});
    } else {
      fetch(`${API}/midi-reset`, { method: "POST" }).catch(() => {});
    }
  };

  if (!devices || devices.length === 0) return null;
  return (
    <div className="midi-device-bar">
      <span className="tabs-lbl">MIDI</span>
      {devices.map((dev, i) => {
        const status = getStatus(dev);
        const label = status === "connected" ? "Connected"
                    : status === "disabled"  ? "Disabled in Reaper prefs"
                    : "Not detected";
        const hasCC = dev.testCC != null && dev.testCC !== "" && dev.type === "output";
        const clickHint = hasCC ? `Click to send CC${dev.testCC}` : "Click to reset MIDI devices";
        return (
          <div key={i} className={`midi-chip midi-chip-${status}`}
            title={`${dev.type === "input" ? "IN" : "OUT"}: ${dev.name} — ${label}\n${clickHint}`}
            onClick={() => handleClick(dev)} style={{cursor:"pointer"}}>
            <span className={`midi-pip midi-pip-${status}`} />
            <span className="midi-chip-name">{dev.name}</span>
            <span className="midi-chip-dir">{dev.type === "input" ? "↓" : "↑"}</span>
          </div>
        );
      })}
    </div>
  );
}

// Pick a different REAPER project (.rpp) for a setlist: REAPER's recent projects, the one open now, or a typed path.
function RelinkModal({ setlist, onSave, onClose }) {
  const [path, setPath] = useState(setlist.rppPath || "");
  const [recent, setRecent] = useState(null);
  const [msg, setMsg] = useState("");
  useEffect(() => {
    fetch(`${API}/recent-projects`).then(r => r.json()).then(d => setRecent(d.projects || [])).catch(() => setRecent([]));
  }, []);
  async function useCurrent() {
    setMsg("");
    try {
      const r = await fetch(`${API}/link-current-project`, { method: "POST" });
      const d = await r.json();
      if (d.path) setPath(d.path); else setMsg(d.detail || "REAPER has no project open.");
    } catch (e) { setMsg("The companion did not answer."); }
  }
  const same = p => p.replace(/\\/g, "/").toLowerCase() === path.replace(/\\/g, "/").toLowerCase();
  return (
    <div className="overlay" onClick={onClose}>
      <div className="new-sl-modal" onClick={e => e.stopPropagation()}>
        <div className="modal-hdr"><span>CHANGE PROJECT — {setlist.name}</span><button className="fm-close" onClick={onClose}>✕</button></div>
        <div className="modal-body">
          <label className="modal-label">LINKED REAPER PROJECT (.rpp)</label>
          <input className="modal-input rpp" value={path} onChange={e => { setPath(e.target.value); setMsg(""); }}
            placeholder="C:\path\to\project.rpp" spellCheck={false} />
          <div className="modal-rpp-btns"><button className="modal-rpp-btn" onClick={useCurrent}>⟳ USE THE PROJECT OPEN IN REAPER</button></div>
          <label className="modal-label" style={{ marginTop: 14 }}>RECENT REAPER PROJECTS</label>
          <div className="relink-list">
            {recent === null && <div className="sd-hint">Loading…</div>}
            {recent && recent.length === 0 && <div className="sd-hint">No recent projects found — type the path above.</div>}
            {(recent || []).map(p => (
              <button key={p.path} className={"relink-item" + (same(p.path) ? " on" : "")} onClick={() => { setPath(p.path); setMsg(""); }} title={p.path}>
                <span className="relink-name">{p.name}</span><span className="relink-folder">{p.folder}</span>
              </button>
            ))}
          </div>
          {msg && <div className="modal-error">{msg}</div>}
        </div>
        <div className="modal-footer">
          <button className="modal-cancel" onClick={onClose}>CANCEL</button>
          <button className="modal-confirm" disabled={!path.trim()} onClick={() => onSave(setlist.id, path.trim())}>SAVE</button>
        </div>
      </div>
    </div>
  );
}

function ProjectDrawer({ setlist, onUpdateRpp, onClose, autoAdvance, onAutoAdvance, availableMidi, onUpdateMidiDevices }) {
  const [fetching,      setFetching]      = useState(false);
  const [flash,         setFlash]         = useState(false);

  async function useCurrent() {
    setFetching(true);
    try {
      const data = await fetch(`${API}/link-current-project`, { method: "POST" }).then(r => r.json());
      if (data.path) { onUpdateRpp(data.path); setFlash(true); setTimeout(() => setFlash(false), 1400); }
    } catch (e) { console.error(e); }
    finally { setFetching(false); }
  }

  return (
    <div className="overlay" onClick={onClose}>
      <div className="side-drawer" onClick={e => e.stopPropagation()}>
        <div className="drawer-hdr">
          <span>PROJECT SETTINGS{setlist ? ` — ${setlist.name}` : ""}</span>
          <button className="fm-close" onClick={onClose}>✕</button>
        </div>
        <div className="drawer-scroll">

          {/* ── LEFT COLUMN ── */}
          <div className="drawer-col">
            <label className="sd-label">REAPER PROJECT (.rpp)</label>
            <p className="sd-hint">When this setlist is loaded, Genius SetList will save the current project and open this one automatically.</p>

            <button className={`sd-use-current${flash ? " flash" : ""}`}
              onClick={useCurrent} disabled={fetching}>
              {fetching ? "FETCHING..." : flash ? "✓ PROJECT SET" : "⟳ USE CURRENT PROJECT"}
            </button>

            <div className="sd-row">
              <input className="sd-input" type="text"
                value={setlist?.rppPath || ""}
                onChange={e => onUpdateRpp(e.target.value)}
                placeholder="C:\path\to\project.rpp"
                spellCheck={false} />
            </div>
            {setlist?.rppPath && (
              <button className="sd-clear" onClick={() => onUpdateRpp("")}>✕ Clear project link</button>
            )}
          </div>

          {/* ── RIGHT COLUMN ── */}
          <div className="drawer-col">
            <label className="sd-label">PLAYBACK</label>
            <label className="sd-checkbox-row">
              <input type="checkbox" checked={autoAdvance} onChange={e => onAutoAdvance(e.target.checked)} />
              <span>Auto-advance to next song</span>
            </label>

            <label className="sd-label" style={{marginTop: 20}}>MIDI DEVICES</label>
            <p className="sd-hint">Select devices to monitor. For output devices, set a CC# to send a test message when you click the device indicator.</p>
            {(() => {
              const selectedDevs = setlist?.midiDevices || [];
              // Devices that are selected but not currently visible in Reaper
              const missingDevs = selectedDevs.filter(d =>
                !(availableMidi || []).some(a => a.name === d.name && a.type === d.type)
              );
              const updateCC = (dev, cc) => {
                const next = selectedDevs.map(d =>
                  d.name === dev.name && d.type === dev.type ? { ...d, testCC: cc } : d
                );
                onUpdateMidiDevices(next);
              };
              return (
                <div className="sd-midi-list">
                  {(!availableMidi || availableMidi.length === 0) && missingDevs.length === 0 && (
                    <p className="sd-hint" style={{color:"var(--text3)",fontStyle:"italic"}}>No MIDI devices detected — connect the Reaper bridge to see available devices.</p>
                  )}
                  {(availableMidi || []).map(dev => {
                    const sel = selectedDevs.find(d => d.name === dev.name && d.type === dev.type);
                    const selected = !!sel;
                    return (
                      <div key={`${dev.type}-${dev.index}`} className="sd-midi-row">
                        <label className="sd-checkbox-row" style={{flex:1,marginBottom:0}}>
                          <input type="checkbox" checked={selected}
                            onChange={e => {
                              const next = e.target.checked
                                ? [...selectedDevs, { index: dev.index, name: dev.name, type: dev.type }]
                                : selectedDevs.filter(d => !(d.name === dev.name && d.type === dev.type));
                              onUpdateMidiDevices(next);
                            }} />
                          <span className="midi-type-badge">{dev.type === "input" ? "↓ IN" : "↑ OUT"}</span>
                          <span>{dev.name}</span>
                        </label>
                        {selected && dev.type === "output" && (
                          <input type="number" min="0" max="127" placeholder="CC#"
                            className="sd-cc-input"
                            value={sel?.testCC ?? ""}
                            onChange={e => updateCC(dev, e.target.value)}
                            title="CC number to send on chip click (0–127)" />
                        )}
                      </div>
                    );
                  })}
                  {missingDevs.map(dev => {
                    return (
                      <div key={`missing-${dev.type}-${dev.name}`} className="sd-midi-row">
                        <label className="sd-checkbox-row sd-midi-missing" style={{flex:1,marginBottom:0}}
                          title="This device is no longer detected by Reaper">
                          <input type="checkbox" checked={true}
                            onChange={() => {
                              const next = selectedDevs.filter(d => !(d.name === dev.name && d.type === dev.type));
                              onUpdateMidiDevices(next);
                            }} />
                          <span className="midi-type-badge">{dev.type === "input" ? "↓ IN" : "↑ OUT"}</span>
                          <span>{dev.name}</span>
                          <span className="sd-midi-missing-badge">⚠ offline</span>
                        </label>
                        {dev.type === "output" && (
                          <input type="number" min="0" max="127" placeholder="CC#"
                            className="sd-cc-input"
                            value={dev.testCC ?? ""}
                            onChange={e => updateCC(dev, e.target.value)}
                            title="CC number to send on chip click (0–127)" />
                        )}
                      </div>
                    );
                  })}
                </div>
              );
            })()}
          </div>

        </div>
      </div>
    </div>
  );
}

// ─────────────────────────────────────────────────────────────────────────────
// Console Drawer — diagnostics and reapy setup
// ─────────────────────────────────────────────────────────────────────────────
// ─────────────────────────────────────────────────────────────────────────────
function ConsoleDrawer({ onClose, onHelp }) {
  const [diagData,    setDiagData]    = useState(null);
  const [diagLoading, setDiagLoading] = useState(false);
  const [configuring, setConfiguring] = useState(false);
  const [diagLog,     setDiagLog]     = useState([]);
  const [deviceName,  setDeviceName]  = useState(getDeviceLabel());
  const logRef = useRef(null);

  function saveDeviceName() {
    const name = deviceName.trim() || guessDeviceLabel();
    localStorage.setItem("deviceLabel", name);
    // The label only travels at WS-connect time, so reload to reconnect
    // with the new name — the tray's device list picks it up immediately.
    window.location.reload();
  }

  useEffect(() => {
    if (logRef.current) logRef.current.scrollTop = logRef.current.scrollHeight;
  }, [diagLog]);

  function addLog(type, text) {
    const ts = new Date().toLocaleTimeString("en-US", { hour12: false });
    setDiagLog(prev => [...prev, { type, text, ts }]);
  }

  async function runDiagnostics() {
    setDiagLoading(true);
    setDiagLog([]);
    addLog("info", "Running diagnostics...");
    try {
      const data = await fetch(`${API}/health`).then(r => r.json());
      setDiagData(data);
      addLog("ok",   `API responding on port ${data.api_port}`);
      addLog("info", `Python ${data.python_version} on ${data.platform}`);
      addLog("info", `Interface: ${data.interface}`);
      addLog("info", `State file: ${data.state_file}`);

      if (data.reaper_connected) {
        addLog("ok",  "Reaper bridge connected");
        if (data.current_project) addLog("ok",   `Project: ${data.current_project}`);
        addLog("info", `Regions: ${data.region_count}`);

        addLog("sep", "--- All systems go ----------------------------");
        addLog("ok",  "Genius SetList is fully connected to Reaper.");
      } else {
        addLog("err", "Bridge not connected");
        if (data.issues) data.issues.forEach(i => addLog("warn", i));
        addLog("sep", "--- Setup steps -------------------------------");
        addLog("fix", "1. Click INSTALL BRIDGE SCRIPT below");
        addLog("fix", "2. Open Reaper");
        addLog("fix", "3. Actions > Load ReaScript > genius_bridge.lua > Run");
        addLog("fix", "4. Optionally: Actions > Add to startup actions");
        addLog("fix", "5. Click Refresh — regions will appear automatically");
      }
      addLog("info", `WS: ws://${window.location.host}/ws`);
    } catch (e) {
      addLog("err", `Cannot reach API: ${e.message}`);
    } finally {
      setDiagLoading(false);
      addLog("info", "Done.");
    }
  }

  async function installBridge() {
    setDiagLoading(true);
    addLog("sep", "--- Installing bridge script -------------------");
    try {
      const data = await fetch(`${API}/install-bridge`, { method: "POST" }).then(r => r.json());
      data.log.forEach(line => {
        const type = line.startsWith("OK:") ? "ok" : line.startsWith("FAIL:") ? "err" : "fix";
        addLog(type, line);
      });
      if (data.script_path) addLog("ok", `Script ready at: ${data.script_path}`);
    } catch(e) {
      addLog("err", `Install failed: ${e.message}`);
    } finally {
      setDiagLoading(false);
    }
  }

  // Run on open
  useEffect(() => { runDiagnostics(); }, []);

  const LOG_ICONS = { ok: "✓", err: "✗", warn: "⚠", info: "·", fix: "→", sep: "" };
  const LOG_CLS   = { ok: "log-ok", err: "log-err", warn: "log-warn", info: "log-info", fix: "log-fix", sep: "log-sep" };
  const busy = diagLoading;

  return (
    <div className="overlay" onClick={onClose}>
      <div className="side-drawer console-drawer" onClick={e => e.stopPropagation()}>
        <div className="drawer-hdr">
          <span>CONSOLE</span>
          <div style={{display:"flex",gap:6}}>
            <button className="console-refresh" onClick={onHelp} title="View setup instructions">
              ? HELP
            </button>
            <button className="console-refresh" onClick={runDiagnostics} disabled={busy}>
              {diagLoading ? "RUNNING..." : "↺ REFRESH"}
            </button>
            <button className="fm-close" onClick={onClose}>✕</button>
          </div>
        </div>

        {/* Device name — shown in the tray app's device list so you can tell devices apart */}
        <div className="con-row" style={{padding:"0 16px"}}>
          <div className="con-lbl">THIS DEVICE'S NAME</div>
          <div style={{display:"flex",gap:6}}>
            <input className="sd-input" value={deviceName} spellCheck={false}
              onChange={e => setDeviceName(e.target.value)}
              onKeyDown={e => e.key === "Enter" && saveDeviceName()}
              style={{flex:1}} />
            <button className="console-refresh" onClick={saveDeviceName}>SAVE</button>
          </div>
        </div>

        {/* Status pills */}
        {diagData && (
          <div className="console-pills">
            <span className={`cpill ${diagData.reaper_connected ? "green" : "red"}`}>
              {diagData.reaper_connected ? "● REAPER" : "○ REAPER"}
            </span>
            <span className="cpill blue">● API :{diagData.api_port}</span>
            {diagData.reaper_version && (
              <span className="cpill grey">v{diagData.reaper_version}</span>
            )}
          </div>
        )}

        {/* Log */}
        <div className="console-log" ref={logRef}>
          {diagLog.map((line, i) => (
            <div key={i} className={`log-line ${LOG_CLS[line.type] || ""}`}>
              <span className="log-ts">{line.ts}</span>
              <span className="log-icon">{LOG_ICONS[line.type] || ""}</span>
              <span className="log-text">{line.text}</span>
            </div>
          ))}
          {busy && (
            <div className="log-line log-info">
              <span className="log-ts"></span>
              <span className="log-icon">·</span>
              <span className="log-blink">_</span>
            </div>
          )}
        </div>

        {diagData && !diagData.reaper_connected && !busy && (
          <div className="configure-cta">
            <div className="chelp-title">SETUP — ONE TIME ONLY</div>
            <div className="cta-steps">
              <div className="cta-step"><span className="cta-num">1</span><span>Click <strong>INSTALL BRIDGE</strong> below</span></div>
              <div className="cta-step"><span className="cta-num">2</span><span>Open <strong>Reaper</strong></span></div>
              <div className="cta-step"><span className="cta-num">3</span><span><strong>Actions &gt; Load ReaScript &gt; genius_bridge.lua &gt; Run</strong></span></div>
              <div className="cta-step"><span className="cta-num">4</span><span>Optional: <strong>Actions &gt; Add to startup actions</strong> so it auto-runs</span></div>
            </div>
            <button className="configure-reapy-btn" onClick={installBridge} disabled={busy}>
              ⬇ INSTALL BRIDGE SCRIPT
            </button>
          </div>
        )}

        {diagData?.reaper_connected && !busy && (
          <div className="console-all-good">
            <span className="cag-icon">✓</span>
            <span>Connected — everything is working</span>
          </div>
        )}
      </div>
    </div>
  );
}

// ─────────────────────────────────────────────────────────────────────────────
// Regions Drawer (mobile / narrow)
// ─────────────────────────────────────────────────────────────────────────────
function RegionsDrawer({ regions, loading, search, setSearch, highlightedIdx, setHighlightedIdx,
                          onAdd, onPlay, reaperConnected, onClose, listRef, onKeyDown, sayFor, onMenu }) {
  const filtered = regions.filter(r => r.name.toLowerCase().includes(search.toLowerCase()));
  // Tapping a row adds it and the drawer stays open (so several can be added in a
  // row); the row flashes a ✓ and the header counts what's been added this visit.
  const [flashId, setFlashId] = useState(null);
  const [addedCount, setAddedCount] = useState(0);
  const flashTimer = useRef(null);
  useEffect(() => () => clearTimeout(flashTimer.current), []);
  function add(region) {
    onAdd(region);
    setAddedCount(n => n + 1);
    setFlashId(region.id);
    clearTimeout(flashTimer.current);
    flashTimer.current = setTimeout(() => setFlashId(null), 700);
  }
  return (
    <div className="overlay" onClick={onClose}>
      <div className="regions-drawer" onClick={e => e.stopPropagation()}>
        <div className="rd-header">
          <span>REGIONS{addedCount > 0 && <span className="rd-added"> · {addedCount} ADDED</span>}</span>
          <button className="fm-close" onClick={onClose}>{addedCount > 0 ? "DONE" : "✕"}</button>
        </div>
        <div className="rd-search">
          <span className="search-icon">⌕</span>
          <input className="search-input" autoFocus value={search}
            onChange={e => setSearch(e.target.value)} onKeyDown={onKeyDown}
            placeholder="Search regions…" spellCheck={false} />
          {search && <button className="search-clear" onClick={() => setSearch("")}>✕</button>}
        </div>
        <div className="rd-list" ref={listRef}>
          {loading ? <div className="loading"><div className="spinner"/><span>Loading…</span></div>
          : filtered.length === 0 ? <div className="empty-state"><span>No regions found</span></div>
          : filtered.map((r, i) => (
            <RegionRow key={r.id} region={r} highlighted={i === highlightedIdx} added={r.id === flashId}
              onClick={() => { setHighlightedIdx(i); add(r); }} onAdd={add} onPlay={onPlay}
              say={sayFor?.(r.name)} onMenu={onMenu} />
          ))}
        </div>
        <div className="search-hint">Tap a region to add it · ▶ to play it</div>
      </div>
    </div>
  );
}

// ─────────────────────────────────────────────────────────────────────────────
// Song search (transport bar ⌕): pick any region of the project; it's inserted after
// the selected song and played. Full screen; with nothing typed it lists the songs
// this device picked most recently.
// ─────────────────────────────────────────────────────────────────────────────
const RECENT_SONGS_KEY = "stageRecentSongs";
const RECENT_SONGS_MAX = 20;
function loadRecentSongs() {
  try {
    const a = JSON.parse(localStorage.getItem(RECENT_SONGS_KEY) || "[]");
    return Array.isArray(a) ? a.filter(x => typeof x === "string") : [];
  } catch { return []; }
}

// `newItem` goes right after the item with id `targetId` — at the top level or inside
// the section that holds it — or at the very end when there's no such item.
function insertAfterItem(items, targetId, newItem) {
  const top = items.findIndex(i => i.id === targetId);
  if (top >= 0) return [...items.slice(0, top + 1), newItem, ...items.slice(top + 1)];
  let found = false;
  const next = items.map(it => {
    if (!it.isContainer) return it;
    const ci = (it.children || []).findIndex(c => c.id === targetId);
    if (ci < 0) return it;
    found = true;
    return { ...it, children: [...it.children.slice(0, ci + 1), newItem, ...it.children.slice(ci + 1)] };
  });
  return found ? next : [...items, newItem];
}

// Where a folder's choice (or a song inside a choice that is a section) sits: its folder, the choice, the choice's
// number and the song's number within it. `whole` = the id is the choice itself.
function locateChoice(items, id) {
  const found = id ? findNode(items, id) : null;
  if (!found) return null;
  const chain = [...found.ancestors, found.node];
  for (let k = chain.length - 2; k >= 0; k--) {
    if (!chain[k].isFolder) continue;
    const folder = chain[k], choice = chain[k + 1];
    // a folder that sits inside another folder's choice: its choices are SUB-choices of that outer folder
    if (chain.slice(0, k).some(a => a.isFolder)) {
      const up = locateChoice(items, folder.id);
      if (up) return { ...up, subChild: Math.max(0, (folder.children || []).findIndex(c => c.id === choice.id)), whole: false };
    }
    const choiceIdx = (folder.children || []).findIndex(c => c.id === choice.id);
    const sub = choice.isContainer && id !== choice.id ? Math.max(0, sequence(choice).findIndex(sg => sg.id === id)) : 0;
    return { folder, choice, choiceIdx, sub, whole: choice.id === id, subChild: -1 };
  }
  return null;
}

// The folder the playing choice is on right now (a folder inside a choice that is a section), else null.
function nestedFolderOf(item, childIdx, subIdx) {
  if (!item || !item.isFolder || childIdx < 0) return null;
  const choice = (item.children || [])[childIdx];
  if (!choice || !choice.isContainer) return null;
  const seq = sequence(choice);
  const at = seq[Math.min(Math.max(0, subIdx || 0), seq.length - 1)];
  return at && at.isFolder ? at : null;
}

// The nearest ancestor that scrolls.
function scrollParent(el) {
  for (let p = el.parentElement; p; p = p.parentElement) {
    const oy = getComputedStyle(p).overflowY;
    if ((oy === "auto" || oy === "scroll") && p.scrollHeight > p.clientHeight) return p;
  }
  return null;
}
// Brings `el` into view the way the song list wants it: left alone when it's already visible; otherwise scrolled so it
// sits a QUARTER of the way down (not jammed against the top or bottom edge).
function revealInQuarter(el) {
  const box = scrollParent(el);
  if (!box) return;
  const b = box.getBoundingClientRect(), r = el.getBoundingClientRect();
  if (r.top >= b.top && r.bottom <= b.bottom) return;
  box.scrollTo({ top: Math.max(0, box.scrollTop + r.top - b.top - box.clientHeight * 0.25), behavior: "smooth" });
}

function SongSearch({ regions, recentNames, onChoose, onClose, title = "FIND A SONG", hint = "Pick a song to add it after the selected song and play it.", all = false }) {
  const [query, setQuery] = useState("");
  const words = query.toLowerCase().split(/\s+/).filter(Boolean);
  const byName = new Map(regions.map(r => [r.name, r]));
  // `all`: with nothing typed, every region is listed (picking a replacement) instead of the recent songs
  const list = words.length
    ? regions.filter(r => words.every(w => r.name.toLowerCase().includes(w))).slice(0, 100)
    : all ? regions.slice(0, 100)
    : recentNames.map(n => byName.get(n)).filter(Boolean);
  return (
    <div className="overlay settings-overlay song-search">
      <div className="new-sl-modal settings-screen">
        <div className="modal-hdr">
          <span>{title}</span>
          <button className="fm-close" onClick={onClose} aria-label="Close">✕</button>
        </div>
        <div className="song-search-box">
          <span className="search-icon">⌕</span>
          <input className="search-input" autoFocus value={query} spellCheck={false}
            onChange={e => setQuery(e.target.value)}
            onKeyDown={e => { if (e.key === "Enter" && list[0]) onChoose(list[0]); }}
            placeholder="Search songs…" />
          {query && <button className="search-clear" onClick={() => setQuery("")}>✕</button>}
        </div>
        <div className="modal-body song-search-list">
          <div className="settings-section-title">{words.length ? `${list.length} MATCH${list.length === 1 ? "" : "ES"}` : all ? "ALL REGIONS" : "RECENT"}</div>
          <p className="sd-hint">{hint}</p>
          {list.length === 0 ? (
            <div className="mstage-empty">
              {words.length ? "No songs match" : regions.length ? "No recent songs yet — type to search" : "No songs — REAPER has no regions to pick from"}
            </div>
          ) : list.map(r => (
            <button key={r.id} className="song-search-row" onClick={() => onChoose(r)}>
              <span className="mstage-dot" style={{ background: r.color }} />
              <span className="song-search-name">{r.name}</span>
              <span className="mstage-dur">{fmt(r.end - r.start)}</span>
            </button>
          ))}
        </div>
      </div>
    </div>
  );
}


// ─────────────────────────────────────────────────────────────────────────────
// VU Meter — vertical audio level meter with track selector
// Uses Web Audio API to capture system audio (requires browser support)
// ─────────────────────────────────────────────────────────────────────────────
// dB scale: -50 dBFS (floor) to +12 dBFS (ceiling)
const STAGE_COLLAPSE_KEY = "stageCollapseAll";

// The green light: it glows and fades slowly while anything is playing (it isn't tied to the tempo or a click). Tapping
// it goes back to what is playing.
function PlayingDot({ playing, onClick }) {
  return (
    <button type="button" className="mstage-live-btn" onClick={onClick} disabled={!playing}
      title={playing ? "Go to the song that is playing" : "Not playing"} aria-label={playing ? "Go to the song that is playing" : "Not playing"}>
      <span className={`mstage-live-dot${playing ? " on" : ""}`} />
    </button>
  );
}

// ─────────────────────────────────────────────────────────────────────────────
// MobileStageView — phone-shaped performance screen, modeled directly on the
// old desktop app's standalone mobile.html (numbered rows, PAC slide-up
// panel, big "selected song" bar) rather than the desktop 3-column Stage
// view, which assumes a wide monitor. All the underlying state (playback
// items, focus tracking, PAC/soundcheck containers) is identical to the
// desktop view — this only changes what gets rendered and how it's tapped.
// ─────────────────────────────────────────────────────────────────────────────
// ─────────────────────────────────────────────────────────────────────────────
// Sheet music — PDF charts named "{region} - {type}.pdf" (see companion/sheets.py).
// The companion renders each page to a PNG (Android's WebView has no PDF
// viewer), so the viewer is just images; the +/- buttons widen them past the
// screen and the body scrolls sideways, which works the same on any device
// (pinch-zoom isn't dependable inside a WebView).
// ─────────────────────────────────────────────────────────────────────────────
// Back gesture / back button. Anything that opens over the page (a drawer, the
// chart viewer, Settings, a confirm dialog) registers how to close itself here, and
// the Android app calls window.__geniusBack() on a back press (see MainActivity):
// it closes the topmost one and answers true, or answers false when nothing is open
// so the app can do its own back (leave the app).
const backStack = [];
window.__geniusBack = () => {
  const top = backStack[backStack.length - 1];
  if (!top) return false;
  top.close();
  return true;
};
function useBackClose(open, close) {
  const closeRef = useRef(close);
  closeRef.current = close;
  useEffect(() => {
    if (!open) return undefined;
    const entry = { close: () => closeRef.current() };
    backStack.push(entry);
    return () => { const i = backStack.indexOf(entry); if (i >= 0) backStack.splice(i, 1); };
  }, [open]);
}

const SHEET_ZOOMS = [1, 1.5, 2, 3];

// Transport icons — drawn, not text glyphs (whose baselines and sizes differ), so they all sit on
// the same vertical center. Each shape is optically centered in its 24x24 box.
const TIcon = ({ children }) => <svg className="t-ico" viewBox="0 0 24 24" aria-hidden="true">{children}</svg>;
const IconPlay   = () => <TIcon><path d="M8.5 5v14l11-7z" fill="currentColor" /></TIcon>;
const IconPause  = () => <TIcon><path d="M6.5 5h4v14h-4zM13.5 5h4v14h-4z" fill="currentColor" /></TIcon>;
const IconPrev   = () => <TIcon><path d="M5 5h2v14H5zM19 5v14L8 12z" fill="currentColor" /></TIcon>;
const IconNext   = () => <TIcon><path d="M17 5h2v14h-2zM5 5v14l11-7z" fill="currentColor" /></TIcon>;
const IconSearch = () => <TIcon><circle cx="10.5" cy="10.5" r="5.8" fill="none" stroke="currentColor" strokeWidth="2.2" /><path d="M15 15l5 5" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round" /></TIcon>;

// Every chart page, fetched ahead of time and kept in memory as a blob, so a chart
// opens instantly instead of waiting for the companion to render it. (The Android
// app runs its WebView with the HTTP cache off, so a plain <img> prefetch wouldn't
// stick; a blob URL does.) Keyed by file + modified-time + page, so an edited PDF
// is fetched again.
const sheetPageCache = new Map();   // "file|v|n" -> { url: blob URL, img: decoded <img> }
const sheetPageKey = (file, v, n) => `${file}|${v || 0}|${n}`;
const sheetPageInflight = new Map();   // key -> promise of a fetch already under way
function loadSheetPage(sh, n) {
  const key = sheetPageKey(sh.file, sh.v, n);
  let p = sheetPageInflight.get(key);
  if (!p) {
    p = (async () => {
      const resp = await fetch(sheetPageUrl(sh.file, sh.v, n));
      if (!resp.ok) throw new Error(String(resp.status));
      const url = URL.createObjectURL(await resp.blob());
      if (sheetPageCache.has(key)) { URL.revokeObjectURL(url); return; }
      const img = new Image();
      img.src = url;
      await img.decode().catch(() => {});          // decoded now, not when it's first shown
      sheetPageCache.set(key, { url, img });
    })().finally(() => sheetPageInflight.delete(key));
    sheetPageInflight.set(key, p);
  }
  return p;
}
function sheetPageUrl(file, v, n) {
  // An <img>/fetch of this can't use the Authorization header the rest of the app
  // does, so the token rides in the query string (the companion accepts either).
  return `${API}/sheet-music/page?file=${encodeURIComponent(file)}&n=${n}&v=${v || 0}`
    + (PAIR_TOKEN ? `&token=${encodeURIComponent(PAIR_TOKEN)}` : "");
}
const SHEET_PREFS_KEY = "stageSheetPrefs";
// "Setlist text size": scales the song names in the Stage list and the Now Playing area (percent).
const LIST_ZOOM_KEY = "stageListZoom";
const LIST_ZOOM_MIN = 100, LIST_ZOOM_MAX = 250;
function loadListZoom() {
  try {
    const n = Math.round(Number(localStorage.getItem(LIST_ZOOM_KEY)));
    return Number.isFinite(n) && n >= LIST_ZOOM_MIN && n <= LIST_ZOOM_MAX ? n : 100;
  } catch { return 100; }
}
// ── Pads: the Pick A Cover "SELECT SONG" keys can be laid out like whatever sample pad you play (3x3, 4x4 ...) ──
// The layout in use and the layouts you saved live on this device (a tablet and a phone can differ).
const PAD_LAYOUT_KEY = "padLayout", PAD_SAVED_KEY = "padLayouts";
const PAD_DEFAULT = { cols: 1, rows: 0, size: 68, square: false, gap: 8, order: "top" };   // rows 0 = as many as needed
const PAD_PRESETS = [
  { name: "List",            cols: 1, rows: 0, size: 68,  square: false, gap: 8,  order: "top" },
  { name: "2×2",             cols: 2, rows: 2, size: 120, square: true,  gap: 10, order: "top" },
  { name: "3×3 (SPD-SX)",    cols: 3, rows: 3, size: 100, square: true,  gap: 10, order: "top" },
  { name: "4×4 (MPC / MPD)", cols: 4, rows: 4, size: 78,  square: true,  gap: 8,  order: "bottom" },
  { name: "4×2",             cols: 4, rows: 2, size: 78,  square: true,  gap: 8,  order: "top" },
];
const clampN = (v, lo, hi, d) => { const n = Math.round(Number(v)); return Number.isFinite(n) ? Math.min(hi, Math.max(lo, n)) : d; };
function cleanPad(l) {
  const o = l || {};
  return { cols: clampN(o.cols, 1, 8, 1), rows: clampN(o.rows, 0, 8, 0), size: clampN(o.size, 40, 240, 68),
           square: !!o.square, gap: clampN(o.gap, 0, 28, 8), order: o.order === "bottom" ? "bottom" : "top" };
}
function loadPadLayout() {
  try { return cleanPad(JSON.parse(localStorage.getItem(PAD_LAYOUT_KEY) || "null") || PAD_DEFAULT); } catch { return { ...PAD_DEFAULT }; }
}
function loadSavedPads() {
  try {
    const a = JSON.parse(localStorage.getItem(PAD_SAVED_KEY) || "[]");
    return Array.isArray(a) ? a.filter(x => x && x.name).map(x => ({ id: x.id || x.name, name: String(x.name), ...cleanPad(x) })) : [];
  } catch { return []; }
}
// Which song sits in which slot of the pad grid (null = an empty pad). Pads number from the top-left, or from the
// bottom-left the way most sample pads do (pad 1 is the bottom-left one).
function padSlots(count, l) {
  const cols = Math.max(1, l.cols);
  const rows = Math.max(l.rows > 0 ? l.rows : 1, Math.ceil(count / cols) || 1);
  const slots = [];
  for (let r = 0; r < rows; r++) {
    const rr = l.order === "bottom" ? rows - 1 - r : r;
    for (let c = 0; c < cols; c++) { const i = rr * cols + c; slots.push(i < count ? i : null); }
  }
  return { cols, rows, slots };
}
const padStyle = l => ({ "--pad-cols": Math.max(1, l.cols), "--pad-size": `${l.size}px`, "--pad-gap": `${l.gap}px` });

const SHEET_PREFS_EVENT = "sheetprefs-changed";   // tells the App when the master switch moves
const NO_SHEETS = [];
// Types the Settings checkboxes always offer; any other type found in the
// project's PDFs (say "piano") is offered too.
const SHEET_TYPE_DEFAULTS = ["drums", "guitar", "lyrics", "bass"];

// Per-device, like the hotkeys: { auto: show a song's chart when it starts
// playing, types: the sheet types this device prefers, scroll: auto-scroll the
// chart while the song plays, scrollWait: seconds into the song before it starts }.
const SCROLL_WAIT_DEFAULT = 10;
const SCROLL_WAIT_MAX = 600;
function clampScrollWait(v) {
  const n = Math.round(Number(v));
  return Number.isFinite(n) ? Math.max(0, Math.min(SCROLL_WAIT_MAX, n)) : SCROLL_WAIT_DEFAULT;
}
function loadSheetPrefs() {
  try {
    const p = JSON.parse(localStorage.getItem(SHEET_PREFS_KEY) || "{}");
    return {
      auto: !!p.auto,
      types: Array.isArray(p.types) ? p.types.map(t => String(t).toLowerCase()) : [],
      scroll: !!p.scroll,
      scrollWait: p.scrollWait == null ? SCROLL_WAIT_DEFAULT : clampScrollWait(p.scrollWait),
      invert: !!p.invert,   // dark mode: light-on-dark charts
      enabled: p.enabled !== false,   // the master switch: off hides all sheet music (on by default)
    };
  } catch { return { auto: false, types: [], scroll: false, scrollWait: SCROLL_WAIT_DEFAULT, invert: false, enabled: true }; }
}

// After the user scrolls the chart by hand, auto-scroll leaves it alone this long
// (ms) before following the song again.
const SCROLL_HANDS_OFF_MS = 6000;

// The scroll should be finished this long (seconds) before the song's region ends,
// so the whole chart has been on screen for the last stretch of the song.
const SCROLL_FINISH_LEAD = 30;
// ...but never squeeze a short song's scroll into less than this (seconds).
const SCROLL_MIN_SPAN = 10;

// How far down the chart should be (0..1) `elapsed` seconds into a song `duration`
// long, with auto-scroll waiting `wait` seconds before it starts: still until
// `wait`, then a steady scroll that reaches the bottom SCROLL_FINISH_LEAD seconds
// before the song ends. A song too short for that still gets a scroll of at least
// SCROLL_MIN_SPAN (or, if it's shorter than the wait plus that, until its end).
function sheetScrollProgress(elapsed, duration, wait) {
  const finishAt = Math.max(duration - SCROLL_FINISH_LEAD, Math.min(duration, wait + SCROLL_MIN_SPAN));
  const span = finishAt - wait;
  if (span <= 0) return 0;
  return Math.max(0, Math.min(1, (elapsed - wait) / span));
}

// A song's charts with the preferred types first, in the order Settings lists
// them; everything else after, in the order the companion sent it.
function prioritizeSheets(list, typeOptions, preferred) {
  const order = typeOptions.filter(t => preferred.includes(t));
  const rank = s => { const i = order.indexOf((s.type || "").toLowerCase()); return i < 0 ? order.length : i; };
  return [...list].sort((a, b) => rank(a) - rank(b));   // stable: ties keep the companion's order
}

// Region names are "Title - Artist": split at the LAST separator (a hyphen inside the title stays in it).
function splitSongName(name) {
  const m = /^(.*\S)\s+[-–—]\s+(\S.*)$/.exec(name || "");
  return m ? [m[1], m[2]] : [name || "", ""];
}

// Fills the stage area (not the whole screen) so the transport bar underneath
// stays on screen and usable while a chart is up.
function SheetViewer({ song, sheets, activeFile, onClose, autoScroll, invert, onToggleInvert }) {
  const [zoomIdx, setZoomIdx] = useState(0);
  const bodyRef = useRef(null);
  const handsOffUntil = useRef(0);
  // autoScroll = { elapsed, duration, wait } while this song is playing with
  // auto-scroll on. The chart's scroll position is a pure function of the song's
  // position — nothing for the wait to "run" separately — so seeking, pausing and
  // resuming all just work: nothing moves for `wait` seconds, then the chart
  // travels top-to-bottom, arriving at the bottom SCROLL_FINISH_LEAD seconds before the song ends.
  useEffect(() => {
    const el = bodyRef.current;
    if (!autoScroll || !el || Date.now() < handsOffUntil.current) return;
    const { elapsed, duration, wait } = autoScroll;
    const p = sheetScrollProgress(elapsed, duration, wait);
    const max = el.scrollHeight - el.clientHeight;
    if (max > 0) el.scrollTop = p * max;
  }, [autoScroll]);
  const touchedByHand = () => { handsOffUntil.current = Date.now() + SCROLL_HANDS_OFF_MS; };
  const waitLeft = autoScroll && autoScroll.elapsed < autoScroll.wait
    ? Math.ceil(autoScroll.wait - autoScroll.elapsed) : 0;
  const sheet = sheets.find(s => s.file === activeFile) || sheets[0];
  const [songTitle, songArtist] = splitSongName(song);
  // A different song (or sheet) always opens at the top, at the left edge, with auto-scroll's
  // hands-off timer cleared — whatever the previous chart was scrolled to.
  const openedRef = useRef(false);
  React.useLayoutEffect(() => {      // before the screen is painted: the new song is never seen at the old song's scroll position
    if (!openedRef.current) { openedRef.current = true; return; }   // a freshly opened chart is already at the top (or placed by auto-scroll)
    handsOffUntil.current = 0;
    const el = bodyRef.current;
    if (el) { el.scrollTop = 0; el.scrollLeft = 0; }
  }, [song, sheet?.file]);
  useEffect(() => {
    const onKey = e => { if (e.key === "Escape") onClose(); };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);
  const pageSrc = n => sheetPageCache.get(sheetPageKey(sheet.file, sheet.v, n))?.url || sheetPageUrl(sheet.file, sheet.v, n);
  return (
    <div className={`sheet-viewer${invert ? " inverted" : ""}`}>
      <div className="sheet-viewer-hdr">
        {/* Left: the auto-scroll chip (when it's running). The song is named in the Now Playing box below,
            whose sheet-type chips also switch between this song's charts. */}
        {autoScroll && sheet && (
          <span className="sheet-viewer-scrollnote">{waitLeft > 0 ? `SCROLL IN ${waitLeft}s` : "AUTO-SCROLL"}</span>
        )}
        <span className="sheet-viewer-spacer" />
        <button className="sheet-viewer-btn" disabled={zoomIdx === 0}
          onClick={() => setZoomIdx(i => i - 1)} aria-label="Zoom out">−</button>
        <button className="sheet-viewer-btn" disabled={zoomIdx === SHEET_ZOOMS.length - 1}
          onClick={() => setZoomIdx(i => i + 1)} aria-label="Zoom in">+</button>
        <button className="sheet-viewer-btn" onClick={onClose} aria-label="Close">✕</button>
      </div>
      {sheet ? (
        <div className="sheet-viewer-body" key={sheet.file} ref={bodyRef}
          onTouchStart={touchedByHand} onWheel={touchedByHand} onMouseDown={touchedByHand}>
          {Array.from({ length: sheet.pages }, (_, n) => (
            <img key={n} className="sheet-viewer-page" src={pageSrc(n)} alt={`${song}, ${sheet.type || "sheet"}, page ${n + 1}`}
              style={{ width: `${SHEET_ZOOMS[zoomIdx] * 100}%` }} />
          ))}
        </div>
      ) : (
        // Sheet music mode stays on for a song with no chart: a blank page that says so, so the
        // screen doesn't jump back to the song list and forth again on the next song.
        <div className="sheet-viewer-body" key="none">
          <div className="sheet-viewer-blank" role="img" aria-label={`${song}: no sheet music available`}>
            <div className="sheet-viewer-blank-title">{songTitle}</div>
            {songArtist && <div className="sheet-viewer-blank-artist">{songArtist}</div>}
            <div className="sheet-viewer-blank-msg">No Sheet Music Available</div>
          </div>
        </div>
      )}
    </div>
  );
}

// Hotkeys are per-device (stored in this browser's localStorage, so each
// phone/laptop keeps its own bindings) and only meaningful on a device that
// actually has a keyboard attached — a Bluetooth remote/pedal sends the same
// keydown events a real keyboard would.
const HOTKEY_STORAGE_KEY = "stageHotkeys";
const HOTKEY_ACTIONS = [
  { id: "playPause", label: "Play / Pause" },
  { id: "stop", label: "Stop" },
  { id: "next", label: "Next Song" },
  { id: "prev", label: "Previous Song" },
  { id: "pac1", label: "Pick A Cover — Option 1" },
  { id: "pac2", label: "Pick A Cover — Option 2" },
  { id: "pac3", label: "Pick A Cover — Option 3" },
];

function loadHotkeys() {
  try { return JSON.parse(localStorage.getItem(HOTKEY_STORAGE_KEY) || "{}"); }
  catch { return {}; }
}

function normalizeKey(e) {
  if (e.key === " ") return "Space";
  return e.key.length === 1 ? e.key.toLowerCase() : e.key;
}

function formatKeyLabel(k) {
  return k ? k : "Not set";
}

// The per-device settings (sheet music, text size, full screen, hotkeys) and the Settings screen's open/closed state.
// Owned by the App so the Settings screen and the status area at the bottom are the same in Stage and Edit mode.
function useDeviceSettings(sheets) {
  const [sheetPrefs, setSheetPrefs] = useState(loadSheetPrefs);
  const [listZoom, setListZoomState] = useState(loadListZoom);
  const [showSettings, setShowSettings] = useState(false);
  const [hotkeys, setHotkeys] = useState(loadHotkeys);
  const [listeningFor, setListeningFor] = useState(null);
  const [fullscreen, setFullscreenOn] = useState(false);
  const [padLayout, setPadLayoutState] = useState(loadPadLayout);
  const [savedPads, setSavedPads] = useState(loadSavedPads);

  function setPadLayout(patch) {
    const next = cleanPad({ ...padLayout, ...patch });
    setPadLayoutState(next);
    try { localStorage.setItem(PAD_LAYOUT_KEY, JSON.stringify(next)); } catch (e) { /* storage blocked — still works this session */ }
  }
  function savePad(name) {
    const nm = (name || "").trim();
    if (!nm) return;
    const entry = { id: nm.toLowerCase(), name: nm, ...padLayout };
    const next = [...savedPads.filter(p => p.id !== entry.id), entry];
    setSavedPads(next);
    try { localStorage.setItem(PAD_SAVED_KEY, JSON.stringify(next)); } catch (e) { /* storage blocked */ }
  }
  function deletePad(id) {
    const next = savedPads.filter(p => p.id !== id);
    setSavedPads(next);
    try { localStorage.setItem(PAD_SAVED_KEY, JSON.stringify(next)); } catch (e) { /* storage blocked */ }
  }

  function setListZoom(n) {
    setListZoomState(n);
    try { localStorage.setItem(LIST_ZOOM_KEY, String(n)); } catch (e) { /* storage blocked — still works this session */ }
  }
  function updateSheetPrefs(patch) {
    const next = { ...sheetPrefs, ...patch };
    setSheetPrefs(next);
    try { localStorage.setItem(SHEET_PREFS_KEY, JSON.stringify(next)); } catch (e) { /* storage blocked — still works this session */ }
  }
  // The Settings checkboxes: the usual types plus any other type that's actually there.
  const typeOptions = React.useMemo(() => {
    const extra = [];
    for (const sh of sheets) {
      const t = (sh.type || "").toLowerCase();
      if (t && !SHEET_TYPE_DEFAULTS.includes(t) && !extra.includes(t)) extra.push(t);
    }
    return [...SHEET_TYPE_DEFAULTS, ...extra];
  }, [sheets]);

  // "Full screen" in Settings: the Android app hides its status/navigation bars (a swipe from the
  // edge brings them back briefly); in a plain browser it's the Fullscreen API where there is one.
  const hasNativeFullscreen = typeof window.GeniusAndroid?.setFullscreen === "function";
  const canFullscreen = hasNativeFullscreen || !!document.fullscreenEnabled;
  useEffect(() => {
    if (!showSettings) return undefined;
    const read = () => setFullscreenOn(hasNativeFullscreen ? !!window.GeniusAndroid.getFullscreen() : !!document.fullscreenElement);
    read();
    document.addEventListener("fullscreenchange", read);
    return () => document.removeEventListener("fullscreenchange", read);
  }, [showSettings]);
  function toggleFullscreen(on) {
    if (hasNativeFullscreen) { window.GeniusAndroid.setFullscreen(on); setFullscreenOn(on); }
    else if (on) document.documentElement.requestFullscreen?.().catch(() => {});
    else document.exitFullscreen?.().catch(() => {});
  }

  // Captures the next keypress to bind it to whichever action's "Set" button
  // was clicked. Rebinding a key that's already used elsewhere removes the
  // old binding so two actions can never fire off the same key.
  useEffect(() => {
    if (!listeningFor) return;
    function onKeyDown(e) {
      e.preventDefault();
      if (e.key === "Escape") { setListeningFor(null); return; }
      const k = normalizeKey(e);
      setHotkeys(prev => {
        const next = {};
        for (const [action, boundKey] of Object.entries(prev)) {
          if (boundKey !== k) next[action] = boundKey;
        }
        next[listeningFor] = k;
        localStorage.setItem(HOTKEY_STORAGE_KEY, JSON.stringify(next));
        return next;
      });
      setListeningFor(null);
    }
    window.addEventListener("keydown", onKeyDown, true);
    return () => window.removeEventListener("keydown", onKeyDown, true);
  }, [listeningFor]);
  function clearHotkey(action) {
    setHotkeys(prev => {
      const next = { ...prev };
      delete next[action];
      localStorage.setItem(HOTKEY_STORAGE_KEY, JSON.stringify(next));
      return next;
    });
  }

  const closeSettings = () => { setShowSettings(false); setListeningFor(null); };
  useBackClose(showSettings, closeSettings);

  return { sheetPrefs, updateSheetPrefs, listZoom, setListZoom, hotkeys, listeningFor, setListeningFor, showSettings, setShowSettings,
           closeSettings, typeOptions, canFullscreen, fullscreen, toggleFullscreen, clearHotkey,
           padLayout, setPadLayout, savedPads, savePad, deletePad };
}

// ─────────────────────────────────────────────────────────────────────────────
// Announcer — says each song's name as it starts, in a Windows voice (Microsoft Mark), out of the output you choose
// (companion/announcer.py). The words for a song are filed under its REGION NAME, so they are the same in every setlist.
// ─────────────────────────────────────────────────────────────────────────────
const jsonHeaders = { "Content-Type": "application/json" };
const annKey = name => (name || "").split(/\s+/).filter(Boolean).join(" ").toLowerCase();   // same as announcer.key() in the companion

// What will be said for a region (the same rule as what_to_say() in the companion).
function announcement(name, texts, prefix) {
  const entry = texts[annKey(name)];
  if (entry?.silent) return { silent: true, custom: true, text: "" };
  const words = (entry?.text || "").trim() || (name || "").trim();
  return { silent: false, custom: !!entry?.text, text: [(prefix || "").trim(), words].filter(Boolean).join(" ") };
}

// A voice file: type the text, pick the voice, and it is spoken into a .wav that REPLACES a file REAPER uses
// (the venue's name, say). The file keeps its sample rate and channels; the first time, the original is kept aside.
function VoiceFileSettings() {
  const [f, setF] = useState(null);
  const [msg, setMsg] = useState({ text: "", bad: false });
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    fetch(`${API}/tts/file`).then(r => (r.ok ? r.json() : Promise.reject())).then(setF)
      .catch(() => setMsg({ text: "The companion did not answer.", bad: true }));
  }, []);
  if (!f) return <p className="sd-hint">{msg.text || "Loading…"}</p>;
  const voices = f.voices?.length ? f.voices : [f.voice];
  const setSlot = (slot, patch) => setF(cur => ({ ...cur, [slot]: { ...cur[slot], ...patch } }));
  const call = (what, slot) => fetch(`${API}/tts/${what}`, { method: what === "file" ? "PUT" : "POST", headers: jsonHeaders,
    body: JSON.stringify({ slot, text: f[slot].text, voice: f.voice, path: f[slot].path }) })
    .then(r => (r.ok ? r.json() : r.json().then(d => Promise.reject(d.detail || r.status))));
  const fail = e => setMsg({ text: e === 403 || e === 401 ? "Only the admin device can do that." : String(e), bad: true });
  function preview(slot) {
    setBusy(true); setMsg({ text: "", bad: false });
    call("preview", slot).then(d => setMsg({ text: d.ok === false ? `Could not play it: ${d.msg}` : "Playing…", bad: d.ok === false })).catch(fail).finally(() => setBusy(false));
  }
  async function make(slots) {
    setBusy(true); setMsg({ text: "", bad: false });
    const lines = []; let bad = false;
    for (const slot of slots) {
      try { const d = await call("make", slot); lines.push(`${slot === "city" ? "City" : "Venue"}: ${d.msg}`); bad = bad || d.ok === false; }
      catch (e) { fail(e); setBusy(false); return; }
    }
    setMsg({ text: lines.join("  ·  "), bad }); setBusy(false);
  }
  const ready = slot => f[slot].text.trim() && f[slot].path.trim();
  const block = (slot, title, example) => (<div className="ann-block" key={slot}>
    <div className="ann-row"><b>{title}</b></div>
    <div className="ann-row"><span>Text</span>
      <input type="text" className="ann-input" value={f[slot].text} maxLength={500} placeholder={example}
        aria-label={`${title} text to speak`} onChange={e => setSlot(slot, { text: e.target.value })} /></div>
    <div className="ann-row"><span>File to replace</span>
      <input type="text" className="ann-input" value={f[slot].path} spellCheck={false} placeholder={f[slot].suggest || `C:\\path\\to\\bt_jones_${slot}.wav`}
        aria-label={`${title} file to replace`} onChange={e => setSlot(slot, { path: e.target.value })} />
      {!f[slot].path && f[slot].suggest && <button className="aud-open-btn" onClick={() => setSlot(slot, { path: f[slot].suggest })}>Use the project's</button>}</div>
    <div className="ann-actions">
      <button className="aud-open-btn" disabled={busy || !f[slot].text.trim()} onClick={() => preview(slot)}>Listen first</button>
      <button className="aud-open-btn" disabled={busy || !ready(slot)} onClick={() => make([slot])}>Create {slot} file</button>
    </div>
  </div>);
  return (<>
    <p className="sd-hint">
      Do these two first at every show. Each turns its text into a spoken .wav and writes it over a file in REAPER (the city's
      name, the venue's name). The file keeps its format, so REAPER just plays the new words.
    </p>
    <div className="ann-row"><span>Voice</span>
      <select value={f.voice} onChange={e => setF({ ...f, voice: e.target.value })} aria-label="Voice file voice">
        {voices.map(v => <option key={v} value={v}>{v}</option>)}
      </select></div>
    {block("city", "CITY", "e.g. Providence")}
    {block("venue", "VENUE", "e.g. The Rusty Anchor Tavern")}
    <div className="ann-actions">
      <button className="aud-open-btn" disabled={busy || !(ready("city") || ready("venue"))}
        onClick={() => make(["city", "venue"].filter(ready))}>Create both files</button>
      {msg.text && <span className={"sd-hint" + (msg.bad ? " ann-bad" : "")}>{msg.text}</span>}
    </div>
    <p className="sd-hint">“Listen first” plays through the announcer's output above. The original file is copied to the app's backup folder the first time it is replaced. Must be a .wav; the path is on the PC running the companion. Your text and paths are remembered for next time.</p>
  </>);
}

function AnnouncerSettings() {
  const [cfg, setCfg] = useState(null);
  const [msg, setMsg] = useState("");
  const timer = useRef(null);
  useEffect(() => {
    fetch(`${API}/announce/config`).then(r => (r.ok ? r.json() : Promise.reject())).then(setCfg).catch(() => setMsg("The companion did not answer."));
    return () => clearTimeout(timer.current);
  }, []);
  function put(patch, later) {
    setCfg(c => ({ ...c, ...patch }));
    clearTimeout(timer.current);
    const send = () => fetch(`${API}/announce/config`, { method: "PUT", headers: jsonHeaders, body: JSON.stringify(patch) }).catch(() => setMsg("Could not save."));
    if (later) timer.current = setTimeout(send, 350); else send();
  }
  function test() {
    setMsg("");
    fetch(`${API}/announce/test`, { method: "POST", headers: jsonHeaders,
      body: JSON.stringify({ text: `${cfg.prefix ? cfg.prefix + " " : ""}Testing. This is ${(cfg.voice || "the voice").replace(/^Microsoft /, "")}.` }) })
      .then(r => (r.ok ? r.json() : Promise.reject(r.status)))
      .then(d => setMsg(d.ok === false ? `Could not play it: ${d.msg}` : (d.msg && d.msg !== "speaking" ? `Played: ${d.msg}` : "")))
      .catch(s => setMsg(s === 403 || s === 401 ? "Only the admin device can do that." : "The companion did not answer."));
  }
  if (!cfg) return <p className="sd-hint">{msg || "Loading…"}</p>;
  const devices = cfg.devices || [];
  const voices = cfg.voices?.length ? cfg.voices : [cfg.voice];
  // Through REAPER: every output of the audio device REAPER has open (an interface's channels beyond what Windows
  // lists, one channel on its own, ASIO), or a track named "Announcer".
  const outs = cfg.reaper_outputs || [];
  const reaperChoices = [
    ...(cfg.has_sws ? [{ v: "reaper:track", label: `The REAPER track named “${cfg.track_name || "Announcer"}”` }] : []),
    ...outs.flatMap((name, i) => [{ v: `reaper:out:${i}:mono`, label: `Output ${i + 1}${name ? ` — ${name}` : ""} (mono)` }]),
    ...outs.flatMap((name, i) => (i % 2 === 0 && i + 1 < outs.length ? [{ v: `reaper:out:${i}:stereo`, label: `Outputs ${i + 1}+${i + 2} (stereo)` }] : [])),
  ];
  const knownDevice = !cfg.device || devices.includes(cfg.device) || reaperChoices.some(c => c.v === cfg.device);
  return (<>
    <label className="settings-check">
      <input type="checkbox" checked={cfg.enabled} onChange={e => put({ enabled: e.target.checked })} />
      <span>Say each song as it starts</span>
    </label>
    <p className="sd-hint">
      Spoken by the PC running the companion. To change what is said for a song, right-click it in Edit view and choose
      “Announcer text…”.
    </p>
    <div className="ann-row"><span>Voice</span>
      <select value={cfg.voice} onChange={e => put({ voice: e.target.value })} aria-label="Announcer voice">
        {voices.map(v => <option key={v} value={v}>{v}</option>)}
      </select></div>
    <div className="ann-row"><span>Output</span>
      <select value={cfg.device || ""} onChange={e => put({ device: e.target.value })} aria-label="Announcer output">
        <option value="">Windows default output</option>
        {!knownDevice && <option value={cfg.device}>{cfg.device.startsWith("reaper:") ? "A REAPER output (REAPER is not connected)" : `${cfg.device} (not found)`}</option>}
        <optgroup label="Windows outputs">
          {devices.map(d => <option key={d} value={d}>{d}</option>)}
        </optgroup>
        {reaperChoices.length > 0 && <optgroup label="Through REAPER — all outputs of its audio device">
          {reaperChoices.map(c => <option key={c.v} value={c.v}>{c.label}</option>)}
        </optgroup>}
      </select></div>
    {reaperChoices.length === 0 && (
      <p className="sd-hint">
        Windows lists only some interfaces' outputs (the X Air: stereo pairs up to channel 8 of 18). To use every output,
        open REAPER with the bridge running: its outputs then appear here under “Through REAPER”.
      </p>
    )}
    <div className="settings-zoom">
      <span>Speed</span>
      <input type="range" min="0.6" max="1.6" step="0.05" value={cfg.rate} aria-label="Announcer speed"
        onChange={e => put({ rate: Number(e.target.value) }, true)} />
      <span className="settings-zoom-val">{Number(cfg.rate).toFixed(2)}×</span>
    </div>
    <div className="settings-zoom">
      <span>Volume</span>
      <input type="range" min="0" max="1" step="0.05" value={cfg.volume} aria-label="Announcer volume"
        onChange={e => put({ volume: Number(e.target.value) }, true)} />
      <span className="settings-zoom-val">{Math.round(cfg.volume * 100)}%</span>
    </div>
    <div className="ann-row"><span>Before the name</span>
      <input type="text" className="ann-input" value={cfg.prefix || ""} maxLength={80} placeholder="e.g. Up next:" aria-label="Words said before each song"
        onChange={e => put({ prefix: e.target.value }, true)} /></div>
    <div className="ann-actions">
      <button className="aud-open-btn" onClick={test}>Test the voice and output</button>
      {msg && <span className="sd-hint">{msg}</span>}
    </div>
    <p className="sd-hint">
      “Windows outputs” are what Windows shows for your interface. “Through REAPER” plays it on REAPER's own audio device, so
      any channel works (also while REAPER holds an ASIO driver); the “{cfg.track_name || "Announcer"}” track choice puts it
      through that track's fader, FX and routing.
    </p>
  </>);
}

function AnnounceEditor({ name, entry, prefix, onSaved, onClose }) {
  const [text, setText] = useState(entry?.text || "");
  const [silent, setSilent] = useState(!!entry?.silent);
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState("");
  const send = body => fetch(`${API}/announce/text`, { method: "PUT", headers: jsonHeaders, body: JSON.stringify({ name, ...body }) })
    .then(r => (r.ok ? r.json() : Promise.reject()));
  function save(body) {
    setBusy(true);
    send(body).then(t => { onSaved(t); onClose(); }).catch(() => { setBusy(false); setMsg("Could not save (only the admin device can)."); });
  }
  function test() {
    setMsg("");
    fetch(`${API}/announce/test`, { method: "POST", headers: jsonHeaders, body: JSON.stringify({ text: [(prefix || "").trim(), text.trim() || name].filter(Boolean).join(" ") }) })
      .catch(() => setMsg("The companion did not answer."));
  }
  return (
    <div className="overlay" onClick={onClose}>
      <div className="new-sl-modal ann-modal" onClick={e => e.stopPropagation()}>
        <div className="modal-hdr"><span>ANNOUNCER TEXT</span><button className="fm-close" onClick={onClose}>✕</button></div>
        <div className="modal-body">
          <div className="ann-region">{name}</div>
          <p className="sd-hint">What is said when this region plays. It stays with the region, so it is the same in every setlist you use it in.</p>
          <input className="ann-input wide" autoFocus value={text} disabled={silent} placeholder={`Says: ${[(prefix || "").trim(), name].filter(Boolean).join(" ")}`} maxLength={300}
            onChange={e => setText(e.target.value)}
            onKeyDown={e => { if (e.key === "Enter") save({ text, silent }); }} aria-label="Announcer text" />
          <p className="sd-hint">Tip: spell a name how it sounds (for example “Dee Oh Tee Ell”) if the voice gets it wrong.</p>
          <label className="settings-check">
            <input type="checkbox" checked={silent} onChange={e => setSilent(e.target.checked)} />
            <span>Don’t announce this region</span>
          </label>
          <div className="ann-actions">
            <button className="aud-open-btn" onClick={test} disabled={silent}>▶ Test</button>
            <button className="aud-open-btn" onClick={() => save({ text, silent })} disabled={busy}>Save</button>
            {(entry?.text || entry?.silent) && <button className="aud-open-btn" onClick={() => save({ text: "", silent: false })} disabled={busy}>Back to the name</button>}
          </div>
          {msg && <p className="sd-hint">{msg}</p>}
        </div>
      </div>
    </div>
  );
}

// Settings → Send setlist. The PC sends it (setlist_mail.py); the account it sends from is set up here once.
function SetlistMailSettings({ name, build }) {
  const [cfg, setCfg] = useState(null);
  const [to, setTo] = useState("");
  const [account, setAccount] = useState(null);          // the sign-in form, while it is open
  const [msg, setMsg] = useState({ text: "", bad: false });
  const [busy, setBusy] = useState(false);
  const show = c => { setCfg(c); setTo(c.to); setAccount(c.ready ? null : { sender: c.sender || c.to, password: "" }); };
  const call = (path, method, body) => fetch(`${API}/setlist-mail${path}`, { method, headers: jsonHeaders, body: body && JSON.stringify(body) })
    .then(r => r.json().catch(() => ({})).then(d => (r.ok ? d
      : Promise.reject(r.status === 401 || r.status === 403 ? "Only the admin device can do that." : d.detail || "The PC app did not answer."))));
  const run = (what, done) => {
    setBusy(true); setMsg({ text: "", bad: false });
    what().then(done).catch(e => setMsg({ text: typeof e === "string" ? e : "The PC app did not answer.", bad: true })).finally(() => setBusy(false));
  };
  useEffect(() => { run(() => call("", "GET"), show); }, []);
  const note = msg.text && <p className="sd-hint" role="status" style={msg.bad ? { color: "#ff6b6b" } : { color: "var(--green)" }}>{msg.text}</p>;
  if (!cfg) return note || <p className="sd-hint">Loading…</p>;
  const send = () => run(() => call("/send", "POST", { to, ...build() }), d => setMsg({ text: `Sent to ${d.sent.join(", ")}`, bad: false }));
  return (<div className="ann-block">
    <div className="ann-row"><span>Send to</span>
      <input type="email" multiple className="ann-input" value={to} spellCheck={false} autoCapitalize="none"
        aria-label="Email the setlist to" onChange={e => setTo(e.target.value)} /></div>
    <div className="ann-actions">
      <button className="aud-open-btn" disabled={busy || !cfg.ready || !name || !to.trim()} onClick={send}>
        {busy ? "Working…" : name ? `Email “${name}”` : "No setlist open"}</button>
    </div>
    {note}
    {account ? (<>
      <p className="sd-hint">To send, this PC signs in to a Gmail account with an app password: in that Google account,
        open Security, then 2-Step Verification, then App passwords. The password is kept on this PC only.</p>
      <div className="ann-row"><span>Send from</span>
        <input type="email" className="ann-input" value={account.sender} spellCheck={false} autoCapitalize="none"
          aria-label="Gmail address to send from" onChange={e => setAccount({ ...account, sender: e.target.value })} /></div>
      <div className="ann-row"><span>App password</span>
        <input type="password" className="ann-input" value={account.password} autoComplete="new-password"
          aria-label="Gmail app password" onChange={e => setAccount({ ...account, password: e.target.value })} /></div>
      <div className="ann-actions">
        <button className="aud-open-btn" disabled={busy || !account.sender.trim() || !account.password.trim()}
          onClick={() => run(() => call("/account", "PUT", account), c => { setCfg(c); setAccount(null); setMsg({ text: "Signed in. Ready to send.", bad: false }); })}>
          Sign in and save</button>
        {cfg.ready && <button className="aud-open-btn" onClick={() => setAccount(null)}>Cancel</button>}
      </div>
    </>) : (
      <><p className="sd-hint">Sends from {cfg.sender}.</p>
      <div className="ann-actions">
        <button className="aud-open-btn" onClick={() => setAccount({ sender: cfg.sender, password: "" })}>Change account</button>
      </div></>
    )}
  </div>);
}

function DeviceSettings({ ds, canControl, onAudience, isAdmin, setlistName, buildEmail }) {
  const { showSettings, closeSettings, sheetPrefs, updateSheetPrefs, listZoom, setListZoom, hotkeys, listeningFor, setListeningFor,
          typeOptions: sheetTypeOptions, canFullscreen, fullscreen, toggleFullscreen, clearHotkey,
          padLayout, setPadLayout, savedPads, savePad, deletePad } = ds;
  const [padName, setPadName] = useState("");
  if (!showSettings) return null;
  const sameLayout = p => ["cols", "rows", "size", "square", "gap", "order"].every(k => p[k] === padLayout[k]);
  const preview = padSlots(Math.max(padLayout.cols * Math.max(padLayout.rows, 1), 1), padLayout);
  return (
        <div className="overlay settings-overlay">
          <div className="new-sl-modal settings-screen">
            <div className="modal-hdr">
              <span>SETTINGS — THIS DEVICE</span>
              <button className="fm-close" onClick={closeSettings}>✕</button>
            </div>
            <div className="modal-body">
              {onAudience && (<>
              <div className="settings-section-title">AUDIENCE</div>
              <button className="aud-open-btn" onClick={() => { closeSettings(); onAudience(); }}>Audience screen controls</button>
              <p className="sd-hint">Chat, emojis and photos from your Discord channel, shown over your video in OBS.</p>
              </>)}
              {isAdmin && (<>
              <div className="settings-section-title">SEND SETLIST</div>
              <SetlistMailSettings name={setlistName} build={buildEmail} />
              <div className="settings-section-title">ANNOUNCER</div>
              <AnnouncerSettings />
              <div className="settings-section-title">VOICE FILE</div>
              <VoiceFileSettings />
              </>)}
              <div className="settings-section-title">DISPLAY</div>
              <div className="settings-zoom">
                <span>Setlist text size</span>
                <input type="range" min={LIST_ZOOM_MIN} max={LIST_ZOOM_MAX} step="10" value={listZoom}
                  onChange={e => setListZoom(Number(e.target.value))} aria-label="Setlist text size" />
                <span className="settings-zoom-val">{listZoom}%</span>
              </div>
              <p className="sd-hint">
                Makes the song names in the list and in the Now Playing area bigger. A name too long for
                the screen stays on one line and is cut off.
              </p>
              {canFullscreen && (<>
              <label className="settings-check">
                <input type="checkbox" checked={fullscreen} onChange={e => toggleFullscreen(e.target.checked)} />
                <span>Full screen</span>
              </label>
              <p className="sd-hint">Hides the status bar and the navigation / task bar. Swipe in from the screen edge to bring them back for a moment — the Back gesture (from the left or right edge) works straight away.</p>
              </>)}
              <div className="settings-section-title">PADS</div>
              <p className="sd-hint">
                Shapes the Pick A Cover song keys like the sample pad you play, so the keys on screen sit where the pads under your
                hands do. Saved on this device.
              </p>
              <div className="pad-chips">
                {PAD_PRESETS.map(p => (
                  <button key={p.name} className={`pad-chip${sameLayout(p) ? " on" : ""}`} onClick={() => setPadLayout(p)}>{p.name}</button>
                ))}
              </div>
              {savedPads.length > 0 && (<>
                <div className="settings-subtitle">Your saved layouts</div>
                <div className="pad-chips">
                  {savedPads.map(p => (
                    <span key={p.id} className={`pad-chip saved${sameLayout(p) ? " on" : ""}`}>
                      <button onClick={() => setPadLayout(p)}>{p.name}</button>
                      <button className="pad-chip-x" onClick={() => deletePad(p.id)} aria-label={`Delete ${p.name}`}>✕</button>
                    </span>
                  ))}
                </div>
              </>)}
              <div className="pad-preview-wrap">
                <div className={`mstage-pac-keys pad-preview${padLayout.square ? " sq" : ""}`} style={padStyle(padLayout)}>
                  {preview.slots.map((li, k) => (
                    <div key={k} className="mstage-pac-key"><span className="mstage-pac-num">{li == null ? "" : li + 1}</span></div>
                  ))}
                </div>
              </div>
              <div className="settings-zoom">
                <span>Columns</span>
                <input type="range" min="1" max="8" step="1" value={padLayout.cols}
                  onChange={e => setPadLayout({ cols: Number(e.target.value) })} aria-label="Pad columns" />
                <span className="settings-zoom-val">{padLayout.cols}</span>
              </div>
              <div className="settings-zoom">
                <span>Rows</span>
                <input type="range" min="0" max="8" step="1" value={padLayout.rows}
                  onChange={e => setPadLayout({ rows: Number(e.target.value) })} aria-label="Pad rows" />
                <span className="settings-zoom-val">{padLayout.rows === 0 ? "Auto" : padLayout.rows}</span>
              </div>
              <div className="settings-zoom">
                <span>Pad size</span>
                <input type="range" min="40" max="240" step="2" value={padLayout.size}
                  onChange={e => setPadLayout({ size: Number(e.target.value) })} aria-label="Pad size" />
                <span className="settings-zoom-val">{padLayout.size}</span>
              </div>
              <div className="settings-zoom">
                <span>Gap</span>
                <input type="range" min="0" max="28" step="1" value={padLayout.gap}
                  onChange={e => setPadLayout({ gap: Number(e.target.value) })} aria-label="Pad gap" />
                <span className="settings-zoom-val">{padLayout.gap}</span>
              </div>
              <label className="settings-check">
                <input type="checkbox" checked={padLayout.square} onChange={e => setPadLayout({ square: e.target.checked })} />
                <span>Square pads</span>
              </label>
              <label className="settings-check">
                <input type="checkbox" checked={padLayout.order === "bottom"}
                  onChange={e => setPadLayout({ order: e.target.checked ? "bottom" : "top" })} />
                <span>Number from the bottom-left</span>
              </label>
              <p className="sd-hint">
                Most sample pads number pad 1 at the bottom-left. Rows set to Auto grows as the folder needs; set a row count to show
                empty pads where the song list runs out, so the grid matches the hardware.
              </p>
              <div className="pad-save">
                <input type="text" value={padName} maxLength={30} placeholder="Name this layout (e.g. SPD-SX)"
                  onChange={e => setPadName(e.target.value)} />
                <button className="modal-confirm" disabled={!padName.trim()}
                  onClick={() => { savePad(padName); setPadName(""); }}>SAVE LAYOUT</button>
              </div>
              <div className="settings-section-title">SHEET MUSIC</div>
              <label className="settings-check">
                <input type="checkbox" checked={sheetPrefs.enabled} onChange={e => updateSheetPrefs({ enabled: e.target.checked })} />
                <span>Enable sheet music</span>
              </label>
              <p className="sd-hint">
                Off hides all sheet music — the chips, the chart viewer and the options below —
                and stops loading charts in the background.
              </p>
              {sheetPrefs.enabled && (<>
              <label className="settings-check">
                <input type="checkbox" checked={sheetPrefs.invert} onChange={e => updateSheetPrefs({ invert: e.target.checked })} />
                <span>Invert sheet music colors (dark mode)</span>
              </label>
              <p className="sd-hint">White-on-black charts, easier on the eyes on a dark stage.</p>
              <label className="settings-check">
                <input type="checkbox" checked={sheetPrefs.auto} onChange={e => updateSheetPrefs({ auto: e.target.checked })} />
                <span>Automatically show sheet music</span>
              </label>
              <p className="sd-hint">
                When a song with sheet music starts playing, its chart opens by itself — on the
                first preferred type below that the song has.
              </p>
              <div className="settings-subtitle">Preferred types</div>
              <div className="settings-checks">
                {sheetTypeOptions.map(t => (
                  <label key={t} className="settings-check">
                    <input type="checkbox" checked={sheetPrefs.types.includes(t)}
                      onChange={e => updateSheetPrefs({ types: e.target.checked
                        ? [...sheetPrefs.types, t] : sheetPrefs.types.filter(x => x !== t) })} />
                    <span>{t}</span>
                  </label>
                ))}
              </div>
              <p className="sd-hint">
                Checked types are listed first on every song, in the order shown here. With none
                checked, a song's first chart is the one shown automatically.
              </p>
              <label className="settings-check">
                <input type="checkbox" checked={sheetPrefs.scroll} onChange={e => updateSheetPrefs({ scroll: e.target.checked })} />
                <span>Auto-scroll sheet music</span>
              </label>
              <label className="settings-wait">
                <span>Wait before scrolling</span>
                <input type="number" className="modal-input" inputMode="numeric" min="0" max={SCROLL_WAIT_MAX}
                  disabled={!sheetPrefs.scroll} value={sheetPrefs.scrollWait}
                  onChange={e => updateSheetPrefs({ scrollWait: e.target.value === "" ? 0 : clampScrollWait(e.target.value) })} />
                <span>seconds</span>
              </label>
              <p className="sd-hint">
                While a song plays, its chart holds still for this long, then scrolls on its own and
                reaches the bottom about 30 seconds before the song ends, so all of it is on screen
                for the last stretch. Touching the chart pauses the scrolling for a few seconds.
              </p>
              </>)}
              {canControl && (<>
              <div className="settings-section-title">HOTKEYS</div>
              <p className="sd-hint">
                Bindings are saved on this device only. Pick A Cover keys only fire while a
                Pick A Cover folder is playing and waiting for a choice.
              </p>
              <div className="hotkey-list">
                {HOTKEY_ACTIONS.map(({ id, label }) => (
                  <div className="hotkey-row" key={id}>
                    <span className="hotkey-label">{label}</span>
                    <div className="hotkey-controls">
                      <button
                        className={`hotkey-keybtn${listeningFor === id ? " listening" : ""}`}
                        onClick={() => setListeningFor(id)}>
                        {listeningFor === id ? "Press a key…" : formatKeyLabel(hotkeys[id])}
                      </button>
                      {hotkeys[id] && (
                        <button className="hotkey-clear" onClick={() => clearHotkey(id)} title="Clear">✕</button>
                      )}
                    </div>
                  </div>
                ))}
              </div>
              </>)}
            </div>
            <div className="modal-footer">
              <button className="modal-confirm" onClick={closeSettings}>DONE</button>
            </div>
          </div>
        </div>
  );
}

function MobileStageView({
  activeSetlist, setlistItems, playbackItems,
  currentIndex, currentChildIndex, currentSubIndex, currentSubChild, focusedIndex, focusedSCItemId, focusedNestedItemId,
  isPlaying, position, stageElapsed, stageTotalTime,
  stageCollapsed, toggleStageCollapsed, getLiveItem, onCollapseAll, onExpandAll,
  setFocusedIndex, setFocusedSCItemId, setFocusedNestedItemId,
  playItem, directId, canControl, sectionTime,
  tieNames, tieLoops, currentTie, onTieBreak,
  onPlayPause, onStop, onNext, onPrev, reaperConnected, wsConnected, sheets: allSheets, sheetPreload, bridgeOutdated, companionVersion, onSheetViewerChange, settings, vote,
}) {
  const [viewing, setViewing] = useState(null);   // { song, file } while the chart viewer is open
  // Device settings (sheet music, text size, hotkeys) live in the App: the Settings screen and the bottom
  // status area are shared with Edit mode.
  const { sheetPrefs, updateSheetPrefs, listZoom, hotkeys, listeningFor, padLayout } = settings;
  // "Enable sheet music" off: no sheets exist as far as everything below is concerned.
  const sheets = sheetPrefs.enabled ? allSheets : NO_SHEETS;
  // Every chart of a song: the PDFs named "{region} - {type}.pdf" for its region
  // (the companion has already ordered them by type).
  const sheetsFor = name => (name ? sheets.filter(s => s.region_names.includes(name)) : []);
  // The Settings checkboxes: the usual types plus any other type that's actually there.
  const sheetTypeOptions = React.useMemo(() => {
    const extra = [];
    for (const sh of sheets) {
      const t = (sh.type || "").toLowerCase();
      if (t && !SHEET_TYPE_DEFAULTS.includes(t) && !extra.includes(t)) extra.push(t);
    }
    return [...SHEET_TYPE_DEFAULTS, ...extra];
  }, [sheets]);
  const prioritizedSheetsFor = name => prioritizeSheets(sheetsFor(name), sheetTypeOptions, sheetPrefs.types);
  const currentPlayingItemId = currentIndex >= 0 ? playbackItems[currentIndex]?.id : null;
  const currentPlayingParent = currentIndex >= 0 ? playbackItems[currentIndex] : null;

  // PAC panel only appears while its folder is the item actually PLAYING and
  // no child has been picked yet — matches mobile.html's renderPACPanel().
  const showPacPanel = !!(currentPlayingParent?.isFolder && currentPlayingParent?.keycommand
    && isPlaying && currentChildIndex === -1 && !currentTie);
  // ...or a key command folder INSIDE the playing choice has been reached and waits for its own pick (sub-choices)
  const nestedWait = (() => {
    if (!isPlaying || currentChildIndex < 0 || currentSubChild !== -1 || currentTie) return null;
    const f = nestedFolderOf(currentPlayingParent, currentChildIndex, currentSubIndex);
    return f && f.keycommand && (f.children || []).length > 0 ? f : null;
  })();
  const padFolder = showPacPanel ? currentPlayingParent : nestedWait;
  // The choice opens as a big popup. "Hide" puts it away (to reach the controls underneath) until the next choice.
  const [padHidden, setPadHidden] = useState(null);
  const padFolderId = padFolder?.id;
  useEffect(() => { if (!padFolderId) setPadHidden(null); }, [padFolderId]);
  const padPopup = !!padFolder && canControl && padHidden !== padFolderId;
  // the last choice of every song choice is the tie breaker, when this project has one
  const tieAt = tieNames.length && padFolder ? (padFolder.children || []).length : -1;
  const padPick = li => {
    if (li === tieAt) return onTieBreak(currentPlayingParent, currentIndex,
      showPacPanel ? -1 : currentChildIndex, showPacPanel ? 0 : currentSubIndex);
    return showPacPanel ? playItem(currentPlayingParent, currentIndex, li)
      : playItem(currentPlayingParent, currentIndex, currentChildIndex, true, true, currentSubIndex, li);
  };

  // The song playing right now: the Pick A Cover choice if one was made, else the item itself.
  const playingLeaf = currentPlayingParent
    ? (currentChildIndex >= 0 ? targetOf(currentPlayingParent, currentChildIndex, currentSubIndex, currentSubChild) : currentPlayingParent)
    : null;
  const playingName = currentTie ? currentTie.name : playingLeaf ? (getLiveItem(playingLeaf).name || playingLeaf.name || "") : "";

  // "Automatically show sheet music": when a song starts playing — play pressed,
  // next/prev, or the setlist moving on by itself — open its chart on the
  // preferred type. With preferences set, only a preferred type is shown (a
  // drummer asked for drums, not whatever the song happens to have); with none
  // set, the first chart. A song with nothing suitable shows the blank "No Sheet Music
  // Available" page if the viewer is open (it never sits on the previous song's chart, and
  // never drops back to the list). Once per song start (the ref), so closing the chart
  // mid-song isn't undone by the next refresh.
  const autoShownRef = useRef(null);
  useEffect(() => {
    if (!isPlaying) { autoShownRef.current = null; return; }
    if (!sheetPrefs.auto || !playingName || sheets.length === 0) return;
    const key = `${currentIndex}:${currentChildIndex}:${playingName}`;
    if (autoShownRef.current === key) return;
    autoShownRef.current = key;
    const available = prioritizeSheets(sheets.filter(sh => sh.region_names.includes(playingName)), sheetTypeOptions, sheetPrefs.types);
    const wanted = sheetPrefs.types.length
      ? available.filter(sh => sheetPrefs.types.includes((sh.type || "").toLowerCase()))
      : available;
    setViewing(prev => wanted.length ? { song: playingName, file: wanted[0].file }
      : prev ? { song: playingName, file: null, type: (sheets.find(sh => sh.file === prev.file)?.type || prev.type || "").toLowerCase() }
      : null);
  }, [isPlaying, playingName, currentIndex, currentChildIndex, sheetPrefs, sheets, sheetTypeOptions]);

  const viewerSheets = viewing ? prioritizedSheetsFor(viewing.song) : [];
  const showViewer = !!viewing && sheetPrefs.enabled;
  // Sheet music switched off while a chart was open: close it. (A chart that merely has no
  // pages for this song shows the blank page instead.)
  useEffect(() => { if (viewing && !sheetPrefs.enabled) setViewing(null); });

  // While a chart is open the App hides everything but the transport bar (see .sheet-full).
  useEffect(() => {
    onSheetViewerChange?.(showViewer);
    return () => onSheetViewerChange?.(false);
  }, [showViewer]);
  useBackClose(showViewer, () => closeViewer());

  // Keep the song you're on at the top of the list as the arrows (or auto-advance, or a tap) move
  // through it. A section that was collapsed over it is opened first.
  const stageListRef = useRef(null);
  function revealRow(id) {
    if (!id) return undefined;
    // sections it sits in (at any depth) that were collapsed are opened first
    const shut = (findNode(setlistItems, id)?.ancestors || []).filter(a => a.isContainer && stageCollapsed.has(a.id));
    shut.forEach(a => toggleStageCollapsed(a.id));
    // after the render that opens them
    const t = setTimeout(() => {
      // The song you're on goes a QUARTER of the way down the list (so it reads: what just played, this one, then what's next).
      const list = stageListRef.current;
      const row = list?.querySelector(`[data-row-id="${id}"]`);
      // glide there rather than jump (the very first reveal, when the page opens, jumps)
      if (list && row) {
        const top = Math.max(0, list.scrollTop + row.getBoundingClientRect().top - list.getBoundingClientRect().top - list.clientHeight * 0.25);
        if (list.scrollTo && list.dataset.revealed) list.scrollTo({ top, behavior: "smooth" });
        else list.scrollTop = top;
        list.dataset.revealed = "1";
      }
    }, 60);
    return () => clearTimeout(t);
  }
  // While something plays, the PLAYING song is the one held at the top — selecting another song
  // (to look at its sheet music, say) doesn't move the list. Stopped, it's the selected song.
  useEffect(() => {
    if (isPlaying) return undefined;
    const id = focusedIndex >= 0 ? playbackItems[focusedIndex]?.id : (focusedNestedItemId || focusedSCItemId);
    return revealRow(id);
  }, [focusedIndex, focusedNestedItemId, focusedSCItemId, isPlaying]);
  useEffect(() => (isPlaying ? revealRow(playingLeaf?.id) : undefined), [currentIndex, currentChildIndex, currentSubIndex, isPlaying]);

  // Auto-scroll only follows the song that's actually playing (viewing another
  // song's chart while one plays leaves it alone).
  const liveSong = playingLeaf ? getLiveItem(playingLeaf) : null;
  // How far into the song REAPER really is. Right after a song change the position still belongs to the
  // PREVIOUS song for a moment (the jump waits for the beat, and the page hears about it a little later) — that
  // must not scroll the new chart: it would flash partway down (or to the bottom) and then snap back to the top.
  // Until REAPER is inside this song, the chart sits at the top.
  const songPosition = liveSong && position >= liveSong.start - 0.05 && position <= liveSong.end + 2
    ? position - liveSong.start : 0;
  const autoScroll = (showViewer && sheetPrefs.scroll && isPlaying && liveSong && viewing.song === playingName
    && (liveSong.end - liveSong.start) > 0)
    ? { elapsed: songPosition, duration: liveSong.end - liveSong.start, wait: sheetPrefs.scrollWait }
    : null;

  // Fires bound actions on keydown. Disabled while capturing a new binding
  // (the effect below owns the keyboard then) and for view-only devices —
  // same gate the transport buttons already respect.
  useEffect(() => {
    if (listeningFor || !canControl) return;
    function onKeyDown(e) {
      // Don't fire while typing — but a checkbox / slider / button that happens to have focus isn't typing.
      const ae = document.activeElement;
      const typing = ae?.tagName === "TEXTAREA"
        || (ae?.tagName === "INPUT" && !["checkbox", "radio", "range", "button", "submit"].includes(ae.type));
      if (typing) return;
      const k = normalizeKey(e);
      const action = Object.keys(hotkeys).find(a => hotkeys[a] === k);
      if (!action) return;
      e.preventDefault();
      if (action === "playPause") onPlayPause();
      else if (action === "stop") onStop();
      else if (action === "next") onNext();
      else if (action === "prev") onPrev();
      else if (action.startsWith("pac")) {
        const idx = parseInt(action.slice(3), 10) - 1;
        if (padFolder?.children?.[idx] || (idx >= 0 && idx === tieAt)) padPick(idx);
      }
    }
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [hotkeys, listeningFor, canControl, padFolder, currentSubChild, currentSubIndex, currentChildIndex, currentPlayingParent, currentIndex,
      onPlayPause, onStop, onNext, onPrev, playItem, tieAt, onTieBreak]);

  // "Selected" bar — same three focus sources the desktop clock panel reads
  // (a top-level/child leaf, a soundcheck item, or a PAC sub-choice).
  let selName = null, selContainer = null, selPlaying = false;
  const sectionAround = id => (findNode(setlistItems, id)?.ancestors || []).filter(a => a.isContainer).pop()?.name || null;
  if (focusedIndex >= 0 && playbackItems[focusedIndex]) {
    const item = playbackItems[focusedIndex];
    selName = getLiveItem(item).name || item.name;
    selPlaying = focusedIndex === currentIndex && isPlaying;
    selContainer = sectionAround(item.id);
  } else if (focusedSCItemId) {
    const found = findNode(setlistItems, focusedSCItemId);
    if (found) { selName = getLiveItem(found.node).name || found.node.name; selContainer = sectionAround(found.node.id); }
    selPlaying = isPlaying && focusedSCItemId === directId;
  } else if (focusedNestedItemId) {
    // A choice of a key command folder (or a song inside a choice that is a section)
    const found = findNode(setlistItems, focusedNestedItemId);
    if (found) {
      selName = getLiveItem(found.node).name || found.node.name;
      const at = locateChoice(setlistItems, focusedNestedItemId);
      selContainer = !at ? sectionAround(found.node.id)
        : at.choice.isContainer && !at.whole ? at.choice.name : sectionAround(at.folder.id);
      if (at) selPlaying = isPlaying && playbackItems[currentIndex]?.id === at.folder.id && at.choiceIdx === currentChildIndex
        && (at.whole || (at.sub === currentSubIndex && (at.subChild ?? -1) === currentSubChild));
    }
  }

  if (currentTie && currentIndex >= 0 && focusedIndex < 0 && !focusedNestedItemId && !focusedSCItemId) {
    selName = currentTie.name; selContainer = "TIE BREAKER"; selPlaying = isPlaying;
  }

  // Tapping the light: select what is playing (after looking around) and bring it into view.
  function showPlaying() {
    if (directId) {                                             // a soundcheck song, started by itself
      setFocusedSCItemId(directId); setFocusedIndex(-1); setFocusedNestedItemId(null);
      revealRow(directId);
      return;
    }
    if (!playingLeaf) return;
    setFocusedSCItemId(null);
    if (currentTie) { setFocusedIndex(-1); setFocusedNestedItemId(null); }       // (the tie breaker: no row is selected)
    else if (currentChildIndex >= 0) { setFocusedNestedItemId(playingLeaf.id); setFocusedIndex(-1); }
    else { setFocusedIndex(currentIndex); setFocusedNestedItemId(null); }
    revealRow(playingLeaf.id);
  }

  // An open chart follows the song: Next/Prev (stopped, they only move the selection) or
  // playback moving on switch it to the new song's chart — the same sheet type when the
  // song has it, else its first. A song with no chart gets the blank "No Sheet Music
  // Available" page (the viewer stays open, remembering the type, so the next song that
  // has a chart opens on it again).
  function followSong(name) {
    if (!name || !viewing || viewing.song === name) return;
    const list = prioritizedSheetsFor(name);
    const curType = (viewerSheets.find(sh => sh.file === viewing.file)?.type || viewing.type || "").toLowerCase();
    if (!list.length) { setViewing({ song: name, file: null, type: curType }); return; }
    const same = list.find(sh => (sh.type || "").toLowerCase() === curType);
    setViewing({ song: name, file: (same || list[0]).file });
  }
  function closeViewer() { setViewing(null); }
  const lastSelRef = useRef(selName);
  const lastPlayRef = useRef(playingName);
  useEffect(() => {
    if (lastSelRef.current === selName) return;
    lastSelRef.current = selName;
    followSong(selName);
  }, [selName]);
  useEffect(() => {
    if (lastPlayRef.current === playingName) return;
    lastPlayRef.current = playingName;
    if (isPlaying && !sheetPrefs.auto) followSong(playingName);   // "auto show" does its own switching
  }, [playingName]);

  // The "Up Next" box: the song after the one in the Now Playing box.
  const upNext = (() => {
    if (!selName) return null;
    if (selContainer === "TIE BREAKER") return { name: tieNames[currentTie.i + 1] || "Back to the song choice", hasSheet: false };
    let nxt = null;
    const at = focusedIndex < 0 && !focusedSCItemId ? locateChoice(setlistItems, focusedNestedItemId) : null;
    if (focusedIndex >= 0) nxt = playbackItems[focusedIndex + 1];
    else if (at) {
      // inside a choice that is a section: its next song, then whatever follows the folder
      const songs = sequence(at.choice);
      nxt = at.choice.isContainer && !at.whole && at.sub < songs.length - 1 ? songs[at.sub + 1]
        : playbackItems[playbackItems.findIndex(p => p.id === at.folder.id) + 1];
    } else {
      const idx = playbackItems.findIndex(p => getLiveItem(p).name === selName);
      nxt = idx >= 0 ? playbackItems[idx + 1] : null;
    }
    if (!nxt) return null;
    const name = getLiveItem(nxt).name || nxt.name;
    return { name, hasSheet: sheetsFor(name).length > 0 };
  })();

  // A tap on a row only ever SELECTS it. Playing happens from the play button, or by picking a key command's number
  // (the number keys, or the on-screen pad); never from tapping or double-tapping a row.
  function tapLeaf(pbIdx, item, childIndex, isFocused, focus, folder) {
    focus();
  }

  function renderRow(item, pbIdx, { sub = false, kcNum = null, folder = null, inChoice = null } = {}) {
    const live = getLiveItem(item);
    // a choice of a folder is the one playing when its folder plays it
    const choicePlaying = sub && !!folder && folder.id === currentPlayingItemId && kcNum === currentChildIndex;
    // a song inside a choice that is a section
    const songPlaying = !!inChoice && inChoice.folder.id === currentPlayingItemId && inChoice.choiceIdx === currentChildIndex
      && inChoice.sub === currentSubIndex && (inChoice.subChild ?? -1) === currentSubChild;
    const isCurrent = item.id === currentPlayingItemId || choicePlaying || songPlaying;
    const isFocused = item.id === focusedNestedItemId || (!sub && !inChoice && pbIdx === focusedIndex);
    // a choice that is a section shows the progress of the song it is on
    const song = choicePlaying && item.isContainer ? getLiveItem(targetOf(folder, kcNum, currentSubIndex) || item) : live;
    const dur = (live.end || 0) - (live.start || 0);
    const sdur = (song.end || 0) - (song.start || 0);
    const progress = isCurrent && isPlaying && !currentTie && sdur > 0 && !item.isContainer      // (a section shows it on its song)
      ? Math.max(0, Math.min(1, (position - (song.start || 0)) / sdur)) : 0;
    const tap = inChoice
      ? () => { setFocusedNestedItemId(item.id); setFocusedIndex(-1); setFocusedSCItemId(null); }
      : () => tapLeaf(pbIdx, item, sub ? kcNum : -1, isFocused, () => {
          if (sub) { setFocusedNestedItemId(item.id); setFocusedIndex(-1); }
          else { setFocusedIndex(pbIdx); setFocusedNestedItemId(null); }
          setFocusedSCItemId(null);
        }, folder);
    const choiceNum = sub && kcNum != null ? kcNum + 1 : (inChoice && inChoice.subChild >= 0 ? inChoice.subChild + 1 : null);
    const cls = "mstage-row" + (sub ? " sub" : "")
      + (isCurrent && isFocused ? " sel-play" : isCurrent ? " playing" : isFocused ? " selected" : "");
    return (
      <div key={item.id} data-row-id={item.id} className={cls} onClick={tap}>
        {/* the choices of a key command are numbered (that is the key to press); everything else keeps its colour dot */}
        {choiceNum != null
          ? <span className="mstage-choicenum" title={`Press ${choiceNum}`}>{choiceNum}</span>
          : <span className="mstage-dot" style={{ background: live.color }} />}
        <span className="mstage-name">{live.name}</span>
        {item.infiniteLoop && <span className="mstage-flag loop">∞</span>}
        {item.isContainer && <span className="mstage-flag">▶ {sequence(item).length}</span>}
        {!inChoice && (item.vote || (item.isFolder && item.keycommand)) && <span className="mstage-flag vote">VOTE</span>}
        {inChoice && item.isFolder && item.keycommand && <span className="mstage-flag">⌨ {(item.children || []).length}</span>}
        {sheetsFor(live.name).length > 0 && <span className="mstage-flag sheet">SHEET</span>}
        <span className="mstage-dur">{item.infiniteLoop ? "∞" : dur ? fmt(dur) : ""}</span>
        {progress > 0 && <div className="mstage-prog" style={{ width: `${progress * 100}%` }} />}
      </div>
    );
  }

  // The list. A section inside a section is listed like any other, set in from the left so it's clear where it ends.
  function sectionBlock(node, level, body) {
    const collapsed = stageCollapsed.has(node.id);
    const playingChild = itemsOf(node).find(c => c.id === currentPlayingItemId);
    return (
      <div key={node.id} className={level ? "mstage-nested" : undefined}>
        <div className={`mstage-sec-hdr${node.isSoundcheck ? " sc" : ""}${level ? " nested" : ""}${collapsed ? "" : " open"}`}
          onClick={() => toggleStageCollapsed(node.id)}>
          {node.isSoundcheck && <span className="mstage-sc-badge">SC</span>}
          <span className="mstage-sec-name">{node.name}</span>
          {sectionTime(node) && <span className="mstage-sec-time">{sectionTime(node)}</span>}
          {playingChild && <span className="mstage-sec-playing">→ {getLiveItem(playingChild).name}</span>}
          <span className="mstage-sec-toggle">{collapsed ? "▶" : "▼"}</span>
        </div>
        {!collapsed && body()}
      </div>
    );
  }

  // A key command folder's choices. A choice that is a section is followed by its songs, each one pickable.
  function renderChoices(folder, pbIdx) {
    const rows = (folder.children || []).map((choice, ci) => {
      const row = renderRow(choice, pbIdx, { sub: true, kcNum: ci, folder });
      if (!choice.isContainer) return row;
      const songs = sequence(choice);
      const inside = list => list.map(n => {
        if (n.isContainer) return n.disabled ? null : sectionBlock(n, 1, () => inside(n.children || []));
        const sub = songs.findIndex(sg => sg.id === n.id);
        const where = { folder, pbIdx, choiceIdx: ci, sub, subChild: -1 };
        if (n.isFolder && (n.children || []).length) {
          // a folder inside the choice: the folder, then ITS choices (sub-choices), each one pickable
          return (
            <React.Fragment key={n.id}>
              {renderRow(n, pbIdx, { inChoice: where })}
              <div className="mstage-choice-songs">
                {(n.children || []).map((c, k) => renderRow(c, pbIdx, { inChoice: { ...where, subChild: k } }))}
              </div>
            </React.Fragment>
          );
        }
        return renderRow(n, pbIdx, { inChoice: where });
      });
      return (
        <React.Fragment key={choice.id}>
          {row}
          <div className="mstage-choice-songs">{inside(choice.children || [])}</div>
        </React.Fragment>
      );
    });
    if (!tieNames.length || !rows.length) return rows;
    return [...rows,
      <div key={`${folder.id}-tie`} className={"mstage-row sub tie" + (currentTie && folder.id === currentPlayingItemId ? " playing" : "")}>
        <span className="mstage-choicenum">{rows.length + 1}</span>
        <span className="mstage-name">⚖ Tie breaker</span>
        <span className="mstage-flag">▶ {tieNames.length}</span>
      </div>];
  }

  function renderStage(list, level) {
    return list.map(node => {
      if (node.disabled) return null;
      if (node.isContainer) {
        const children = node.children || [];
        return children.length === 0 ? null : sectionBlock(node, level, () => renderStage(children, level + 1));
      }
      const pbIdx = playbackItems.findIndex(p => p.id === node.id);
      if (node.isFolder && node.keycommand) {
        return (
          <React.Fragment key={node.id}>
            {renderRow(node, pbIdx)}
            {renderChoices(node, pbIdx)}
          </React.Fragment>
        );
      }
      return renderRow(node, pbIdx);
    });
  }

  const setPct = stageTotalTime > 0 ? Math.min(100, (stageElapsed / stageTotalTime) * 100) : 0;

  return (
    <div className="mstage" style={{ "--list-zoom": listZoom / 100 }}>
      <div className="mstage-setprog"><div className="mstage-setprog-fill" style={{ width: `${setPct}%` }} /></div>

      <div className="mstage-body">
      {(() => {
        const secs = sections(setlistItems);
        if (!secs.length) return null;
        // "all shut" is what you can see: every top-level section closed (what is inside them is out of sight)
        const top = setlistItems.filter(x => x.isContainer && !x.disabled);
        const allShut = top.length ? top.every(x => stageCollapsed.has(x.id)) : secs.every(x => stageCollapsed.has(x.id));
        return (
          <div className="mstage-listbar">
            <button className="mstage-collapse-all" onClick={allShut ? onExpandAll : onCollapseAll}
              title={allShut ? "Open every section" : "Close every section"}>
              {allShut ? "▼ Expand all" : "▶ Collapse all"}
            </button>
          </div>
        );
      })()}
      <div className="mstage-list" ref={stageListRef}>
        {!activeSetlist ? (
          <div className="mstage-empty">No setlist loaded</div>
        ) : playbackItems.length === 0 ? (
          <div className="mstage-empty">Setlist is empty</div>
        ) : renderStage(setlistItems, 0)}
      </div>

      {showViewer && (
        <SheetViewer song={viewing.song} sheets={viewerSheets} activeFile={viewing.file}
          onClose={closeViewer}
          autoScroll={autoScroll} invert={sheetPrefs.invert}
          onToggleInvert={() => updateSheetPrefs({ invert: !sheetPrefs.invert })} />
      )}
      </div>

      {/* a looping tie breaker section waits for Next */}
      {!padFolder && currentTie && isPlaying && canControl && tieLoops[currentTie.i] && (
        <div className="mstage-pac">
          <button className="choice-reopen tie-next" onClick={onNext}>
            <span>NEXT ▶</span>
            <span className="tie-next-sub">∞ {currentTie.name} is looping · then {tieNames[currentTie.i + 1] || "the song choice"}</span>
          </button>
        </div>
      )}

      {/* a choice is waiting for a pick: the edges of the screen flash until it is made */}
      {padFolder && canControl && <div className="mstage-flash" aria-hidden="true" />}

      {padFolder && (() => {
        const leaves = padFolder.children || [];
        const count = leaves.length + (tieAt >= 0 ? 1 : 0);
        const { cols, rows, slots } = padSlots(count, padLayout);
        const title = `⌨ SELECT SONG${nestedWait ? ` · ${getLiveItem(nestedWait).name}` : ""}`;
        const key = (li, k) => {
          if (li == null) return <div key={`empty${k}`} className="mstage-pac-key empty" aria-hidden="true" />;
          if (li === tieAt) return (
            <button key="tiebreak" className="mstage-pac-key tie" onClick={() => padPick(li)}>
              <span className="mstage-pac-num">{li + 1}</span>
              <span className="mstage-pac-name">⚖ TIE BREAKER</span>
              <span className="mstage-pac-songs">{tieNames.map((n, k) => tieLoops[k] ? `${n} ∞` : n).join(" · ")}</span>
            </button>
          );
          const leaf = leaves[li];
          const lr = getLiveItem(leaf);
          return (
            <button key={leaf.id} className="mstage-pac-key"
              onClick={() => padPick(li)}>
              <span className="mstage-pac-num">{li + 1}</span>
              <span className="mstage-pac-name">{lr.name}</span>
              {leaf.isContainer && <span className="mstage-pac-songs">{sequence(leaf).map(sg => getLiveItem(sg).name).join(" · ")}</span>}
            </button>
          );
        };
        if (padPopup) {
          // a plain list with many choices goes two wide, so every button stays big without scrolling
          const wide = cols === 1 && count > 6;
          // rows with no song in them are left out, so the buttons that are there get the room
          const filled = Array.from({ length: rows }, (_, r) => slots.slice(r * cols, (r + 1) * cols))
            .filter(row => row.some(li => li != null));
          return (
            <div className="choice-pop" role="dialog" aria-label="Choose a song">
              <div className="choice-pop-box">
                <div className="choice-pop-head">
                  <div className="choice-pop-title">CHOOSE A SONG{nestedWait ? <span> · {getLiveItem(nestedWait).name}</span> : null}</div>
                  <button className="choice-pop-hide" onClick={() => setPadHidden(padFolderId)}>Hide</button>
                </div>
                {vote && <div className="choice-pop-vote">{vote.final ? "VOTE RESULT" : vote.ended ? "COUNTING" : "VOTE OPEN"}: <b>{vote.leading}</b></div>}
                <div className="choice-pop-keys"
                  style={{ gridTemplateColumns: `repeat(${wide ? 2 : cols}, minmax(0, 1fr))`,
                           gridTemplateRows: wide || cols === 1 ? undefined : `repeat(${filled.length}, minmax(0, 1fr))` }}>
                  {(wide ? Array.from({ length: count }, (_, i) => i) : filled.flat()).map(key)}
                </div>
              </div>
            </div>
          );
        }
        return (
          <div className="mstage-pac">
            {canControl
              ? <button className="choice-reopen" onClick={() => setPadHidden(null)}>⌨ CHOOSE A SONG</button>
              : <>
                  <div className="mstage-pac-hdr">{title}</div>
                  <div className={`mstage-pac-keys${padLayout.square ? " sq" : ""}`} style={padStyle(padLayout)}>{slots.map(key)}</div>
                </>}
          </div>
        );
      })()}

      {selName && (
        <div className="mstage-sel">
          <div className="mstage-sel-lbl">{isPlaying && !selPlaying ? "SELECTED" : "NOW PLAYING"}{selContainer ? ` · ${selContainer}` : ""}</div>
          <div className="mstage-sel-namerow">
            {/* glows while anything plays (tap: go to it); a quiet grey dot otherwise, so the name never shifts */}
            <PlayingDot playing={isPlaying} onClick={showPlaying} />
            <div className={`mstage-sel-name${selPlaying ? " playing" : ""}`}>{selName}</div>
          </div>
          {/* Always one row of chips, so the bar (and the song name) never changes size
              between songs: a placeholder chip stands in when there's no sheet music. */}
          {sheetPrefs.enabled && <div className="mstage-sel-sheets">
            {sheetsFor(selName).length > 0
              ? prioritizedSheetsFor(selName).map(sh => (
                <button key={sh.file}
                  className={`mstage-sheet-btn${showViewer && viewing.song === selName && viewing.file === sh.file ? " on" : ""}`}
                  onClick={() => (showViewer && viewing.song === selName && viewing.file === sh.file)
                    ? closeViewer()                                      // the lit chip: tap again to close the chart
                    : setViewing({ song: selName, file: sh.file })}>
                  {sh.type || "Sheet"}
                </button>
              ))
              : <span className="mstage-sheet-btn none">(no sheet music)</span>}
          </div>}
        </div>
      )}

      {vote && (
        <div className="mstage-vote">
          <span className="mstage-up-lbl">{vote.final ? "VOTE RESULT" : vote.ended ? "COUNTING" : "VOTE OPEN"}</span>
          <span className="mstage-up-name">{vote.leading}</span>
        </div>
      )}

      {selName && (
        <div className="mstage-up">
          <span className="mstage-up-lbl">UP NEXT</span>
          <span className="mstage-up-name">{upNext ? upNext.name : "End of setlist"}</span>
          {upNext && sheetPrefs.enabled && upNext.hasSheet && <span className="mstage-flag sheet">SHEET</span>}
        </div>
      )}

    </div>
  );
}

// ─────────────────────────────────────────────────────────────────────────────
// Main App
// ─────────────────────────────────────────────────────────────────────────────
export default function App() {
  // ── Connection ──────────────────────────────────────────────────────────────
  const [wsConnected,     setWsConnected]     = useState(false);
  const [reaperConnected, setReaperConnected] = useState(false);
  const [position,        setPosition]        = useState(0);
  const [isPlaying,       setIsPlaying]       = useState(false);
  const wsRef = useRef(null);

  // ── Projects / Regions ─────────────────────────────────────────────────────
  const [projects,     setProjects]     = useState([]);
  const [activeProjIdx,setActiveProjIdx]= useState(0);
  const [regions,      setRegions]      = useState([]);
  const [loadingRegions,setLoadingR]    = useState(false);

  // ── Search ─────────────────────────────────────────────────────────────────
  const [search,        setSearch]       = useState("");
  const [highlightedIdx,setHighlightIdx] = useState(0);
  const searchRef   = useRef(null);
  const regionListRef = useRef(null);

  // ── Setlists ───────────────────────────────────────────────────────────────
  const [allSetlists,   setAllSetlists]  = useState([]);
  const [activeSetlistId, setActiveId]   = useState(null);
  const activeSetlistIdRef = useRef(null); // WS onmessage closure needs current value, not stale
  useEffect(() => { activeSetlistIdRef.current = activeSetlistId; }, [activeSetlistId]);
  const activeSetlist = allSetlists.find(s => s.id === activeSetlistId) || null;
  const setlistItems  = activeSetlist?.items || [];

  // ── Playback items (containers are transparent — children promoted to top level) ──
  // Soundcheck children are included but tagged _isSoundcheck: true
  const playbackItems = React.useMemo(() => playOrder(setlistItems), [setlistItems]);

  const playbackItemsRef = useRef([]);
  useEffect(() => { playbackItemsRef.current = playbackItems; }, [playbackItems]);

  // ── Playback ───────────────────────────────────────────────────────────────
  const reaperIsPlayingRef = useRef(false); // always tracks real Reaper state from WS
  const [currentIndex,      setCurrentIndex]      = useState(-1);
  const [currentChildIndex, setCurrentChildIndex] = useState(-1); // -1 = not in a child
  const [currentSubIndex,   setCurrentSubIndex]   = useState(0);  // when that choice is a section: which of its songs
  const [currentSubChild,   setCurrentSubChild]   = useState(-1); // ...and when that song is a folder: which of ITS choices (-1: waiting on the folder)
  const [focusedIndex,      setFocusedIndex]      = useState(-1);
  const [autoAdvance,       setAutoAdvance]        = useState(true);
  const [activeId,          setDragId]             = useState(null);
  const currentChildIndexRef = useRef(-1);
  useEffect(() => { currentChildIndexRef.current = currentChildIndex; }, [currentChildIndex]);
  const currentSubIndexRef = useRef(0), currentSubChildRef = useRef(-1);
  useEffect(() => { currentSubIndexRef.current = currentSubIndex; }, [currentSubIndex]);
  useEffect(() => { currentSubChildRef.current = currentSubChild; }, [currentSubChild]);

  // Focused soundcheck item (by ID — soundcheck items aren't in playbackItems)
  const [focusedSCItemId, setFocusedSCItemId] = useState(null);
  const focusedSCItemIdRef = useRef(null);
  useEffect(() => { focusedSCItemIdRef.current = focusedSCItemId; }, [focusedSCItemId]);

  // Focused nested item (PAC folder child — not in playbackItems, not soundcheck)
  const [focusedNestedItemId, setFocusedNestedItemId] = useState(null);
  const focusedNestedItemIdRef = useRef(null);
  useEffect(() => { focusedNestedItemIdRef.current = focusedNestedItemId; }, [focusedNestedItemId]);

  // Whether the tray has designated THIS device as admin — only the admin
  // device gets Edit mode; everyone else is held to Stage view (server also
  // enforces this on /setlists POST, this just controls what's shown/usable).
  const [isAdmin, setIsAdmin] = useState(false); // locked down until the WS "role" message confirms otherwise
  const [canControl, setCanControl] = useState(true); // playback control — separate from admin, tray-assignable

  // ── UI mode ────────────────────────────────────────────────────────────────
  const [mode,          setMode]         = useState("edit"); // "edit" | "stage"
  const [showFileMenu,  setShowFileMenu] = useState(false);
  const [showProject,   setShowProject]  = useState(false);
  const [showConsole,   setShowConsole]  = useState(false);
  const [showDrawer,    setShowDrawer]   = useState(false);
  const [showSongSearch, setShowSongSearch] = useState(false);
  const [songMenu, setSongMenu] = useState(null);         // right-click in Edit mode: { x, y, item }
  const [replaceTarget, setReplaceTarget] = useState(null);   // the item that is getting another region
  const [announceTexts, setAnnounceTexts] = useState({});      // what the announcer says per region (by name)
  const [announcePrefix, setAnnouncePrefix] = useState("");    // words said before every name
  const [announceTarget, setAnnounceTarget] = useState(null);  // the item whose announcer text is being edited
  // The section highlighted in the editor: regions you add go into it (a new section is highlighted when
  // it's created; clicking a section's header highlights it; selecting any song clears it).
  const [focusedContainerId, setFocusedContainerId] = useState(null);
  const focusedContainerIdRef = useRef(null);
  const pendingFocusIdRef = useRef(null);          // a song just added from the region list: select it when it appears
  const [selectFirstTick, setSelectFirstTick] = useState(0);   // bumped when a setlist is chosen: select its first song
  useEffect(() => { focusedContainerIdRef.current = focusedContainerId; }, [focusedContainerId]);
  const [recentSongs, setRecentSongs] = useState(loadRecentSongs);
  const [confirmDlg,    setConfirmDlg]   = useState(null);   // {title, message, confirmLabel, onConfirm}
  const [narrow,        setNarrow]       = useState(false);
  const [showNewSetlist, setShowNewSetlist] = useState(false);
  const [newSetlistDraft, setNewSetlistDraft] = useState(null);
  const [relinkTarget, setRelinkTarget] = useState(null);

  // Bounce out of Edit mode the moment this device isn't (or stops being)
  // admin — covers the initial locked-down default and a live role change
  // pushed mid-session by the tray.
  useEffect(() => { if (!isAdmin && mode === "edit") setMode("stage"); }, [isAdmin, mode]);

  // ── Tracks / VU meters ─────────────────────────────────────────────────────
  const [directId,      setDirectId]     = useState(null);      // a soundcheck song started on its own

  // ── MIDI devices (available from bridge) ────────────────────────────────────
  const [midiDevices, setMidiDevices] = useState([]);

  // ── First-run detection ─────────────────────────────────────────────────────
  const [initialLoadDone, setInitialLoadDone] = useState(false);
  const [showWelcome,     setShowWelcome]     = useState(false);
  const [showInstructions, setShowInstructions] = useState(false);
  const [instructionsText, setInstructionsText] = useState("");

  // ── Focus panel — "regions" or "setlist" (determines arrow key target) ─────
  const [focusPanel, setFocusPanel] = useState("setlist"); // "regions" | "setlist"
  const focusPanelRef = useRef("setlist");
  useEffect(() => { focusPanelRef.current = focusPanel; }, [focusPanel]);

  const sensors = useSensors(
    // Touch-first: a short press-and-hold starts a drag so a quick swipe still
    // scrolls the list normally (a plain distance threshold fights scrolling
    // on a phone, where the same gesture is used for both).
    useSensor(PointerSensor, { activationConstraint: { delay: 200, tolerance: 8 } }),
    useSensor(KeyboardSensor, { coordinateGetter: sortableKeyboardCoordinates })
  );

  // ── Responsive detection ───────────────────────────────────────────────────
  useEffect(() => {
    const obs = new ResizeObserver(([e]) => setNarrow(e.contentRect.width < 720));
    obs.observe(document.body);
    return () => obs.disconnect();
  }, []);

  // ── WebSocket ──────────────────────────────────────────────────────────────
  useEffect(() => {
    if (!HAS_DEVICE_LABEL) return; // DeviceNameGate below blocks the UI until named, then reloads
    connectWS();
    return () => wsRef.current?.close();
  }, []);

  // Load setlists from disk on startup
  useEffect(() => {
    loadAllSetlistsFromDisk().then(lists => {
      if (lists.length > 0) {
        setAllSetlists(lists);
        // Auto-select the most recently used setlist (last in list or by lastUsed timestamp)
        const sorted = [...lists].sort((a, b) => (b.lastUsed || b.createdAt || 0) - (a.lastUsed || a.createdAt || 0));
        setActiveId(sorted[0].id);
        if ((sorted[0].items || []).length > 0) setMode("stage");
      } else {
        setShowWelcome(true);
      }
      setInitialLoadDone(true);
    });
  }, []);

  // Poll MIDI devices every 2s (WS slow-tick also updates this as a faster path)
  useEffect(() => {
    let mounted = true;
    const poll = async () => {
      try {
        const data = await fetch(`${API}/midi-devices`).then(r => r.json());
        if (mounted && Array.isArray(data)) setMidiDevices(data);
      } catch {}
    };
    poll();
    const iv = setInterval(poll, 2000);
    return () => { mounted = false; clearInterval(iv); };
  }, []);

  // Prefetch instructions on mount so they're ready instantly when the modal opens
  useEffect(() => {
    fetch(`${API}/instructions`).then(r => r.json())
      .then(data => { if (data?.text) setInstructionsText(data.text); })
      .catch(() => {});
  }, []);

  function fetchInstructions() { setShowInstructions(true); }

  // Nothing here opens Reaper or its project on its own. If the project that's
  // open isn't the setlist's, the companion shows a Windows notification (see
  // project_watch_loop in companion/main.py); the header's Launch Reaper button
  // is the only thing that starts Reaper.


  // Use a ref for fetchProjects/fetchRegions so the WS closure always sees current version
  const fetchProjectsRef = useRef(null);
  const fetchRegionsRef  = useRef(null);
  // PDF charts named after a region (companion/sheets.py). Re-fetched whenever
  // the regions or project change, since that's what decides what matches.
  const [sheets, setSheets] = useState([]);
  const [sheetPreload, setSheetPreload] = useState({ done: 0, total: 0 });
  // The genius_bridge.lua running in REAPER is older than the one this companion ships (it
  // only picks up a new copy when restarted) — some features, like beat-aligned song changes, need the new one.
  const [bridgeOutdated, setBridgeOutdated] = useState(false);
  // The banner must not flicker: a REAPER hiccup or two bridge copies taking turns writing the state file
  // would otherwise flip "connected" / "restart the bridge" on and off several times a second.
  const bridgeCurrentAtRef = useRef(0);         // last time the bridge reported an up-to-date version
  const bridgeOutdatedSinceRef = useRef(0);     // when it started reporting an old one (0 = it isn't)
  const reaperDownSinceRef = useRef(0);         // when REAPER first looked disconnected (0 = it doesn't)
  // REAPER's position in quarter notes and its tempo — the Now Playing light pulses on each quarter note.

  const ds = useDeviceSettings(sheets);          // per-device settings + the Settings screen (shared by Stage and Edit)
  const sheetsEnabled = ds.sheetPrefs.enabled;
  const [sheetFull, setSheetFull] = useState(false);   // a chart is open: it gets the whole screen but the transport bar
  const fetchSheetsRef = useRef(null);
  // Shown in the Stage footer: which companion this device is really talking to.
  const [companionVersion, setCompanionVersion] = useState("");
  async function fetchSheets() {
    try {
      const data = await fetch(`${API}/sheet-music`).then(r => r.json());
      const next = Array.isArray(data.sheets) ? data.sheets : [];
      setSheets(prev => (JSON.stringify(prev) === JSON.stringify(next) ? prev : next));
    } catch (e) { /* offline — keep whatever we had */ }
  }
  useEffect(() => { fetchSheetsRef.current = fetchSheets; });
  const activeProjIdxRef = useRef(0);
  const projPathRef = useRef("");         // the .rpp REAPER has open
  const lastPlaybackRef = useRef(null);   // what the PC last said is playing
  // The open project's tie breaker, and which of its songs is playing now ({i, name}) if it is.
  const [tie, setTie] = useState({ project: "", items: [] });
  const [currentTie, setCurrentTie] = useState(null);
  async function fetchTie() {
    try {
      const d = await fetch(`${API}/tiebreaker`).then(r => r.json());
      setTie({ project: d.project || "", items: Array.isArray(d.items) ? d.items : [] });
    } catch (e) { /* offline: keep what we had */ }
  }
  const refreshSetlistsRef = useRef(null);

  // ── Losing the PC ──
  // A device whose Wi-Fi drops often still thinks its socket is open. The PC talks many times a second, so a few
  // seconds of silence means the link is gone: it is dropped, redialled, and a warning covers the edges of the screen.
  const lastMsgRef = useRef(Date.now());
  const [link, setLink] = useState("ok");          // "ok" | "lost" | "back" (just reconnected)
  useEffect(() => {
    let downSince = 0, everUp = false, lost = false, backTimer = null;
    const check = setInterval(() => {
      const now = Date.now(), ws = wsRef.current;
      if (document.hidden) { lastMsgRef.current = now; return; }     // asleep: judge again once it is looked at
      if (ws && ws.readyState <= 1 && now - lastMsgRef.current > 4000) {
        const closed = ws.onclose;
        ws.onclose = null; ws.onmessage = null; ws.close();
        closed?.();                                                  // (don't wait for a dead socket to say so)
        lastMsgRef.current = now;
      }
      const cur = wsRef.current;
      if (cur && cur.readyState === 1 && now - lastMsgRef.current <= 4000) {
        downSince = 0; everUp = true;
        if (lost) { lost = false; setLink("back"); backTimer = setTimeout(() => setLink("ok"), 2500); }
        return;
      }
      downSince = downSince || now;
      if (!lost && now - downSince >= (everUp ? 1000 : 5000)) { lost = true; clearTimeout(backTimer); setLink("lost"); }
    }, 500);
    const seen = () => { if (!document.hidden) lastMsgRef.current = Date.now(); };
    document.addEventListener("visibilitychange", seen);
    return () => { clearInterval(check); clearTimeout(backTimer); document.removeEventListener("visibilitychange", seen); };
  }, []);

  function connectWS() {
    const ws = new WebSocket(WS_URL);
    wsRef.current = ws;
    lastMsgRef.current = Date.now();
    ws.onopen  = () => {
      setWsConnected(true); fetchProjectsRef.current?.(); fetchSheetsRef.current?.();
      fetch(`${API}/version`).then(r => r.json()).then(d => setCompanionVersion(d.version || "")).catch(() => {});
    };
    ws.onclose = () => {
      LIVE.sid = null;
      setWsConnected(false);
      reaperDownSinceRef.current = 0; bridgeOutdatedSinceRef.current = 0;
      setReaperConnected(false);
      setRegions([]);       // clear regions when disconnected
      setProjects([]);
      setTimeout(connectWS, 2000);
    };
    ws.onmessage = e => {
      lastMsgRef.current = Date.now();
      const m = JSON.parse(e.data);
      if (m.type === "connected" && m.session) { LIVE.sid = m.session; LIVE.at = performance.now(); }
      if (m.reaper_connected !== undefined) {
        if (m.reaper_connected) { reaperDownSinceRef.current = 0; setReaperConnected(true); }
        else {
          // only believe "not connected" once it has lasted a few seconds
          const nowT = Date.now();
          if (!reaperDownSinceRef.current) reaperDownSinceRef.current = nowT;
          if (nowT - reaperDownSinceRef.current >= 4000) setReaperConnected(false);
        }
      }
      if (m.is_playing !== undefined) { reaperIsPlayingRef.current = m.is_playing; setIsPlaying(m.is_playing); }
      if (m.position   !== undefined) setPosition(m.position);
      if (m.bridge_latest !== undefined && m.bridge_version) {
        // "restart the bridge" shows only once an old version has been reported steadily for a few seconds,
        // with no up-to-date report in between.
        const nowT = Date.now();
        if (m.bridge_version >= m.bridge_latest) {
          bridgeCurrentAtRef.current = nowT; bridgeOutdatedSinceRef.current = 0; setBridgeOutdated(false);
        } else {
          if (!bridgeOutdatedSinceRef.current) bridgeOutdatedSinceRef.current = nowT;
          if (nowT - bridgeOutdatedSinceRef.current >= 4000 && nowT - bridgeCurrentAtRef.current >= 10000) setBridgeOutdated(true);
        }
      }
      // REAPER is playing a song this page didn't start (the app was just opened or reloaded mid-show): find it
      // in the setlist by the active region, so the Now Playing / Up Next boxes and the list follow it.
      if (m.type === "transport" && m.is_playing && m.region_id && currentIndexRef.current < 0) {
        const idx = playbackItemsRef.current.findIndex(p => p.region_id === m.region_id || (!p.isFolder && getLiveItemRef.current?.(p)?.region_id === m.region_id));
        if (idx >= 0) { setCurrentIndex(idx); setCurrentChildIndex(-1); setFocusedIndex(idx); setFocusedNestedItemId(null); setFocusedSCItemId(null); }
      }
      // Sync playback selection from another client (e.g. mobile)
      if (m.type === "playback_state") lastPlaybackRef.current = m.item_id ? m : null;
      if (m.type === "playback_state" && m.item_id) setDirectId(null);
      if (m.type === "playback_state") setCurrentTie(m.item_id && m.tie != null ? { i: m.tie, name: m.tie_name || "Tie breaker" } : null);
      if (m.type === "tiebreaker_changed") fetchTie();
      if (m.type === "playback_state" && m.ended) setCurrentIndex(-1);      // the set is over
      if (m.type === "playback_state" && m.item_id) {
        const idx = playbackItemsRef.current.findIndex(i => i.id === m.item_id);
        if (idx >= 0) {
          setCurrentIndex(idx);
          setCurrentChildIndex(m.child_index ?? -1);
          setCurrentSubIndex(m.sub_index ?? 0);
          setCurrentSubChild(m.sub_choice ?? -1);
          setFocusedSCItemId(null);
          const childIdx = m.child_index ?? -1;
          if (m.tie != null) {
            // The tie breaker: no row is selected, so whatever gets tapped is a real pick (and Play plays it)
            setFocusedIndex(-1);
            setFocusedNestedItemId(null);
          } else if (childIdx >= 0) {
            // Playing a PAC child — move focus to the leaf, not the folder
            const parentItem = playbackItemsRef.current[idx];
            const leaf = (parentItem?.children || [])[childIdx];
            if (leaf) { setFocusedNestedItemId(leaf.isContainer ? (targetOf(parentItem, childIdx, m.sub_index ?? 0, m.sub_choice ?? -1)?.id || leaf.id) : leaf.id); setFocusedIndex(-1); }
            else      { setFocusedIndex(idx); setFocusedNestedItemId(null); }
          } else {
            setFocusedIndex(idx);
            setFocusedNestedItemId(null);
          }
        } else {
          // Check if it's a soundcheck item (not in playbackItems)
          const scContainer = setlistItemsRef.current.find(
            si => si.isContainer && si.isSoundcheck &&
                  (si.children || []).some(c => c.id === m.item_id)
          );
          if (scContainer) {
            setFocusedSCItemId(m.item_id);
            setFocusedIndex(-1);
            setFocusedNestedItemId(null);
          }
        }
      }
      if (m.type === "midi_devices") {
        setMidiDevices(Array.isArray(m.devices) ? m.devices : []);
      }
      // Server detected a change — auto-refresh
      if (m.type === "regions_changed") {
        fetchRegionsRef.current?.(activeProjIdxRef.current);
        fetchSheetsRef.current?.();
      }
      if (m.type === "projects_changed") {
        fetchProjectsRef.current?.();
        fetchSheetsRef.current?.();
      }
      // Just (re)connected — fetch everything fresh
      if (m.type === "connection_changed" && m.reaper_connected) {
        fetchProjectsRef.current?.();
        fetchSheetsRef.current?.();
      }
      // Tray assigned/changed the admin device — takes effect immediately,
      // including for devices already mid-session (no reconnect needed).
      if (m.type === "role") {
        setIsAdmin(!!m.isAdmin);
        setCanControl(m.canControl !== false);
      }
      // Setlists live on this PC (companion), not on any one phone — when a
      // DIFFERENT device saves a change, pull the fresh copy. Skip our own
      // echo so an in-progress local edit (e.g. mid-drag reorder) never gets
      // clobbered by the server confirming the save we just made.
      if (m.type === "setlists_changed" && m.by_device_id !== DEVICE_ID) {
        refreshSetlistsRef.current?.();
      }
    };
  }

  // ── Data fetching ──────────────────────────────────────────────────────────
  async function fetchProjects() {
    fetchTie();
    try {
      const d = await fetch(`${API}/projects`).then(r => r.json());
      setProjects(d);
      if (!d || d.length === 0) { setRegions([]); return; }
      const act = d.find(p => p.active) || d[0];
      const idx = act?.index ?? 0;
      projPathRef.current = act?.path || "";
      setActiveProjIdx(idx);
      activeProjIdxRef.current = idx;
      fetchRegions(idx);
    } catch(e) { console.error(e); }
  }

  async function fetchRegions(idx = activeProjIdx) {
    setLoadingR(true); setHighlightIdx(0);
    try {
      const d = await fetch(`${API}/regions?project_index=${idx}`).then(r => r.json());
      setRegions(d || []);
      if (d && d.length > 0) syncSetlistPositions(d);
    } catch(e) { console.error(e); setRegions([]); }
    finally { setLoadingR(false); }
  }

  // The saved setlists follow their regions around (moved, reordered, renamed). Only the setlists of the project
  // REAPER has open: another project's regions must never be matched against them.
  function syncSetlistPositions(regions) {
    if (!allSetlists || allSetlists.length === 0) return;
    const norm = p => String(p || "").replace(/\\/g, "/").toLowerCase();
    const open = norm(projPathRef.current);
    let changed = false;
    const updated = allSetlists.map(setlist => {
      const mine = setlist.rppPath ? !!open && norm(setlist.rppPath) === open : setlist.id === activeSetlistId;
      if (!mine) return setlist;
      const items = syncRegions(setlist.items || [], regions);
      if (JSON.stringify(items) === JSON.stringify(setlist.items || [])) return setlist;
      changed = true;
      return { ...setlist, items };
    });
    if (!changed) return;
    setAllSetlists(updated);
    saveAllSetlistsToDisk(updated);
  }

  // Keep refs up to date so WS closure can call them
  useEffect(() => { fetchProjectsRef.current = fetchProjects; });
  useEffect(() => { fetchRegionsRef.current  = fetchRegions; });
  useEffect(() => { activeProjIdxRef.current = activeProjIdx; }, [activeProjIdx]);

  // Re-fetch regions whenever Reaper connects or active setlist changes
  useEffect(() => { if (reaperConnected) fetchProjects(); }, [reaperConnected]);
  useEffect(() => { if (reaperConnected && activeSetlistId) fetchProjects(); }, [activeSetlistId]);

  function selectProject(idx) {
    setActiveProjIdx(idx);
    setSearch("");
    fetchRegions(idx);
  }

  // ── Filtered regions ───────────────────────────────────────────────────────
  const [regionSort, setRegionSort] = useState(() => localStorage.getItem("regionSort") || "id-desc"); // "default" | "name" | "id" | "id-desc"
  const filtered = React.useMemo(() => {
    const base = regions.filter(r => r.name.toLowerCase().includes(search.toLowerCase()));
    if (regionSort === "name")    return [...base].sort((a, b) => a.name.localeCompare(b.name));
    if (regionSort === "id")      return [...base].sort((a, b) => a.index - b.index);
    if (regionSort === "id-desc") return [...base].sort((a, b) => b.index - a.index);
    return base;
  }, [regions, search, regionSort]);
  useEffect(() => setHighlightIdx(0), [search, regionSort]);
  useEffect(() => {
    if (!regionListRef.current) return;
    regionListRef.current.querySelector(`[data-idx="${highlightedIdx}"]`)?.scrollIntoView({ block:"nearest" });
  }, [highlightedIdx]);

  // Scroll focused setlist item into view: when it isn't in view, it lands a quarter of the way down the list
  const slListRef = useRef(null);
  useEffect(() => {
    if (!slListRef.current || focusedIndex < 0) return;
    const el = slListRef.current.querySelector(`[data-sli="${focusedIndex}"]`);
    if (el) revealInQuarter(el);
  }, [focusedIndex]);

  // Scroll stage list current/focused item into view
  const stageListRef = useRef(null);
  useEffect(() => {
    if (!stageListRef.current || currentIndex < 0) return;
    const el = stageListRef.current.querySelector(`[data-stage-idx="${currentIndex}"]`);
    el?.scrollIntoView({ block: "nearest", behavior: "smooth" });
  }, [currentIndex]);
  useEffect(() => {
    if (!stageListRef.current || focusedIndex < 0) return;
    const el = stageListRef.current.querySelector(`[data-stage-idx="${focusedIndex}"]`);
    el?.scrollIntoView({ block: "nearest", behavior: "smooth" });
  }, [focusedIndex]);

  function handleSearchKey(e) {
    if (e.key === "ArrowDown") { e.preventDefault(); setHighlightIdx(i => Math.min(i+1, filtered.length-1)); }
    else if (e.key === "ArrowUp") { e.preventDefault(); setHighlightIdx(i => Math.max(i-1, 0)); }
    else if (e.key === "Enter") { e.preventDefault(); const r = filtered[highlightedIdx]; if(r) addToSetlist(r); }
    else if (e.key === "Escape") { setSearch(""); searchRef.current?.blur(); }
  }

  // ── Setlist mutations ──────────────────────────────────────────────────────
  function mutateSetlist(fn) {
    setAllSetlists(prev => {
      const next = prev.map(s => s.id === activeSetlistId ? { ...s, items: fn(s.items || []) } : s);
      saveAllSetlistsToDisk(next);
      return next;
    });
  }

  function addToSetlist(region) {
    // A section is highlighted: the region goes into it (at its end).
    const hl = focusedContainerIdRef.current;
    if (hl && findNode(setlistItemsRef.current, hl)?.node.isContainer) { addToContainer(hl, region); return; }
    const newItem = { ...region, id: uid(), region_id: region.id };
    pendingFocusIdRef.current = newItem.id;      // …and it becomes the selected song once it's in the list
    const focusedId = focusedIndexRef.current >= 0 ? playbackItemsRef.current[focusedIndexRef.current]?.id : null;
    const focusedItem = focusedId ? playbackItemsRef.current.find(i => i.id === focusedId) : null;

    // The selected song is a folder: the region becomes one of its choices
    if (focusedItem?.isFolder) {
      mutateSetlist(items => updateNode(items, focusedItem.id, n => ({ ...n, children: [...(n.children || []), newItem] })));
      return;
    }
    // Otherwise it goes right after the selected song, wherever that is (in a section, or at the top level)
    mutateSetlist(items => (focusedId && findNode(items, focusedId) ? insertAfter(items, focusedId, newItem) : [...items, newItem]));
  }

  function removeFromSetlist(id) {
    mutateSetlist(items => {
      const pbItems = playbackItemsRef.current;
      const pbIdx = pbItems.findIndex(i => i.id === id);
      setCurrentIndex(ci => ci > pbIdx ? ci-1 : ci === pbIdx ? -1 : ci);
      return removeNode(items, id);
    });
  }

  function toggleItemFlag(itemId, flag) {
    if (flag === 'isFolder') {
      // Turning a folder back into a plain song would throw its choices away: it has to be emptied first.
      const cur = findNode(setlistItemsRef.current, itemId)?.node;
      const inner = cur && cur.isFolder ? (cur.children || []) : [];
      if (inner.length > 0) {
        askConfirm({
          title: "REMOVE THE ITEMS INSIDE FIRST",
          message: `"${cur.name}" still has ${inner.length} ${inner.length === 1 ? "item" : "items"} inside it (${inner.map(c => c.name).slice(0, 4).join(", ")}${inner.length > 4 ? ", …" : ""}). Remove them all, then you can change it back to a single song.`,
        });
        return;
      }
    }
    mutateSetlist(items => updateNode(items, itemId, item => {
      if (flag === 'isFolder') {
        return item.isFolder
          ? { ...item, isFolder: false, children: [], selectedChildIdx: 0 }
          : { ...item, isFolder: true, children: item.children || [], selectedChildIdx: item.selectedChildIdx ?? 0 };
      }
      return { ...item, [flag]: !item[flag] };
    }));
  }

  function toggleFolderCollapsed(itemId) {
    setAllSetlists(prev => prev.map(s => s.id === activeSetlistId
      ? { ...s, items: updateNode(s.items || [], itemId, i => ({ ...i, collapsed: !i.collapsed })) }
      : s
    ));
  }

  // The highlighted region becomes one more choice of the folder.
  function addChildToFolder(folderId) {
    const region = filteredRef.current[highlightedIdxRef.current];
    if (!region) return;
    const child = { ...region, id: uid(), region_id: region.id };
    mutateSetlist(items => updateNode(items, folderId, n => ({ ...n, children: [...(n.children || []), child] })));
  }

  function removeChildFromFolder(folderId, childId) {
    mutateSetlist(items => removeNode(items, childId));
  }

  function setSelectedChild(folderId, childIdx) {
    mutateSetlist(items => updateNode(items, folderId, n => ({ ...n, selectedChildIdx: childIdx })));
  }

  // ── Container functions ────────────────────────────────────────────────────
  function createContainer() {
    const newItem = { id: uid(), name: "New Section", isContainer: true, collapsed: false, children: [] };
    const hl = focusedContainerIdRef.current;
    mutateSetlist(items => {
      const focusedId = focusedIndexRef.current >= 0 ? playbackItemsRef.current[focusedIndexRef.current]?.id : null;
      // a section is highlighted: the new one goes right after it; else after the selected song; else at the end
      const anchor = hl && findNode(items, hl) ? hl : focusedId && findNode(items, focusedId) ? focusedId : null;
      const found = anchor ? findNode(items, anchor) : null;
      if (!found) return [...items, newItem];
      const parentId = found.parent ? found.parent.id : null;
      return canNest(items, newItem, parentId) ? insertAfter(items, anchor, newItem) : [...items, newItem];
    });
    // highlight it, so the next region you click goes into it
    setFocusedIndex(-1); setFocusedNestedItemId(null); setFocusedSCItemId(null);
    setFocusedContainerId(newItem.id);
  }

  // A new section inside a section, or as one of a folder's choices (up to MAX_NEST deep).
  function addSectionTo(parentId) {
    const newItem = { id: uid(), name: "New Section", isContainer: true, collapsed: false, children: [] };
    mutateSetlist(items => (canNest(items, newItem, parentId)
      ? insertNode(updateNode(items, parentId, n => ({ ...n, collapsed: false })), parentId, newItem)
      : items));
    setFocusedIndex(-1); setFocusedNestedItemId(null); setFocusedSCItemId(null);
    setFocusedContainerId(newItem.id);
  }

  function addToContainer(containerItemId, region) {
    const newItem = { ...region, id: uid(), region_id: region.id };
    pendingFocusIdRef.current = newItem.id;
    mutateSetlist(items => {
      const found = findNode(items, containerItemId);
      if (!found) return items;
      const children = found.node.children || [];
      const focusedId = focusedIndexRef.current >= 0 ? playbackItemsRef.current[focusedIndexRef.current]?.id : null;
      const focusedChildIdx = focusedId ? children.findIndex(c => c.id === focusedId) : -1;
      return insertNode(items, containerItemId, newItem, focusedChildIdx < 0 ? undefined : focusedChildIdx + 1);
    });
  }

  function addFolderToContainer(containerItemId) {
    mutateSetlist(items => items.map(item =>
      item.id === containerItemId
        ? { ...item, children: [...(item.children||[]), { id: uid(), name: "New Folder", isFolder: true, keycommand: false, children: [], collapsed: false }] }
        : item
    ));
  }

  function removeContainerChild(containerItemId, childId) {
    mutateSetlist(items => removeNode(items, childId));
  }

  function toggleContainerCollapsed(itemId) {
    setAllSetlists(prev => prev.map(s => s.id === activeSetlistId
      ? { ...s, items: updateNode(s.items || [], itemId, i => ({ ...i, collapsed: !i.collapsed })) }
      : s
    ));
  }

  function toggleContainerSoundcheck(itemId) {
    setAllSetlists(prev => {
      const next = prev.map(s => s.id === activeSetlistId
        ? { ...s, items: updateNode(s.items || [], itemId, i => ({ ...i, isSoundcheck: !i.isSoundcheck })) }
        : s
      );
      saveAllSetlistsToDisk(next);
      return next;
    });
  }

  function toggleContainerDisabled(itemId) {
    setAllSetlists(prev => {
      const next = prev.map(s => s.id === activeSetlistId
        ? { ...s, items: updateNode(s.items || [], itemId, i => ({ ...i, disabled: !i.disabled })) }
        : s
      );
      saveAllSetlistsToDisk(next);
      return next;
    });
  }

  function expandAllContainers() {
    setAllSetlists(prev => prev.map(s => s.id === activeSetlistId
      ? { ...s, items: mapSections(s.items || [], i => ({ ...i, collapsed: false })) }
      : s
    ));
  }
  function collapseAllContainers() {
    setAllSetlists(prev => prev.map(s => s.id === activeSetlistId
      ? { ...s, items: mapSections(s.items || [], i => ({ ...i, collapsed: true })) }
      : s
    ));
  }

  // Disabled section collapse (edit view)
  const [disabledSectionCollapsed, setDisabledSectionCollapsed] = useState(false);

  // Stage-view independent collapse state — default all containers collapsed
  const [stageCollapsed, setStageCollapsed] = useState(() => new Set());
  const stageCollapsedRef = useRef(new Set());
  useEffect(() => { stageCollapsedRef.current = stageCollapsed; }, [stageCollapsed]);
  function toggleStageCollapsed(itemId) {
    setStageCollapsed(prev => {
      const next = new Set(prev);
      next.has(itemId) ? next.delete(itemId) : next.add(itemId);
      return next;
    });
  }
  // The Collapse all / Expand all button on the Stage view; what was chosen last is what the next setlist opens with.
  function collapseAllStage() {
    setStageCollapsed(new Set(sections(setlistItems).map(i => i.id)));
    try { localStorage.setItem(STAGE_COLLAPSE_KEY, "collapsed"); } catch { /* private mode */ }
  }
  function expandAllStage() {
    setStageCollapsed(new Set());
    try { localStorage.setItem(STAGE_COLLAPSE_KEY, "expanded"); } catch { /* private mode */ }
  }

  function toggleKeycommand(itemId) {
    mutateSetlist(items => updateNode(items, itemId, item => {
      const next = !item.keycommand;
      return { ...item, keycommand: next, ...(next ? { infiniteLoop: true } : {}) };
    }));
  }

  function renameItem(itemId, newName) {
    mutateSetlist(items => updateNode(items, itemId, item => ({ ...item, name: newName })));
  }

  // Right-click in Edit mode: the song (or folder, or choice) gets another region, keeping everything else about it.
  function replaceRegion(itemId, region) {
    mutateSetlist(items => updateNode(items, itemId, item => ({
      ...item, name: region.name, start: region.start, end: region.end, color: region.color,
      region_id: region.id, rid: region.rid, guid: region.guid,
    })));
  }

  // ── Playback ───────────────────────────────────────────────────────────────
  // quantize: when something is already playing, the bridge waits for the next quarter
  // note before jumping to this song. What happens at the song's END is not decided here: the PC
  // runs the set (companion/sequencer.py) and tells every screen, so a screen can come and go.
  async function playItem(item, index, childIndex = -1, updateFocus = true, quantize = true, subIndex = 0, subChild = -1) {
    if (!canControl) return; // view-only device — tray revoked Play/Stop
    const targetItem = targetOf(item, childIndex, subIndex, subChild);     // (a choice that is a section plays its songs in turn)
    if (!targetItem) return;
    const live = getLiveItem(targetItem);
    setCurrentTie(null);
    setDirectId(null);
    setCurrentIndex(index);
    setCurrentChildIndex(childIndex);
    setCurrentSubIndex(childIndex >= 0 ? subIndex : 0);
    setCurrentSubChild(childIndex >= 0 ? subChild : -1);
    if (updateFocus) {
      if (childIndex >= 0) {
        // PAC leaf played — keep selection on the leaf, not the folder
        const leaf = item.children[childIndex];
        if (leaf) { setFocusedNestedItemId(leaf.isContainer ? targetItem.id : leaf.id); setFocusedIndex(-1); setFocusedSCItemId(null); }
      } else {
        setFocusedIndex(index);
        setFocusedNestedItemId(null);
        setFocusedSCItemId(null);
      }
    }
    setIsPlaying(true);
    setPosition(live.start);
    try {
      await fetch(`${API}/play`, {
        method:"POST", headers:{"Content-Type":"application/json"},
        body: JSON.stringify({ region_id: targetItem.region_id, start: live.start, end: live.end, item_id: item.id, child_index: childIndex, sub_index: subIndex, sub_choice: subChild, quantize, name: live.name, setlist_id: activeSetlistId, v: 2 }),
      });
    } catch(e) { console.error(e); }
  }

  // TIE BREAKER chosen from a song choice (childIndex -1: the folder's own choice; else the sub-choice waiting inside
  // that choice). The PC plays the project's tie breaker and then returns to that same choice.
  const tieParts = React.useMemo(() => tie.items.map(it => ({ it, r: findRegion(it, regions) })).filter(p => p.r), [tie, regions]);
  const tieSongs = tieParts.map(p => p.r);
  const tieNames = tieSongs.map(r => r.name);
  const tieLoops = tieParts.map(p => !!p.it.infiniteLoop);
  // Next / Prev while the tie breaker plays: its next or previous section; on from the last is back to the choice (the
  // PC works it out).
  async function playTieStep(by) {
    if (!canControl) return;
    try {
      await fetch(`${API}/tiebreak/step`, {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ by }),
      });
    } catch (e) { console.error(e); }
  }
  async function playTieBreak(item, index, childIndex = -1, subIndex = 0, at = 0) {
    const song = tieSongs[at];
    if (!canControl || !song) return;
    setCurrentTie({ i: at, name: song.name });
    setDirectId(null);
    setCurrentIndex(index);
    setCurrentChildIndex(childIndex);
    setCurrentSubIndex(childIndex >= 0 ? subIndex : 0);
    setCurrentSubChild(-1);
    setFocusedIndex(-1); setFocusedNestedItemId(null); setFocusedSCItemId(null);      // (see the playback_state handler)
    setIsPlaying(true);
    setPosition(song.start);
    try {
      await fetch(`${API}/tiebreak`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ item_id: item.id, child_index: childIndex, sub_index: subIndex, setlist_id: activeSetlistId, at }),
      });
    } catch (e) { console.error(e); }
  }
  const tieRef = useRef(null);      // the number keys' handler is set up once: it asks here for the current tie breaker
  tieRef.current = { count: tieSongs.length, play: playTieBreak };
  function saveTie(items) {
    setTie(t => ({ ...t, items }));
    fetch(`${API}/tiebreaker`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ project: tie.project, items }),
    }).catch(e => console.error(e));
  }

  async function pausePlayback() {
    if (!canControl) return;
    setIsPlaying(false);
    try { await fetch(`${API}/pause`, { method:"POST" }); } catch(e){}
  }

  async function stopPlayback() {
    if (!canControl) return;
    setIsPlaying(false);
    setCurrentTie(null);
    try { await fetch(`${API}/stop`, { method:"POST" }); } catch(e){}
  }

  async function playDirect(item) {
    if (!canControl) return;
    setDirectId(item.id);
    const live = getLiveItem(item);
    try {
      await fetch(`${API}/play`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ region_id: live.region_id || "", start: live.start, end: live.end }),
      });
    } catch(e) { console.error(e); }
  }

  async function playSelected() {
    if (!canControl) return;
    try {
      await fetch(`${API}/play-selected`, {
        method:"POST", headers:{"Content-Type":"application/json"},
        body: JSON.stringify({ project_index: activeProjIdx }),
      });
    } catch(e) { console.error(e); }
  }

  // The selection always follows the song being played (the Stage view's one display shows
  // it as NOW PLAYING). `manual`: the Next arrow / hotkey rather than the setlist moving on
  // by itself — only a manual change waits for the next quarter note.
  function playNext(manual = false) {
    const items = playbackItemsRef.current;
    const n = currentIndexRef.current + 1;
    if (n < items.length) playItem(items[n], n, -1, true, manual === true);
    else { stopPlayback(); setCurrentIndex(-1); }
  }

  function launchShow() {
    const items = playbackItemsRef.current;
    const firstIdx = items.findIndex(i => !i._isSoundcheck);
    if (firstIdx < 0) return;
    setMode("stage");
    playItem(items[firstIdx], firstIdx);
  }

  // The Next / Prev arrows (and their hotkeys). Playing: go to the next/previous song
  // and play it. Stopped or paused: only move the selection — nothing starts.
  function stepSong(dir) {
    const items = playbackItemsRef.current;
    if (isPlayingRef.current) { if (currentTie) playTieStep(dir); else if (dir > 0) playNext(true); else playPrev(); return; }
    const base = focusedIndexRef.current >= 0 ? focusedIndexRef.current : currentIndexRef.current;
    const target = base < 0 ? (dir > 0 ? 0 : -1) : base + dir;
    if (target < 0 || target >= items.length) return;
    setFocusedIndex(target);
    setFocusedNestedItemId(null);
    setFocusedSCItemId(null);
  }

  function playPrev() {
    const items = playbackItemsRef.current;
    const p = currentIndexRef.current - 1;
    if (p >= 0) playItem(items[p], p);
  }

  // While the tie breaker plays, the arrow keys (or whatever is bound to Next / Previous) step through ITS sections and
  // nothing else gets them — otherwise they'd move the selection, or jump to another setlist song. (Capture phase: this
  // runs before the other key handlers. No dependency list: always the current song.)
  useEffect(() => {
    if (!currentTie || !isPlaying || !canControl || ds.listeningFor) return undefined;
    function onTieKey(e) {
      const ae = document.activeElement;
      const typing = ae?.tagName === "TEXTAREA"
        || (ae?.tagName === "INPUT" && !["checkbox", "radio", "range", "button", "submit"].includes(ae.type));
      if (typing || showFileMenu || showProject || showConsole || showDrawer) return;
      const k = normalizeKey(e);
      const bound = Object.keys(ds.hotkeys).find(x => ds.hotkeys[x] === k);
      const arrow = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }[e.key];
      const by = bound === "next" ? 1 : bound === "prev" ? -1 : bound ? 0 : arrow || 0;
      if (!by) return;
      e.preventDefault();
      e.stopPropagation();
      if (!e.repeat) playTieStep(by);      // (a held key or pedal is one step)
    }
    window.addEventListener("keydown", onTieKey, true);
    return () => window.removeEventListener("keydown", onTieKey, true);
  });

  // Same play/pause decision the transport bar's PLAY button makes — pulled
  // out so the Stage-view hotkey can trigger the identical behavior.
  // True when what is selected is what plays. A choice of a key command folder is selected by its own id, not by the
  // folder's place in the list, so it counts when it's the choice that is playing.
  function selectionIsPlaying() {
    if (!isPlaying || focusedSCItemId) return false;
    if (currentTie) return focusedIndex < 0 && !focusedNestedItemId;      // (anything tapped is something else)
    if (focusedIndex >= 0) return focusedIndex === currentIndex;
    const at = currentChildIndex >= 0 ? locateChoice(setlistItems, focusedNestedItemId) : null;
    return !!at && playbackItems[currentIndex]?.id === at.folder.id && at.choiceIdx === currentChildIndex
      && (at.whole || (at.sub === currentSubIndex && (at.subChild ?? -1) === currentSubChild));
  }

  function handleTransportPlayPause() {
    const selIsPlaying = selectionIsPlaying();
    if (selIsPlaying) { pausePlayback(); return; }
    // paused in the tie breaker: play carries on with the tie breaker song it was on
    if (currentTie && currentIndex >= 0 && focusedIndex < 0 && !focusedNestedItemId && !focusedSCItemId && playbackItems[currentIndex]) {
      playTieBreak(playbackItems[currentIndex], currentIndex, currentChildIndex, currentSubIndex, currentTie.i); return;
    }
    if (focusedSCItemId) {
      const found = findNode(setlistItems, focusedSCItemId);
      if (found) playDirect(found.node);
      return;
    }
    if (focusedIndex < 0 && focusedNestedItemId) {      // a chosen song of a folder: play that one
      const at = locateChoice(setlistItems, focusedNestedItemId);
      const pbIdx = at ? playbackItems.findIndex(p => p.id === at.folder.id) : -1;
      if (pbIdx >= 0) { playItem(at.folder, pbIdx, at.choiceIdx, true, true, at.sub, at.subChild ?? -1); return; }
    }
    const fi = focusedIndex >= 0 ? focusedIndex : (currentIndex >= 0 ? currentIndex : 0);
    if (playbackItems[fi]) playItem(playbackItems[fi], fi);
  }

  // ── Global keyboard nav — works in both edit and stage modes ─────────────
  // Uses a ref so the closure always sees current state
  const focusedIndexRef           = useRef(-1);
  const setlistItemsRef           = useRef([]);
  const isPlayingRef              = useRef(false);
  const currentIndexRef           = useRef(-1);
  const getLiveItemRef            = useRef(null);   // the websocket handler (set up earlier) needs the current region lookup
  useEffect(() => { getLiveItemRef.current = getLiveItem; });
  const filteredRef               = useRef([]);
  const highlightedIdxRef         = useRef(0);
  const regionsRef                = useRef([]);
  const toggleContainerCollapsedRef = useRef(null);
  useEffect(() => { focusedIndexRef.current   = focusedIndex; },   [focusedIndex]);
  useEffect(() => { setlistItemsRef.current   = setlistItems; },   [setlistItems]);
  useEffect(() => { isPlayingRef.current      = isPlaying; },      [isPlaying]);
  useEffect(() => { currentIndexRef.current   = currentIndex; },   [currentIndex]);
  useEffect(() => { filteredRef.current       = filtered; },       [filtered]);
  useEffect(() => { highlightedIdxRef.current = highlightedIdx; }, [highlightedIdx]);
  useEffect(() => { regionsRef.current        = regions; },        [regions]);
  useEffect(() => { toggleContainerCollapsedRef.current = toggleContainerCollapsed; });

  // Always look up live region positions from Reaper rather than stale stored values (by the region's own ID,
  // see findRegion).
  function getLiveItem(item) {
    if (!item || item.isContainer) return item;
    const r = findRegion(item, regionsRef.current);
    if (!r) return item;
    const { rid, guid, ...live } = withRegion(item, r);      // (ids are saved by the sync, not here)
    return { ...live, ...(item.rid !== undefined ? { rid: item.rid } : {}), ...(item.guid ? { guid: item.guid } : {}) };
  }

  // Helper: effective duration for Pick A Cover items uses the selected child (timingChildIdx = selectedChildIdx, default 0)
  function getEffectiveDuration(item) {
    const r = getLiveItem(item);
    if (item.isFolder && item.keycommand && (item.children || []).length > 0) {
      const idx = Math.min(item.selectedChildIdx ?? 0, item.children.length - 1);
      const choice = item.children[idx];
      return sequence(choice).reduce((sum, song) => { const cr = getLiveItem(song); return sum + (cr.end || 0) - (cr.start || 0); }, 0);
    }
    return (r.end || 0) - (r.start || 0);
  }

  useEffect(() => {
    function onKey(e) {
      if (showFileMenu || showProject || showConsole || showDrawer) return;
      const tag = document.activeElement?.tagName;
      if (tag === "INPUT" || tag === "TEXTAREA") return;

      const panel = focusPanelRef.current;

      if (e.key === "ArrowDown" || e.key === "ArrowUp") {
        e.preventDefault();
        const dir = e.key === "ArrowDown" ? 1 : -1;

        if (panel === "regions") {
          // Drive region list highlight
          setHighlightIdx(i => {
            const newI = Math.max(0, Math.min(i + dir, filteredRef.current.length - 1));
            return newI;
          });
        } else {
          // Drive setlist focus — includes soundcheck items for navigation
          const items = playbackItemsRef.current;
          const slItems = setlistItemsRef.current;
          const scId = focusedSCItemIdRef.current;
          const nid = focusedNestedItemIdRef.current;
          const fi = focusedIndexRef.current < 0 && !scId && !nid ? currentIndexRef.current : focusedIndexRef.current;

          function applyFocusEntry(entry) {
            if (!entry) return;
            if (entry.isSC) { setFocusedSCItemId(entry.id); setFocusedIndex(-1); setFocusedNestedItemId(null); }
            else if (entry.isNested) { setFocusedNestedItemId(entry.id); setFocusedIndex(-1); setFocusedSCItemId(null); }
            else { setFocusedSCItemId(null); setFocusedNestedItemId(null); setFocusedIndex(entry.pbIdx); }
          }

          const navList = [];
          for (const slItem of slItems) {
            if (slItem.isContainer) {
              const isCollapsed = slItem.collapsed ?? false;
              if (isCollapsed) {
                // Collapsed: one nav stop = first child
                const first = (slItem.children || [])[0];
                if (first) {
                  const pbIdx = items.findIndex(p => p.id === first.id);
                  if (pbIdx >= 0) navList.push({ id: first.id, pbIdx, isSC: false });
                }
              } else {
                // Expanded: every item at every depth is a nav stop
                const addAll = (children) => {
                  for (const child of children) {
                    const pbIdx = items.findIndex(p => p.id === child.id);
                    if (pbIdx >= 0) navList.push({ id: child.id, pbIdx, isSC: false });
                    else navList.push({ id: child.id, pbIdx: -1, isNested: true });
                    if ((child.children || []).length > 0) addAll(child.children);
                  }
                };
                addAll(slItem.children || []);
              }
            } else {
              const pbIdx = items.findIndex(p => p.id === slItem.id);
              if (pbIdx >= 0) navList.push({ id: slItem.id, pbIdx, isSC: false });
              for (const child of (slItem.children || [])) {
                const cPbIdx = items.findIndex(p => p.id === child.id);
                if (cPbIdx >= 0) navList.push({ id: child.id, pbIdx: cPbIdx, isSC: false });
                else navList.push({ id: child.id, pbIdx: -1, isNested: true });
              }
            }
          }

          if (navList.length === 0) return;
          const curId = (fi >= 0 ? items[fi]?.id : null) || scId || nid;
          let curNavPos = navList.findIndex(n =>
            n.isSC ? n.id === scId : n.isNested ? n.id === nid : n.pbIdx === fi && fi >= 0
          );
          if (curNavPos === -1 && curId) {
            const findHost = (id) => {
              for (const si of slItems) {
                if (!si.isContainer) continue;
                const check = (ch) => ch.some(c => c.id === id || ((c.children||[]).length > 0 && check(c.children)));
                if (check(si.children || [])) return si;
              }
              return null;
            };
            const host = findHost(curId);
            if (host) {
              const firstChild = (host.children || [])[0];
              if (firstChild) curNavPos = navList.findIndex(n => n.id === firstChild.id);
            }
          }
          const newNavPos = curNavPos === -1
            ? (dir > 0 ? 0 : navList.length - 1)
            : Math.max(0, Math.min(curNavPos + dir, navList.length - 1));
          applyFocusEntry(navList[newNavPos]);
        }
      } else if (e.key === "ArrowLeft" || e.key === "ArrowRight") {
        e.preventDefault();
        if (panel === "setlist") {
          const dir = e.key === "ArrowRight" ? 1 : -1;
          const items = playbackItemsRef.current;
          const slItems = setlistItemsRef.current;
          const scId = focusedSCItemIdRef.current;
          const nid = focusedNestedItemIdRef.current;
          const fi = focusedIndexRef.current < 0 && !scId && !nid ? currentIndexRef.current : focusedIndexRef.current;
          const curId = (fi >= 0 ? items[fi]?.id : null) || scId || nid;

          function applyFocus(entry) {
            if (!entry) return;
            if (entry.isSC) { setFocusedSCItemId(entry.id); setFocusedIndex(-1); setFocusedNestedItemId(null); }
            else if (entry.isNested) { setFocusedNestedItemId(entry.id); setFocusedIndex(-1); setFocusedSCItemId(null); }
            else { setFocusedSCItemId(null); setFocusedNestedItemId(null); setFocusedIndex(entry.pbIdx); }
          }

          if (mode === "stage") {
            // Stage collapsed: Left/Right cycles through ALL children of the focused container
            // Stage expanded: Left/Right = same as Up/Down (full depth flat navigation)
            const focusedContainerCollapsed = (() => {
              if (!curId) return false;
              for (const si of slItems) {
                if (!si.isContainer) continue;
                const check = (ch) => ch.some(c => c.id === curId || ((c.children||[]).length > 0 && check(c.children)));
                if (check(si.children || [])) return si.collapsed ?? false;
              }
              return false; // top-level item, not in a container
            })();

            if (focusedContainerCollapsed) {
              // Find the host container and cycle through ALL its children
              let hostContainer = null;
              for (const si of slItems) {
                if (!si.isContainer) continue;
                const check = (ch) => ch.some(c => c.id === curId || ((c.children||[]).length > 0 && check(c.children)));
                if (check(si.children || [])) { hostContainer = si; break; }
              }
              if (!hostContainer) return;
              const flat = [];
              const addAll = (children) => {
                for (const child of children) {
                  const pbIdx = items.findIndex(p => p.id === child.id);
                  if (pbIdx >= 0) flat.push({ id: child.id, pbIdx, isSC: false });
                  else flat.push({ id: child.id, pbIdx: -1, isNested: true });
                  if ((child.children || []).length > 0) addAll(child.children);
                }
              };
              addAll(hostContainer.children || []);
              if (flat.length === 0) return;
              const curIdx = flat.findIndex(f => f.id === curId);
              const newIdx = curIdx === -1
                ? (dir > 0 ? 0 : flat.length - 1)
                : ((curIdx + dir + flat.length) % flat.length); // wrap-around
              applyFocus(flat[newIdx]);
            } else {
              // Expanded (or top-level): same full-depth navigation as Up/Down
              const flat = [];
              for (const slItem of slItems) {
                if (slItem.isContainer) {
                  const addAll = (children) => {
                    for (const child of children) {
                      const pbIdx = items.findIndex(p => p.id === child.id);
                      if (pbIdx >= 0) flat.push({ id: child.id, pbIdx, isSC: false });
                      else flat.push({ id: child.id, pbIdx: -1, isNested: true });
                      if ((child.children || []).length > 0) addAll(child.children);
                    }
                  };
                  addAll(slItem.children || []);
                } else {
                  const pbIdx = items.findIndex(p => p.id === slItem.id);
                  if (pbIdx >= 0) flat.push({ id: slItem.id, pbIdx, isSC: false });
                  for (const child of (slItem.children || [])) {
                    const cPbIdx = items.findIndex(p => p.id === child.id);
                    if (cPbIdx >= 0) flat.push({ id: child.id, pbIdx: cPbIdx, isSC: false });
                    else flat.push({ id: child.id, pbIdx: -1, isNested: true });
                  }
                }
              }
              if (flat.length === 0) return;
              const curIdx = flat.findIndex(f => f.id === curId);
              const newIdx = curIdx === -1
                ? (dir > 0 ? 0 : flat.length - 1)
                : Math.max(0, Math.min(curIdx + dir, flat.length - 1));
              if (newIdx !== curIdx) applyFocus(flat[newIdx]);
            }
          } else {
            // Edit mode: global flat navigation (original behavior)
            const flat = [];
            for (const slItem of slItems) {
              if (slItem.isContainer) {
                const addChildren = (children) => {
                  for (const child of children) {
                    const pbIdx = items.findIndex(p => p.id === child.id);
                    if (pbIdx >= 0) flat.push({ id: child.id, pbIdx, isSC: false });
                    else flat.push({ id: child.id, pbIdx: -1, isNested: true });
                    if ((child.children || []).length > 0) addChildren(child.children);
                  }
                };
                addChildren(slItem.children || []);
              } else {
                const pbIdx = items.findIndex(p => p.id === slItem.id);
                if (pbIdx >= 0) flat.push({ id: slItem.id, pbIdx, isSC: false });
                for (const child of (slItem.children || [])) {
                  const cPbIdx = items.findIndex(p => p.id === child.id);
                  if (cPbIdx >= 0) flat.push({ id: child.id, pbIdx: cPbIdx, isSC: false });
                  else flat.push({ id: child.id, pbIdx: -1, isNested: true });
                }
              }
            }
            if (flat.length === 0) return;
            const curIdx = flat.findIndex(f => f.id === curId);
            const newIdx = curIdx === -1
              ? (dir > 0 ? 0 : flat.length - 1)
              : Math.max(0, Math.min(curIdx + dir, flat.length - 1));
            if (newIdx !== curIdx) applyFocus(flat[newIdx]);
          }
        }
      } else if (e.key === "Enter") {
        e.preventDefault();
        if (panel === "regions") {
          const r = filteredRef.current[highlightedIdxRef.current];
          if (r) {
            fetch(`${API}/play`, {
              method: "POST", headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ region_id: r.id, start: r.start, end: r.end }),
            }).catch(() => {});
          }
        } else {
          const scId = focusedSCItemIdRef.current;
          const nestedId = focusedNestedItemIdRef.current;
          if (nestedId) {
            // A choice (or a song inside a choice that is a section): play it from its folder
            const found = findNode(setlistItemsRef.current, nestedId);
            if (found) {
              const chain = [...found.ancestors, found.node];
              for (let k = chain.length - 2; k >= 0; k--) {
                if (!chain[k].isFolder) continue;
                const folder = chain[k], choiceIdx = (folder.children || []).findIndex(c => c.id === chain[k + 1].id);
                const choice = folder.children[choiceIdx];
                const sub = choice?.isContainer ? Math.max(0, sequence(choice).findIndex(sg => sg.id === found.node.id)) : 0;
                const pbIdx = playbackItemsRef.current.findIndex(p => p.id === folder.id);
                if (pbIdx >= 0 && choiceIdx >= 0) playItem(folder, pbIdx, choiceIdx, true, true, sub);
                break;
              }
            }
          } else {
            const items = playbackItemsRef.current;
            const fi = focusedIndexRef.current;
            if (fi >= 0 && fi < items.length) {
              const item = items[fi];
              // Detect if this item is acting as the nav proxy for a collapsed container.
              // When a container is collapsed, the nav stop is its first child. If that
              // first child is a PAC folder, we must NOT apply PAC folder logic — we
              // should play the item directly (its own region, e.g. "Loading").
              const isCollapsedContainerProxy = (() => {
                for (const slItem of setlistItemsRef.current) {
                  if (!slItem.isContainer) continue;
                  const isCollapsed = (slItem.collapsed ?? false) || stageCollapsedRef.current.has(slItem.id);
                  if (isCollapsed) {
                    const firstChild = (slItem.children || [])[0];
                    if (firstChild && firstChild.id === item.id) return true;
                  }
                }
                return false;
              })();
              // Enter always plays the item/header directly; number keys 1-9 select PAC children
              playItem(items[fi], fi);
            }
          }
        }
      } else if (e.key >= "1" && e.key <= "9") {
        const idx = Number(e.key) - 1; // 0-based
        const items = playbackItemsRef.current;
        const ci = currentIndexRef.current;
        if (ci >= 0 && ci < items.length) {
          const item = items[ci];
          const nest = nestedFolderOf(item, currentChildIndexRef.current, currentSubIndexRef.current);
          const choosing = nest && nest.keycommand ? nest : item.isFolder && item.keycommand ? item : null;
          if (choosing && tieRef.current.count && idx === (choosing.children || []).length) {
            e.preventDefault();       // the number after the last choice: the tie breaker
            const inner = choosing === nest;
            tieRef.current.play(item, ci, inner ? currentChildIndexRef.current : -1, inner ? currentSubIndexRef.current : 0);
          } else if (nest && nest.keycommand && nest.children && nest.children[idx]) {
            e.preventDefault();       // a folder inside the playing choice: this picks one of ITS choices
            playItem(item, ci, currentChildIndexRef.current, true, true, currentSubIndexRef.current, idx);
          } else if (item.isFolder && item.keycommand && item.children && item.children[idx]) {
            e.preventDefault();
            playItem(item, ci, idx); // immediately play that child
          }
        }
      } else if (e.key === " ") {
        e.preventDefault();
        stopPlayback();
      }
    }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [mode, showFileMenu, showProject, showConsole, showDrawer]);

  // ── Drag & drop ────────────────────────────────────────────────────────────
  // What is dragged: a node of the setlist, or a region of the list on the left ("region:ID"). Where it can land:
  // on another node (it takes that place), on a section's header or the strip under a section / folder's list (it goes
  // in there), or on the strip at the end of the setlist. Spots that aren't allowed (a section into itself, nesting
  // deeper than MAX_NEST, a folder into a folder) are skipped, so the drag falls back to plain reordering.
  function collide(args) {
    const items = setlistItemsRef.current;
    const id = String(args.active.id);
    const dragged = id.startsWith("region:") ? { id: "\0region" } : findNode(items, args.active.id)?.node;
    // With every section closed there is nothing to drop INTO: it can only go above or below something at the top level.
    const top = items.filter(x => x.isContainer && !x.disabled);
    const allShut = top.length > 0 && top.every(x => x.collapsed);
    if (id.startsWith("region:")) {
      const onTie = pointerWithin(args).find(hit => hit.id === "tiebreak");
      if (onTie) return [onTie];
    }
    const spots = pointerWithin(args).filter(hit => {
      const m = /^(into|hdr):(.*)$/.exec(String(hit.id));
      if (!m || !dragged) return false;
      if (allShut && m[2] !== "root") return false;
      if (m[2] !== "root" && !canNest(items, dragged, m[2])) return false;
      if (m[2] === "root" && !canNest(items, dragged, null)) return false;
      return !(m[1] === "hdr" && findNode(items, dragged.id)?.parent?.id === m[2]);
    });
    if (spots.length) return [spots[0]];
    return closestCenter({ ...args, droppableContainers: args.droppableContainers.filter(c => c.id !== "tiebreak" && !/^(into|hdr):/.test(String(c.id))) });
  }

  function onDragEnd({ active, over }) {
    setDragId(null);
    if (!over || active.id === over.id) return;
    if (String(active.id).startsWith("region:")) {
      const region = active.data.current?.region;
      if (!region) return;
      if (over.id === "tiebreak") { if (tie.project) saveTie([...tie.items, tieEntry(region)]); return; }
      const node = { ...region, id: uid(), region_id: region.id };
      mutateSetlist(items => {
        const spot = dropSpot(items, node, over.id);
        if (!spot) return items;
        pendingFocusIdRef.current = node.id;      // it becomes the selected song, like a region added with the + button
        return insertNode(items, spot[0], node, spot[1]);
      });
      return;
    }
    mutateSetlist(items => {
      const moved = moveNode(items, active.id, over.id);
      if (!moved) return items;
      const currentId = currentIndexRef.current >= 0 ? playbackItemsRef.current[currentIndexRef.current]?.id : null;
      if (currentId) setCurrentIndex(playOrder(moved).findIndex(i => i.id === currentId));
      return moved;
    });
  }

  // ── Setlist file management ─────────────────────────────────────────────────
  // Start From in the New Setlist dialog: "" is an empty setlist, else the one to copy (its name and project follow).
  function startFrom(draft, id) {
    const source = allSetlists.find(s => s.id === id);
    const name = source ? copyName(source.name, allSetlists) : draft.emptyName;
    return { ...draft, copyFrom: source ? id : "", name, rppPath: (source && source.rppPath) || draft.emptyRpp, error: "" };
  }

  async function newSetlist(copyFrom = "") {
    let defaultRpp = "";
    try {
      const d = await fetch(`${API}/current-project-path`).then(r => r.json());
      defaultRpp = d.path || "";
    } catch(e){}
    // Default name to the RPP filename, fall back to numbered setlist
    const defaultName = defaultRpp
      ? rppName(defaultRpp)
      : `Setlist ${allSetlists.length + 1}`;
    setNewSetlistDraft(startFrom({ emptyName: defaultName, emptyRpp: defaultRpp }, copyFrom));
    setShowNewSetlist(true);
    setShowFileMenu(false);
  }

  async function confirmNewSetlist() {
    if (!newSetlistDraft.name.trim()) {
      setNewSetlistDraft(d => ({ ...d, error: "Please enter a name." })); return;
    }
    if (!newSetlistDraft.rppPath.trim()) {
      setNewSetlistDraft(d => ({ ...d, error: "A Reaper project (.rpp) is required." })); return;
    }
    const source = allSetlists.find(s => s.id === newSetlistDraft.copyFrom);
    const sl = source ? copySetlist(source, newSetlistDraft.name.trim(), newSetlistDraft.rppPath.trim())
      : makeNewSetlist(newSetlistDraft.name.trim(), newSetlistDraft.rppPath.trim());
    const next = [...allSetlists, sl];
    setAllSetlists(next);
    saveAllSetlistsToDisk(next);
    setActiveId(sl.id);
    setCurrentIndex(-1);
    setFocusedIndex(-1);
    setShowNewSetlist(false);
    setNewSetlistDraft(null);
  }

  async function useCurrentForNewSetlist() {
    try {
      const d = await fetch(`${API}/current-project-path`).then(r => r.json());
      if (d.path) {
        const name = rppName(d.path);
        setNewSetlistDraft(dr => ({
          ...dr,
          rppPath: d.path,
          // Only overwrite name if user hasn't changed it from default
          name: (!dr.name || dr.name === `Setlist ${allSetlists.length + 1}`) ? name : dr.name,
          error: ""
        }));
      }
    } catch(e) { console.error(e); }
  }

  async function refreshSetlistsFromServer() {
    const lists = await loadAllSetlistsFromDisk();
    setAllSetlists(lists);
    // Stay on whatever setlist is currently open if it still exists; only
    // fall back to auto-selecting one if it was deleted from elsewhere.
    setActiveId(prev => (prev && lists.some(s => s.id === prev)) ? prev : (lists[0]?.id || null));
  }
  useEffect(() => { refreshSetlistsRef.current = refreshSetlistsFromServer; });

  async function loadSetlist(id) {
    const target = allSetlists.find(s => s.id === id);
    if (!target) return;
    setActiveId(id);
    setCurrentIndex(-1);
    setFocusedIndex(-1);
    setSelectFirstTick(t => t + 1);
    setShowFileMenu(false);
    // Update lastUsed timestamp for sort order
    const updated = allSetlists.map(s => s.id === id ? {...s, lastUsed: Date.now()} : s);
    setAllSetlists(updated);
    saveAllSetlistsToDisk(updated);
  }

  function saveCurrentSetlist() {
    saveAllSetlistsToDisk(allSetlists);
    setShowFileMenu(false);
  }

  // Transport ⌕: put `region` right after the selected song (or the playing one, or
  // at the end) and start it. Remembered, newest first, for the search's recent list.
  function chooseSong(region) {
    setShowSongSearch(false);
    setRecentSongs(prev => {
      const next = [region.name, ...prev.filter(n => n !== region.name)].slice(0, RECENT_SONGS_MAX);
      try { localStorage.setItem(RECENT_SONGS_KEY, JSON.stringify(next)); } catch (e) { /* storage blocked — still works this session */ }
      return next;
    });
    const pb = playbackItemsRef.current;
    const anchorItem = (focusedIndex >= 0 ? pb[focusedIndex] : null) || (currentIndex >= 0 ? pb[currentIndex] : null);
    const newItem = { ...region, id: uid(), region_id: region.id };
    const at = anchorItem ? pb.findIndex(p => p.id === anchorItem.id) + 1 : pb.length;
    mutateSetlist(items => insertAfterItem(items, anchorItem?.id, newItem));
    playItem(newItem, at);
  }

  // Clicking a region in the Regions panel adds it (the panel stays put, so several
  // can be added in a row); the row flashes a check for a moment.
  const [panelFlashId, setPanelFlashId] = useState(null);
  const panelFlashTimer = useRef(null);
  function addFromPanel(region) {
    addToSetlist(region);
    setPanelFlashId(region.id);
    clearTimeout(panelFlashTimer.current);
    panelFlashTimer.current = setTimeout(() => setPanelFlashId(null), 700);
  }

  function playRegion(r) {
    fetch(`${API}/play`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ region_id: r.id, start: r.start, end: r.end }),
    }).catch(() => {});
  }

  // The phone app's WebView swallows window.confirm()/prompt() (the call returns
  // false straight away), so confirmations are an in-app dialog instead.
  function askConfirm(opts) { setConfirmDlg(opts); }

  function deleteSetlist(id) {
    const sl = allSetlists.find(s => s.id === id);
    askConfirm({
      title: "DELETE SETLIST",
      message: `Delete "${sl?.name || "this setlist"}"? This can't be undone.`,
      confirmLabel: "DELETE",
      onConfirm: () => {
        const next = allSetlists.filter(s => s.id !== id);
        setAllSetlists(next);
        saveAllSetlistsToDisk(next);
        if (activeSetlistId === id) { setActiveId(next[0]?.id || null); setCurrentIndex(-1); }
      },
    });
  }

  // ── Settings ───────────────────────────────────────────────────────────────
  function relinkSetlist(id, path) {
    const next = allSetlists.map(s => s.id === id ? { ...s, rppPath: path } : s);
    setAllSetlists(next);
    saveAllSetlistsToDisk(next);
    setRelinkTarget(null);
  }

  function updateRpp(path) {
    const next = allSetlists.map(s => s.id === activeSetlistId ? { ...s, rppPath: path } : s);
    setAllSetlists(next);
    saveAllSetlistsToDisk(next);
  }

  async function openReaper(rppPath) {
    try {
      await fetch(`${API}/open-reaper`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ rpp_path: rppPath || null }),
      });
    } catch(e) { console.error(e); }
  }

  // ── Active drag item ───────────────────────────────────────────────────────
  const dragItem = !activeId ? null
    : String(activeId).startsWith("region:") ? regions.find(r => "region:" + r.id === activeId)
    : findNode(setlistItems, activeId)?.node || null;

  // ── Stage timing ───────────────────────────────────────────────────────────
  const isPickACover = (item) => !!(item && item.isFolder && item.keycommand);
  const stageTotalTime = playbackItems
    .filter(i => !i.infiniteLoop && !i._isSoundcheck)
    .reduce((sum, item) => sum + getEffectiveDuration(item), 0);
  const stageElapsed = playbackItems.slice(0, Math.max(0, currentIndex))
    .filter(i => !i.infiniteLoop && !i._isSoundcheck)
    .reduce((sum, item) => sum + getEffectiveDuration(item), 0)
    + (currentIndex >= 0 && playbackItems[currentIndex] && !playbackItems[currentIndex]._isSoundcheck
      ? (() => {
          const item = playbackItems[currentIndex];
          if (item.infiniteLoop || isPickACover(item)) {
            // Pick A Cover: use position within the active child's region
            if (isPickACover(item) && (item.children || []).length > 0) {
              const activeChild = targetOf(item, currentChildIndex >= 0 ? currentChildIndex : 0, currentSubIndex) || item;
              const cr = getLiveItem(activeChild);
              return Math.max(0, position - (cr?.start || 0));
            }
            const r = getLiveItem(item);
            return Math.max(0, position - (r.start||0));
          }
          const r = getLiveItem(item);
          return Math.max(0, Math.min(position - (r.start||0), (r.end||0) - (r.start||0)));
        })()
      : 0);

  // Load saved settings when setlist changes; collapse all stage containers by default
  useEffect(() => {
    if (activeSetlist) {
      setAutoAdvance(activeSetlist.autoAdvance ?? true);
      let last = "collapsed";
      try { last = localStorage.getItem(STAGE_COLLAPSE_KEY) || "collapsed"; } catch { /* private mode */ }
      setStageCollapsed(last === "expanded" ? new Set() : new Set(activeSetlist.items.filter(i => i.isContainer).map(i => i.id)));
    }
  }, [activeSetlistId]);

  function handleUpdateSetlistMidi(devices) {
    const next = allSetlists.map(s => s.id === activeSetlistId ? {...s, midiDevices: devices} : s);
    setAllSetlists(next); saveAllSetlistsToDisk(next);
  }

  function handleAutoAdvance(val) {
    setAutoAdvance(val);
    const next = allSetlists.map(s => s.id === activeSetlistId ? {...s, autoAdvance: val} : s);
    setAllSetlists(next); saveAllSetlistsToDisk(next);
  }
  // Derived: are all containers collapsed? (used for single-toggle button)
  const allContainersCollapsed = setlistItems.filter(i => i.isContainer).length > 0 &&
    setlistItems.filter(i => i.isContainer).every(i => i.collapsed);
  const allStageContainersCollapsed = setlistItems.filter(i => i.isContainer).length > 0 &&
    setlistItems.filter(i => i.isContainer).every(i => stageCollapsed.has(i.id));

  // ID-based focused/current tracking — avoids false matches when items share a region name
  const focusedItemId      = focusedIndex >= 0      ? playbackItems[focusedIndex]?.id      ?? null : null;
  const currentPlayingItemId = currentIndex >= 0    ? playbackItems[currentIndex]?.id      ?? null : null;

  // Master now-playing name for header timer
  const nowPlayingName = (() => {
    if (currentIndex >= 0 && playbackItems[currentIndex]) {
      const item = playbackItems[currentIndex];
      if (isPickACover(item) && currentChildIndex >= 0) {
        const child = (item.children || [])[currentChildIndex];
        return child ? (getLiveItem(child).name || child.name) : (item.name);
      }
      return getLiveItem(item).name || item.name;
    }
    return null;
  })();
  const stageRemaining = Math.max(0, stageTotalTime - stageElapsed);

  // Soundcheck item timing — shown in place of set timing when an SC item is playing
  const scLiveItem = (() => {
    if (currentIndex < 0) return null;
    const cur = playbackItems[currentIndex];
    if (!cur?._isSoundcheck) return null;
    return getLiveItem(cur);
  })();
  const scTotal   = scLiveItem ? Math.max(0, (scLiveItem.end || 0) - (scLiveItem.start || 0)) : 0;
  const scElapsed = scLiveItem ? Math.max(0, Math.min(position - (scLiveItem.start || 0), scTotal)) : 0;
  const scRemaining = Math.max(0, scTotal - scElapsed);

  // Where Next/Prev start from: the playing song, or — when stopped — the selected one.
  const navIndex = isPlaying ? currentIndex : (focusedIndex >= 0 ? focusedIndex : currentIndex);

  // A song just added from the region list becomes the selected song.
  useEffect(() => {
    const id = pendingFocusIdRef.current;
    if (!id) return;
    pendingFocusIdRef.current = null;
    const idx = playbackItems.findIndex(p => p.id === id);
    if (idx >= 0) { setFocusedIndex(idx); setFocusedNestedItemId(null); setFocusedSCItemId(null); }
  }, [playbackItems]);
  // Opened (or reconnected) in the middle of the show: once the setlist is here, show what the PC is playing.
  useEffect(() => {
    const m = lastPlaybackRef.current;
    if (!m || currentIndex >= 0) return;
    const idx = playbackItems.findIndex(p => p.id === m.item_id);
    if (idx < 0) return;
    setCurrentIndex(idx); setCurrentChildIndex(m.child_index ?? -1);
    setCurrentSubIndex(m.sub_index ?? 0); setCurrentSubChild(m.sub_choice ?? -1);
  }, [playbackItems]);
  // A setlist was chosen: its first song is selected.
  useEffect(() => {
    if (selectFirstTick === 0) return;
    const idx = playbackItems.findIndex(p => !p._isSoundcheck);
    if (idx >= 0) { setFocusedIndex(idx); setFocusedNestedItemId(null); setFocusedSCItemId(null); }
  }, [selectFirstTick]);

  // Selecting a song (anywhere) ends the section highlight.
  useEffect(() => {
    if (focusedIndex >= 0 || focusedNestedItemId || focusedSCItemId) setFocusedContainerId(null);
  }, [focusedIndex, focusedNestedItemId, focusedSCItemId]);

  // On the Android app, its overlay menu (reload / re-pair / fullscreen) sits where a chart's close button and the
  // Settings screen's close button are — hide it while either is up. No-op in a browser (no such bridge).
  useEffect(() => { window.GeniusAndroid?.setMenuVisible?.(!sheetFull && !ds.showSettings); }, [sheetFull, ds.showSettings]);

  // Back gesture closes the topmost overlay (registered in the order they open);
  // an admin in Edit mode goes back to Stage before anything leaves the app.
  useBackClose(isAdmin && mode === "edit", () => setMode("stage"));
  useBackClose(showFileMenu, () => setShowFileMenu(false));
  useBackClose(showProject, () => setShowProject(false));
  useBackClose(showConsole, () => setShowConsole(false));

  // Audience interaction (chat / emojis / photos over the video): admin devices get the controls, and a header
  // button once it's set up on the PC, lit while the show is open to the audience.
  const [showAudience, setShowAudience] = useState(false);
  const [audience, setAudience] = useState(null);
  const [voteItem, setVoteItem] = useState(null);   // the setlist item whose vote is being edited
  useBackClose(!!voteItem, () => setVoteItem(null));
  const editVote = isAdmin && audience?.configured ? setVoteItem : undefined;
  function saveVote(vote) {
    const id = voteItem.id;
    const set = list => (list || []).map(it => {
      const next = it.children ? { ...it, children: set(it.children) } : it;
      if (it.id !== id) return next;
      const { vote: _old, ...rest } = next;
      return vote ? { ...rest, vote } : rest;
    });
    mutateSetlist(set);
    setVoteItem(null);
  }
  useBackClose(showAudience, () => setShowAudience(false));
  useEffect(() => {
    if (!isAdmin) { setAudience(null); return undefined; }
    let stop = false;
    const read = () => fetch(`${API}/audience/status`).then(r => (r.ok ? r.json() : null))
      .then(d => { if (!stop && d) setAudience({ configured: d.configured, open: !!d.server?.open, waiting: d.waiting || 0, vote: voteLine(d.vote) }); }).catch(() => {});
    read();
    const t = setInterval(read, 5000);
    return () => { stop = true; clearInterval(t); };
  }, [isAdmin, showAudience]);
  useBackClose(showDrawer, () => setShowDrawer(false));
  useBackClose(showNewSetlist, () => setShowNewSetlist(false));
  useBackClose(showInstructions, () => setShowInstructions(false));
  useBackClose(showWelcome, () => setShowWelcome(false));
  useBackClose(showSongSearch, () => setShowSongSearch(false));
  useBackClose(!!replaceTarget, () => setReplaceTarget(null));
  useBackClose(!!announceTarget, () => setAnnounceTarget(null));
  useEffect(() => {
    if (!isAdmin || ds.showSettings) return;
    fetch(`${API}/announce/texts`).then(r => (r.ok ? r.json() : Promise.reject()))
      .then(d => { setAnnounceTexts(d.texts || {}); setAnnouncePrefix(d.prefix || ""); }).catch(() => {});
  }, [isAdmin, ds.showSettings]);
  useBackClose(!!confirmDlg, () => setConfirmDlg(null));

  // Preload every chart page (see sheetPageCache). Songs come in setlist order,
  // this device's preferred types first, so what's needed soonest lands first.
  // Re-runs whenever the chart list or the setlist changes; pages already held are skipped.
  const preloadRun = useRef(0);
  const sheetNames = [];
  (function walk(list) { for (const it of list || []) { sheetNames.push(it.name); walk(it.children); } })(setlistItems);
  const sheetOrderKey = sheetNames.join("\u0001");
  useEffect(() => {
    const run = ++preloadRun.current;
    const names = sheetNames;
    const prefTypes = loadSheetPrefs().types;
    const songRank = sh => {
      let best = Infinity;
      for (const rn of sh.region_names) { const i = names.indexOf(rn); if (i >= 0 && i < best) best = i; }
      return best;
    };
    const typeRank = sh => { const i = prefTypes.indexOf((sh.type || "").toLowerCase()); return i < 0 ? prefTypes.length : i; };
    const ordered = sheetsEnabled ? [...sheets].sort((a, b) => (songRank(a) - songRank(b)) || (typeRank(a) - typeRank(b))) : [];

    const wanted = new Set(), jobs = [];
    for (const sh of ordered) {
      for (let n = 0; n < sh.pages; n++) {
        const key = sheetPageKey(sh.file, sh.v, n);
        wanted.add(key);
        if (!sheetPageCache.has(key)) jobs.push({ sh, n, key });
      }
    }
    for (const [key, entry] of sheetPageCache) {       // charts that are gone or were edited
      if (!wanted.has(key)) { URL.revokeObjectURL(entry.url); sheetPageCache.delete(key); }
    }
    const total = wanted.size;
    let done = total - jobs.length, next = 0;
    setSheetPreload({ done, total });

    async function worker() {
      while (run === preloadRun.current && next < jobs.length) {
        const { sh, n } = jobs[next++];
        try { await loadSheetPage(sh, n); }
        catch (e) { /* offline or REAPER not connected — the viewer falls back to loading it live */ }
        done++;
        if (run === preloadRun.current) setSheetPreload({ done, total });
      }
    }
    worker(); worker();   // two at a time: the companion renders one page at a time anyway
  }, [sheets, sheetOrderKey, sheetsEnabled]);

  // ─────────────────────────────────────────────────────────────────────────
  // Render
  // ─────────────────────────────────────────────────────────────────────────
  // Launch Show: first row of the header next to the logo on a phone; with the other controls on
  // a wide screen (the left column there is only as wide as the logo and the setlist name).
  const reaperState = !wsConnected ? "offline" : !reaperConnected ? "warning" : "live";
  // ── The setlist tree (Edit view) ───────────────────────────────────────────
  // Sections hold songs, folders and more sections (up to MAX_NEST deep); a folder's choices are songs or sections.
  // `ctx` is set inside a choice that is a section: those songs play as part of that choice.
  const editing = mode === "edit";
  const dragging = !!activeId && editing;
  const openSongMenu = (item, e) => setSongMenu({ x: e.clientX, y: e.clientY, item });
  // the region list: right-click for the announcer text, which is also shown under each region (admin devices only)
  const openRegionMenu = isAdmin ? (region, e) => setSongMenu({ x: e.clientX, y: e.clientY, item: region, isRegion: true }) : undefined;
  const sayFor = isAdmin ? name => announcement(name, announceTexts, announcePrefix) : undefined;

  // How long a section runs, as written next to its name. A pick-a-song counts one song (even when its own region
  // loops while it waits); "+ ∞" says there is also a part that lasts as long as you let it.
  function sectionTime(section) {
    let t = 0, open = false;
    for (const song of playOrder(section.children)) {
      const chooser = song.isFolder && song.keycommand && (song.children || []).length > 0;
      if (song.infiniteLoop) open = true;
      if (chooser || !song.infiniteLoop) t += getEffectiveDuration(song);
    }
    return t > 0 ? `${fmt(t)}${open ? " + ∞" : ""}` : open ? "∞" : "";
  }

  // What the header of a collapsed section says: the song playing in it, else the selected one.
  function activeNameFor(section) {
    const flat = itemsOf(section);
    const playing = flat.find(c => c.id === currentPlayingItemId);
    if (playing) {
      if (playing.isFolder && playing.keycommand && currentChildIndex >= 0) {
        const leaf = (playing.children || [])[currentChildIndex];
        return getLiveItem(leaf || playing).name;
      }
      return getLiveItem(playing).name;
    }
    if (focusedNestedItemId) {
      for (const c of flat) {
        if (c.isFolder && c.keycommand) {
          const leaf = (c.children || []).find(l => l.id === focusedNestedItemId);
          if (leaf) return getLiveItem(leaf).name;
        }
      }
    }
    const focused = flat.find(c => c.id === focusedItemId || c.id === focusedSCItemId);
    return focused ? getLiveItem(focused).name : null;
  }

  function renderNodes(list, parent, ctx) {
    return list.map((node, i) => (node.isContainer ? renderSection(node, parent, i, ctx) : renderSong(node, parent, i, ctx)));
  }

  function renderSection(node, parent, idx, ctx) {
    const inside = itemsOf(node);
    const collapsed = !!node.collapsed || !!node.disabled;
    const folderPb = parent?.isFolder ? playbackItems.findIndex(p => p.id === parent.id) : -1;
    if (parent?.isFolder) ctx = { folder: parent, folderPb, choiceIdx: idx, choice: node };      // a choice that is a section
    const choicePlaying = !!(parent?.isFolder && folderPb >= 0 && folderPb === currentIndex && idx === currentChildIndex);
    const playingInside = inside.some(c => c.id === currentPlayingItemId && isPlaying) || (choicePlaying && isPlaying);
    const focusedInside = inside.some(c => c.id === focusedItemId || c.id === focusedSCItemId
      || (c.isFolder && (c.children || []).some(l => l.id === focusedNestedItemId)))
      || itemsOf({ children: sequence(node) }).some(c => c.id === focusedNestedItemId);
    const waiting = !currentTie && inside.some(c => c.isFolder && c.keycommand && c.id === currentPlayingItemId && isPlaying && currentChildIndex === -1);
    const block = (
      <SortableContainerBlock key={node.id} id={node.id} editMode={editing}
        className={[node.isSoundcheck ? "soundcheck" : "", playingInside ? "playing-collapsed" : "", focusedInside ? "container-focused" : "",
          node.disabled ? "disabled-container" : "", parent ? "nested-section" : "", choicePlaying ? "choice-playing" : ""].filter(Boolean).join(" ")}>
        {({ dragAttrs, dragListeners }) => (<>
          <ContainerHeader
            item={node} editMode={editing}
            onCollapse={toggleContainerCollapsed}
            onRename={renameItem}
            onRemove={id => mutateSetlist(items => removeNode(items, id))}
            onAddChild={id => { const r = filteredRef.current[highlightedIdxRef.current]; if (r) addToContainer(id, r); }}
            onAddSection={canAddSection(setlistItems, node.id) ? addSectionTo : undefined}
            onToggleSoundcheck={toggleContainerSoundcheck}
            onToggleDisabled={toggleContainerDisabled}
            activeChildName={node.collapsed ? activeNameFor(node) : null}
            hasPACWaiting={waiting}
            totalTime={sectionTime(node)}
            highlighted={node.id === focusedContainerId}
            onSelectFirst={() => {
              if (editing) {
                // Editing: the click highlights the SECTION — regions you add now go into it.
                setFocusedIndex(-1); setFocusedNestedItemId(null); setFocusedSCItemId(null);
                setFocusedContainerId(node.id);
                return;
              }
              if (node.isSoundcheck) {
                const first = inside[0];
                if (first) { setFocusedSCItemId(first.id); setFocusedIndex(-1); }
              } else {
                const first = inside.find(c => playbackItems.some(p => p.id === c.id));
                if (first) { const i = playbackItems.findIndex(p => p.id === first.id); if (i >= 0) setFocusedIndex(i); }
              }
            }}
            dragAttrs={dragAttrs} dragListeners={dragListeners}
          />
          {/* Collapsed: every child as a small chip */}
          {collapsed && !node.disabled && (node.children || []).length > 0 && (
            <div className="container-collapsed-chips">
              {(node.children || []).map(child => {
                if (child.isFolder && child.keycommand) {
                  return [
                    <span key={`${child.id}-lbl`} className={`container-pac-name${child.id === focusedItemId ? ' focused' : ''}`}>
                      {child.name}{child.infiniteLoop && <span className="chip-badge chip-badge-loop">∞</span>}<span className="chip-badge chip-badge-kc">⌨</span><span className="chip-badge vote-badge">VOTE</span>
                    </span>,
                    ...(child.children || []).map((leaf, li) => {
                      const lr = getLiveItem(leaf);
                      const isActive = child.id === currentPlayingItemId && li === currentChildIndex;
                      return <span key={leaf.id} className={`container-pac-chip${isActive ? ' active' : ''}${leaf.id === focusedNestedItemId ? ' focused' : ''}`}>{li + 1} {lr.name}{leaf.infiniteLoop && <span className="chip-badge chip-badge-loop">∞</span>}</span>;
                    }),
                  ];
                }
                if (child.isContainer) {
                  return <span key={child.id} className="container-track-chip chip-section">§ {child.name} · {itemsOf(child).length}</span>;
                }
                const live = getLiveItem(child);
                const isActive = child.id === currentPlayingItemId;
                const isFoc = child.id === focusedItemId || child.id === focusedSCItemId;
                return <span key={child.id} className={`container-track-chip${isActive ? ' active' : ''}${isFoc ? ' focused' : ''}`}>
                  {live.name}{child.infiniteLoop && <span className="chip-badge chip-badge-loop">∞</span>}{child.isFolder && !child.keycommand && <span className="chip-badge chip-badge-folder">⊞</span>}
                </span>;
              })}
            </div>
          )}
          {!collapsed && (
            <div className="container-children">
              <SortableContext items={(node.children || []).map(c => c.id)} strategy={verticalListSortingStrategy}>
                {renderNodes(node.children || [], node, ctx)}
              </SortableContext>
              <DropZone id={"into:" + node.id} label={`Drop here to add to ${node.name}`} dragging={dragging} />
            </div>
          )}
        </>)}
      </SortableContainerBlock>
    );
    // a choice that is a section carries the number that picks it
    return parent?.isFolder
      ? <div key={node.id} className="keycommand-child-wrap choice-section">{parent.keycommand && <span className="kc-badge">{idx + 1}</span>}{block}</div>
      : block;
  }

  function renderSong(node, parent, idx, ctx) {
    const pbIdx = playbackItems.findIndex(p => p.id === node.id);
    const inChoice = !!ctx;                                         // a song of a choice that is a section
    const sub = inChoice ? Math.max(0, sequence(ctx.choice).findIndex(sg => sg.id === node.id)) : 0;
    const row = (
      <SetlistRow item={getLiveItem(node)} index={pbIdx} displayIndex={parent ? idx + 1 : undefined}
        isCurrent={inChoice ? ctx.folderPb >= 0 && ctx.folderPb === currentIndex && ctx.choiceIdx === currentChildIndex && sub === currentSubIndex && currentSubChild === -1
          : pbIdx >= 0 && pbIdx === currentIndex}
        isPlaying={isPlaying}
        isFocused={inChoice ? node.id === focusedNestedItemId : pbIdx >= 0 && pbIdx === focusedIndex}
        editMode={editing}
        position={position}
        onPlay={inChoice ? () => ctx.folderPb >= 0 && playItem(ctx.folder, ctx.folderPb, ctx.choiceIdx, true, true, sub) : playItem}
        onPause={pausePlayback}
        onRemove={() => removeFromSetlist(node.id)}
        onFocus={() => {
          if (inChoice) { setFocusedNestedItemId(node.id); setFocusedIndex(-1); setFocusedSCItemId(null); }
          else if (pbIdx >= 0) setFocusedIndex(pbIdx);
        }}
        onToggleLoop={id => toggleItemFlag(id, 'infiniteLoop')}
        onToggleFolder={id => toggleItemFlag(id, 'isFolder')}
        onToggleCollapsed={toggleFolderCollapsed}
        onToggleKeycommand={toggleKeycommand}
        onEditVote={editVote}
        onReplace={openSongMenu}
        say={editing && sayFor ? sayFor(getLiveItem(node).name) : undefined}
      />
    );
    return (
      <div key={node.id} className={parent ? "container-child-wrap" : undefined} data-sli={!inChoice && pbIdx >= 0 ? pbIdx : undefined}>
        {row}
        {node.isFolder && !node.collapsed && (
          <div className={"folder-children" + (parent ? " container-folder-children" : "")}>
            <SortableContext items={(node.children || []).map(c => c.id)} strategy={verticalListSortingStrategy}>
              {(node.children || []).map((child, ci) => (child.isContainer
                ? renderSection(child, node, ci, ctx)
                : (
                  <SortableLeafItem key={child.id} id={child.id} disabled={!editing}>
                    {(dragAttrs, dragListeners) => (
                      <div className="keycommand-child-wrap">
                        {node.keycommand && <span className="kc-badge">{ci + 1}</span>}
                        <ChildRow
                          child={getLiveItem(child)}
                          parentIdx={pbIdx}
                          childIdx={ci}
                          isSelected={(node.selectedChildIdx ?? 0) === ci}
                          isCurrent={inChoice
                            ? ctx.folderPb >= 0 && ctx.folderPb === currentIndex && ctx.choiceIdx === currentChildIndex && sub === currentSubIndex && ci === currentSubChild
                            : pbIdx >= 0 && pbIdx === currentIndex && ci === currentChildIndex}
                          isPlaying={isPlaying}
                          editMode={editing}
                          position={position}
                          dragAttrs={dragAttrs}
                          dragListeners={dragListeners}
                          onEditVote={editVote}
                          onSelect={() => setSelectedChild(node.id, ci)}
                          onRemove={() => removeChildFromFolder(node.id, child.id)}
                          onPlay={() => (inChoice ? ctx.folderPb >= 0 && playItem(ctx.folder, ctx.folderPb, ctx.choiceIdx, true, true, sub, ci) : playItem(node, pbIdx, ci))}
                          onPause={pausePlayback}
                          onReplace={openSongMenu}
                          say={editing && sayFor ? sayFor(getLiveItem(child).name) : undefined}
                        />
                      </div>
                    )}
                  </SortableLeafItem>
                )))}
            </SortableContext>
            {editing && (
              <div className="folder-add-row">
                <button className="folder-add-child-btn" onClick={() => addChildToFolder(node.id)}>+ Add highlighted region as child</button>
                {canAddSection(setlistItems, node.id) && (
                  <button className="folder-add-child-btn" onClick={() => addSectionTo(node.id)}>+ Section as a choice</button>
                )}
              </div>
            )}
            <DropZone id={"into:" + node.id} label={`Drop here to add to ${node.name}`} dragging={dragging} />
          </div>
        )}
      </div>
    );
  }

  const reaperLabel = !wsConnected ? "OFFLINE" : !reaperConnected ? "REAPER NOT CONNECTED" : "REAPER CONNECTED";
  const launchButton = isAdmin && (
    <button className="hdr-btn hdr-launch" onClick={launchShow}
      disabled={!canControl || !activeSetlist || playbackItems.length === 0}
      title={canControl ? "Launch Show — go to Stage view and play from the top" : "This device is view-only"}>
      LAUNCH SHOW
    </button>
  );

  return (
    <div className={`app mode-${mode}${narrow ? " narrow" : ""}${window.GeniusAndroid ? " android" : ""}${sheetFull ? " sheet-full" : ""}`}>
      {link === "lost" && (
        <div className="link-lost" role="alert">
          <div className="link-lost-card">
            <div className="link-lost-title">⚠ DISCONNECTED</div>
            <div className="link-lost-sub">No link to the PC · reconnecting… The set keeps running on the PC.</div>
          </div>
        </div>
      )}
      {link === "back" && <div className="link-back" role="status">✓ Reconnected</div>}

      {/* ── Header ── */}
      <header className="app-header">
        <div className="header-left">
          {isAdmin && <button className="hdr-btn" onClick={() => setShowFileMenu(true)} title="Setlists">☰</button>}
          <div className="logo">
            <span className="logo-gem">◈</span>
            <span className="logo-g">GENIUS</span>
            <span className="logo-s">SETLIST</span>
          </div>
          {isAdmin && activeSetlist && (
            <div className="active-setlist-name">{activeSetlist.name}</div>
          )}
          {narrow && launchButton}
        </div>

        {/* Everything past the logo is admin-only chrome — a non-admin
            device is always in Stage view anyway, so there's nothing here
            for it to do. REAPER connection status lives in its own banner
            in Stage view now, not a header badge. */}
        {isAdmin && (
        <div className="header-right">
          {!narrow && launchButton}
          {audience?.configured && (
            <button className={`hdr-btn hdr-aud${audience.open ? " live" : ""}`} onClick={() => setShowAudience(true)}
              title={audience.open ? "Audience show is OPEN" : "Audience screen"}>
              💬{audience.waiting > 0 && <span className="aud-badge">{audience.waiting}</span>}
            </button>
          )}
          <button className="hdr-btn" onClick={() => openReaper(activeSetlist?.rppPath)} title="Launch Reaper">
            <span className="reaper-ico">▣</span>
          </button>
          <div className="mode-toggle">
            <button className={`mode-btn${mode==="edit" ? " on" : ""}`} onClick={() => setMode("edit")}>EDIT</button>
            <button className={`mode-btn${mode==="stage" ? " on" : ""}`} onClick={() => setMode("stage")}>STAGE</button>
          </div>
          {activeSetlist && (
            <button className="hdr-btn" onClick={() => setShowProject(true)} title="Project settings">⚙</button>
          )}
          <button className="hdr-btn" onClick={() => setShowConsole(true)} title="Console / Diagnostics">⌨</button>
        </div>
        )}
      </header>

      {/* ── MIDI devices (admin only). The project/RPP tab bar that used to share this row is gone. ── */}
      {isAdmin && activeSetlist?.midiDevices?.length > 0 && (
        <div className="project-tabs">
          <MidiDeviceBar devices={activeSetlist.midiDevices} availableDevices={midiDevices} />
        </div>
      )}

      {/* ── Main ── */}
      {mode === "edit" && <div className="edit-shell"><main className="app-main">
        <DndContext sensors={sensors} collisionDetection={collide}
          onDragStart={e => setDragId(e.active.id)} onDragEnd={onDragEnd} onDragCancel={() => setDragId(null)}>

        {/* ── Regions panel ── */}
        {!narrow && (
          <section className="panel regions-panel" data-active={focusPanel==="regions"} onMouseDown={() => setFocusPanel("regions")}>
            <div className="panel-hdr">
              <div className="panel-hdr-left">
                <h2>REGIONS <span className="rcount">{filtered.length}/{regions.length}</span></h2>
              </div>
              <div className="panel-hdr-right">
                <div className="sort-btns">
                  <button className={`sort-btn${regionSort === "default" ? " on" : ""}`} onClick={() => { setRegionSort("default"); localStorage.setItem("regionSort","default"); }} title="Default order">·</button>
                  <button className={`sort-btn${regionSort === "name" ? " on" : ""}`} onClick={() => { setRegionSort("name"); localStorage.setItem("regionSort","name"); }} title="Sort by name">A</button>
                  <button className={`sort-btn${regionSort === "id" ? " on" : ""}`} onClick={() => { setRegionSort("id"); localStorage.setItem("regionSort","id"); }} title="Sort by ID asc">#↑</button>
                  <button className={`sort-btn${regionSort === "id-desc" ? " on" : ""}`} onClick={() => { setRegionSort("id-desc"); localStorage.setItem("regionSort","id-desc"); }} title="Sort by ID desc (newest first)">#↓</button>
                </div>
              </div>
            </div>

            <div className="search-bar">
              <span className="search-icon">⌕</span>
              <input ref={searchRef} className="search-input" value={search}
                onChange={e => setSearch(e.target.value)} onKeyDown={handleSearchKey}
                placeholder="Search regions…" spellCheck={false} />
              {search && <button className="search-clear" onClick={() => setSearch("")}>✕</button>}
            </div>

            {loadingRegions
              ? <div className="loading"><div className="spinner"/><span>Loading…</span></div>
              : regions.length > 0 && filtered.length === 0
              ? <div className="empty-state"><span>No match for "{search}"</span></div>
              : regions.length > 0
              ? (
                <div className="region-list" ref={regionListRef}>
                  {filtered.map((r, i) => (
                    <div key={r.id} data-idx={i}>
                      <DraggableRegionRow key={r.id} region={r} highlighted={i === highlightedIdx} added={r.id === panelFlashId}
                        onClick={() => { setHighlightIdx(i); addFromPanel(r); }} onAdd={addFromPanel}
                        onPlay={playRegion}
                        say={sayFor?.(r.name)} onMenu={openRegionMenu}
                      />
                    </div>
                  ))}
                </div>
              )
              : !reaperConnected
              ? <div className="empty-state regions-disconnected">
                  <span className="empty-ico">⬡</span>
                  <span>Reaper not connected</span>
                  <small>Open Reaper and run the bridge script,<br/>then regions will appear here automatically.</small>
                  <small className="hint-settings">Open Console (⌨) for setup steps.</small>
                </div>
              : <div className="empty-state">
                  <span className="empty-ico pulse">○</span>
                  <span>No regions in project</span>
                  <small>Add regions in Reaper — this list updates automatically.</small>
                </div>
            }
            <div className="search-hint">↑↓ navigate · Enter add · Esc clear</div>
          </section>
        )}

        {/* ── Setlist panel ── */}
        <section className="panel setlist-panel" data-active={focusPanel==="setlist"} onMouseDown={() => setFocusPanel("setlist")}>
          <div className="panel-hdr">
            <div className="panel-hdr-left">
              {narrow && mode === "edit" && (
                <button className="hdr-btn sm" onClick={() => setShowDrawer(true)} title="Browse regions">⊞ REGIONS</button>
              )}
              <h2>SETLIST</h2>
              {mode === "edit" && (
                <button className="hdr-btn sm" onClick={createContainer} title="Add section container">+ Section</button>
              )}
              {setlistItems.some(i => i.isContainer) && (
                <button className="hdr-btn sm"
                  onClick={allContainersCollapsed ? expandAllContainers : collapseAllContainers}
                  title={allContainersCollapsed ? "Expand all sections" : "Collapse all sections"}>
                  {allContainersCollapsed ? "▼ All" : "▶ All"}
                </button>
              )}
            </div>
            <div className="panel-hdr-right">
              {mode === "edit" && setlistItems.length > 0 && (
                <button className="clear-btn" onClick={() => askConfirm({
                  title: "CLEAR SETLIST",
                  message: "Remove every song from this setlist?",
                  confirmLabel: "CLEAR",
                  onConfirm: () => { mutateSetlist(() => []); setCurrentIndex(-1); stopPlayback(); },
                })}>CLEAR</button>
              )}
              {mode === "stage" && (
                <span className="stage-badge">STAGE MODE</span>
              )}
            </div>
          </div>

          {!activeSetlist ? (
            <div className="empty-state full-center">
              <span className="big-icon">◈</span>
              <span>No setlist selected</span>
              <small>Open ☰ to create or load a setlist</small>
              <button className="cta-btn" onClick={() => setShowFileMenu(true)}>OPEN SETLISTS</button>
            </div>
          ) : setlistItems.length === 0 ? (
            <div className="empty-state full-center">
              {mode === "edit"
                ? <><span className="big-arrow">←</span><span>Add regions from the left panel</span><small>Search · click + or press Enter</small></>
                : <><span>Setlist is empty</span><small>Switch to Edit mode to add regions</small></>
              }
            </div>
          ) : (
            <>
              <SortableContext items={setlistItems.filter(i => !i.disabled).map(i => i.id)} strategy={verticalListSortingStrategy}>
                <div className="sl-list" role="listbox" ref={slListRef}>
                  {renderNodes(setlistItems.filter(i => !i.disabled), null, null)}
                  <DropZone id="into:root" label="Drop here to put it at the end of the setlist" dragging={dragging} />
                </div>
              </SortableContext>
              {mode === "edit" && setlistItems.some(i => i.disabled) && (
                <div className="disabled-section">
                  <div className="disabled-section-hdr" onClick={() => setDisabledSectionCollapsed(c => !c)}>
                    <span className="disabled-section-arrow">{disabledSectionCollapsed ? "▶" : "▼"}</span>
                    <span>Disabled</span>
                    <span className="disabled-section-count">{setlistItems.filter(i => i.disabled).length}</span>
                  </div>
                  {!disabledSectionCollapsed && <div className="disabled-items-scroll">
                  {setlistItems.filter(i => i.disabled).map(item => (
                    <div key={item.id} className="container-block disabled-container" style={{margin:'2px 0'}}>
                      <ContainerHeader
                        item={item}
                        editMode={true}
                        onCollapse={() => {}}
                        onRename={renameItem}
                        onRemove={id => mutateSetlist(items => removeNode(items, id))}
                        onAddChild={() => {}}
                        onToggleSoundcheck={toggleContainerSoundcheck}
                        onToggleDisabled={toggleContainerDisabled}
                        onSelectFirst={() => {}}
                        activeChildName={null}
                        hasPACWaiting={false}
                        totalTime={null}
                        dragAttrs={{}}
                        dragListeners={{}}
                      />
                    </div>
                  ))}</div>}
                </div>
              )}
              <DragOverlay>
                {dragItem && (
                  <div className="sl-row drag-ghost">
                    <div className="sl-color" style={{ background: dragItem.color }} />
                    <span className="sl-name">{dragItem.name}</span>
                  </div>
                )}
              </DragOverlay>
            </>
          )}
          {mode === "edit" && isAdmin && activeSetlist && (
            <TieBreakerPanel items={tie.items} regions={regions} project={tie.project} dragging={dragging} onChange={saveTie} />
          )}
        </section>
        </DndContext>
      </main>
      </div>}

      {/* ── Stage view ── */}
      {/* Stage mode always uses the phone-style view — same look on every
          connected device, admin or not, regardless of screen width. The
          old desktop 3-column layout (song list + big clock + VU sidebar)
          is retired; MobileStageView is now the only Stage view. */}
      {mode === "stage" && (
        <MobileStageView
          activeSetlist={activeSetlist} setlistItems={setlistItems} playbackItems={playbackItems}
          currentIndex={currentIndex} currentChildIndex={currentChildIndex} currentSubIndex={currentSubIndex} currentSubChild={currentSubChild}
          focusedIndex={focusedIndex} focusedSCItemId={focusedSCItemId} focusedNestedItemId={focusedNestedItemId}
          isPlaying={isPlaying} position={position} stageElapsed={stageElapsed} stageTotalTime={stageTotalTime}
          stageCollapsed={stageCollapsed} toggleStageCollapsed={toggleStageCollapsed} getLiveItem={getLiveItem}
          onCollapseAll={collapseAllStage} onExpandAll={expandAllStage}
          setFocusedIndex={setFocusedIndex} setFocusedSCItemId={setFocusedSCItemId} setFocusedNestedItemId={setFocusedNestedItemId}
          playItem={playItem} directId={directId} sectionTime={sectionTime}
          canControl={canControl}
          tieNames={tieNames} tieLoops={tieLoops} currentTie={currentTie} onTieBreak={playTieBreak}
          onPlayPause={handleTransportPlayPause} onStop={stopPlayback} onNext={() => stepSong(1)} onPrev={() => stepSong(-1)}
          reaperConnected={reaperConnected} wsConnected={wsConnected} sheets={sheets}
          sheetPreload={sheetPreload}
          bridgeOutdated={bridgeOutdated}
          settings={ds}
          onSheetViewerChange={setSheetFull}
          companionVersion={companionVersion}
          vote={audience?.vote}
        />
      )}

      {/* ── Transport bar ── */}
      <footer className="transport-bar">
        <div className="t-left">
          {currentIndex >= 0 && activeSetlist ? (
            <div className="now-playing">
              <span className="np-dot" style={{ background: playbackItems[currentIndex]?.color, boxShadow: `0 0 7px ${playbackItems[currentIndex]?.color}` }} />
              <div>
                <div className="np-lbl">
                  NOW PLAYING
                  {playbackItems[currentIndex]?.isFolder && playbackItems[currentIndex]?.keycommand && (
                    <span className="np-pac-badge">PICK A COVER</span>
                  )}
                </div>
                <div className="np-name">{playbackItems[currentIndex]?.name}</div>
                {currentTie && <div className="np-pac-child">⚖ Tie breaker: {currentTie.name}</div>}
                {playbackItems[currentIndex]?.isFolder && playbackItems[currentIndex]?.keycommand && currentChildIndex >= 0 && (() => {
                  const activeChild = playbackItems[currentIndex].children?.[currentChildIndex];
                  if (!activeChild) return null;
                  const cr = getLiveItem(activeChild);
                  return <div className="np-pac-child">Playing: {currentChildIndex + 1} {cr.name}</div>;
                })()}
                {(() => {
                  const nextItem = currentIndex >= 0 ? playbackItems[currentIndex + 1] : null;
                  if (!nextItem) return null;
                  const nextParent = setlistItems.find(si => si.isContainer && (si.children||[]).some(c => c.id === nextItem.id));
                  return (
                    <div className="np-next">
                      <span className="np-next-lbl">NEXT</span>
                      {nextParent && <span className="np-next-container">{nextParent.name} ·</span>}
                      <span className="np-next-name">{nextItem.name}</span>
                    </div>
                  );
                })()}
              </div>
              <span className="np-idx">{currentIndex+1}/{playbackItems.length}</span>
            </div>
          ) : (
            <div className="np-ready">READY</div>
          )}
        </div>

        {/* Three cells of a grid with equal outer columns: [Search, Prev] [PLAY] [Next]. Play is the
            middle cell, so it sits at the exact center of the bar; Search is at the far left. Where
            there is no Search button (not an admin) an empty slot of the same size keeps it that way. */}
        <div className="t-controls">
          <div className="t-center t-grp-l">
            {isAdmin && canControl && activeSetlist
              ? <button className="t-btn t-search" onClick={() => setShowSongSearch(true)} title="Find a song"><IconSearch /></button>
              : <span className="t-ph" aria-hidden="true" />}
            <button className="t-btn" onClick={() => stepSong(-1)} disabled={!canControl || (!(currentTie && isPlaying) && navIndex <= 0)} title="Prev"><IconPrev /></button>
          </div>
          <div className="t-center t-mid">
            {(() => {
              const selIsPlaying = selectionIsPlaying();
              return (
                <button className={`t-btn t-play${selIsPlaying ? " on" : ""}`}
                  onClick={handleTransportPlayPause}
                  disabled={!canControl || !activeSetlist || playbackItems.length === 0}
                  title={canControl ? (selIsPlaying ? "Pause" : "Play") : "This device is view-only"}>
                  {selIsPlaying ? <IconPause /> : <IconPlay />}
                </button>
              );
            })()}
          </div>
          <div className="t-center t-grp-r">
            <button className="t-btn" onClick={() => stepSong(1)} disabled={!canControl || (!(currentTie && isPlaying) && navIndex >= playbackItems.length-1)} title="Next"><IconNext /></button>
          </div>
        </div>

        <div className="t-right">
          <span className="t-count">{playbackItems.length} ITEMS</span>
          {playbackItems.length > 0 && (
            <span className="t-total">{fmt(playbackItems.filter(i => !i.infiniteLoop).reduce((a,i) => a+getEffectiveDuration(i), 0))} TOTAL</span>
          )}
        </div>
      </footer>

      {/* ── Status area, below the transport — the same in Stage and Edit mode ── */}
      <div className={`mstage-reaper-status mstage-reaper-${reaperState}`}>
        <span className="mstage-reaper-dot" />
        {reaperLabel}
        {reaperState === "live" && bridgeOutdated && (
          <span className="mstage-bridge-note">Restart genius_bridge.lua in REAPER to update it</span>
        )}
      </div>
      {/* So whoever's running the show can glance at a phone and know which one it is — matches the name shown
          in the tray's device list. */}
      <div className="mstage-identity">
        <span className="mstage-identity-text">
          Connected as {getDeviceLabel()}{!canControl && <span className="mstage-view-only"> · VIEW ONLY</span>}
          {companionVersion && ` · companion v${companionVersion}`}
          {ds.sheetPrefs.enabled && sheetPreload.total > 0 && (sheetPreload.done < sheetPreload.total
            ? ` · loading sheets ${sheetPreload.done}/${sheetPreload.total}` : " · sheets ready")}
        </span>
        <button className="mstage-settings-btn" onClick={() => ds.setShowSettings(true)} title="Settings">⚙</button>
      </div>
      <DeviceSettings ds={ds} canControl={canControl} isAdmin={isAdmin} onAudience={isAdmin ? () => setShowAudience(true) : undefined}
        setlistName={activeSetlist?.name || ""} buildEmail={() => buildSetlistEmail(activeSetlist?.name || "Setlist", setlistItems, getLiveItem)} />
      {voteItem && (
        <VoteEditor item={voteItem} songNames={[...new Set(regions.map(r => r.name))]}
          onSave={saveVote} onRemove={() => saveVote(null)} onClose={() => setVoteItem(null)} />
      )}
      {showAudience && isAdmin && (
        <div className="aud-overlay">
          <div className="aud-bar">
            <span>AUDIENCE</span>
            <button className="fm-close" onClick={() => setShowAudience(false)} aria-label="Close">✕</button>
          </div>
          {/* served by the companion (audience_ui/panel.html); it uses this device's pairing */}
          <iframe title="Audience controls" src="/audience-panel" />
        </div>
      )}

      {/* ── Overlays ── */}
      {showFileMenu && (
        <FileMenu setlists={allSetlists} activeId={activeSetlistId}
          onNew={newSetlist} onDuplicate={newSetlist} onLoad={loadSetlist}
          onRename={(id, name) => {
            const next = allSetlists.map(s => s.id === id ? {...s, name} : s);
            setAllSetlists(next); saveAllSetlistsToDisk(next);
          }}
          onDelete={deleteSetlist}
          onRelink={sl => { setRelinkTarget(sl); setShowFileMenu(false); }}
          onClose={() => setShowFileMenu(false)} />
      )}

      {showProject && activeSetlist && isAdmin && (
        <ProjectDrawer setlist={activeSetlist}
          onUpdateRpp={updateRpp}
          onClose={() => setShowProject(false)}
          autoAdvance={autoAdvance} onAutoAdvance={handleAutoAdvance}
          availableMidi={midiDevices}
          onUpdateMidiDevices={handleUpdateSetlistMidi} />
      )}

      {showConsole && (
        <ConsoleDrawer onClose={() => setShowConsole(false)}
          onHelp={() => { setShowConsole(false); fetchInstructions(); }} />
      )}

      {showDrawer && (
        <RegionsDrawer regions={regions} loading={loadingRegions}
          search={search} setSearch={setSearch}
          highlightedIdx={highlightedIdx} setHighlightedIdx={setHighlightIdx}
          onAdd={addToSetlist} onPlay={playRegion} sayFor={sayFor} onMenu={openRegionMenu}
          reaperConnected={reaperConnected}
          onClose={() => setShowDrawer(false)}
          listRef={regionListRef} onKeyDown={handleSearchKey} />
      )}

      {showSongSearch && (
        <SongSearch regions={regions} recentNames={recentSongs}
          onChoose={chooseSong} onClose={() => setShowSongSearch(false)} />
      )}

      {songMenu && (
        <div className="ctx-backdrop" onClick={() => setSongMenu(null)} onContextMenu={e => { e.preventDefault(); setSongMenu(null); }}>
          <div className="ctx-menu" style={{ left: Math.min(songMenu.x, window.innerWidth - 230), top: Math.min(songMenu.y, window.innerHeight - 100) }}
            onClick={e => e.stopPropagation()}>
            <div className="ctx-title">{songMenu.item.name}</div>
            {!songMenu.isRegion && <button className="ctx-item" onClick={() => { setReplaceTarget(songMenu.item); setSongMenu(null); }}>Replace region…</button>}
            <button className="ctx-item" onClick={() => { setAnnounceTarget(songMenu.item); setSongMenu(null); }}>
              Announcer text…{(() => { const e = announceTexts[annKey(getLiveItem(songMenu.item).name)]; return e ? (e.silent ? " (silent)" : " ✓") : ""; })()}
            </button>
          </div>
        </div>
      )}
      {announceTarget && (() => {
        const nm = getLiveItem(announceTarget).name || announceTarget.name;
        return <AnnounceEditor name={nm} entry={announceTexts[annKey(nm)]} prefix={announcePrefix} onSaved={setAnnounceTexts} onClose={() => setAnnounceTarget(null)} />;
      })()}
      {replaceTarget && (
        <SongSearch regions={regions} recentNames={[]} all title="REPLACE REGION"
          hint={`Pick the region that replaces "${replaceTarget.name}". Its loop, key command, vote and choices stay as they are.`}
          onChoose={r => { replaceRegion(replaceTarget.id, r); setReplaceTarget(null); }}
          onClose={() => setReplaceTarget(null)} />
      )}

      {confirmDlg && (
        <div className="overlay confirm-overlay" onClick={() => setConfirmDlg(null)}>
          <div className="confirm-dlg" role="alertdialog" onClick={e => e.stopPropagation()}>
            <div className="confirm-title">{confirmDlg.title}</div>
            <div className="confirm-msg">{confirmDlg.message}</div>
            <div className="confirm-actions">
              <button className="modal-cancel" autoFocus onClick={() => setConfirmDlg(null)}>{confirmDlg.onConfirm ? "CANCEL" : "OK"}</button>
              {confirmDlg.onConfirm && (
                <button className="modal-confirm danger"
                  onClick={() => { const fn = confirmDlg.onConfirm; setConfirmDlg(null); fn(); }}>
                  {confirmDlg.confirmLabel || "OK"}
                </button>
              )}
            </div>
          </div>
        </div>
      )}

      {/* ── New Setlist Modal ── */}
      {relinkTarget && <RelinkModal setlist={relinkTarget} onSave={relinkSetlist} onClose={() => setRelinkTarget(null)} />}

      {showNewSetlist && newSetlistDraft && (
        <div className="overlay" onClick={() => setShowNewSetlist(false)}>
          <div className="new-sl-modal" onClick={e => e.stopPropagation()}>
            <div className="modal-hdr">
              <span>{newSetlistDraft.copyFrom ? "DUPLICATE SETLIST" : "NEW SETLIST"}</span>
              <button className="fm-close" onClick={() => setShowNewSetlist(false)}>✕</button>
            </div>
            <div className="modal-body">
              {allSetlists.length > 0 && (<>
                <label className="modal-label">START FROM</label>
                <select className="sd-select" aria-label="Start from" value={newSetlistDraft.copyFrom}
                  onChange={e => setNewSetlistDraft(d => startFrom(d, e.target.value))}>
                  <option value="">An empty setlist</option>
                  {allSetlists.map(s => <option key={s.id} value={s.id}>A copy of {s.name}</option>)}
                </select>
              </>)}
              <label className="modal-label">SETLIST NAME</label>
              <input
                autoFocus
                className="modal-input"
                maxLength={100}
                value={newSetlistDraft.name}
                onChange={e => setNewSetlistDraft(d => ({ ...d, name: e.target.value, error: "" }))}
                onKeyDown={e => e.key === "Enter" && confirmNewSetlist()}
                placeholder="e.g. Friday Night Show"
              />

              <label className="modal-label">REAPER PROJECT <span className="required">*required</span></label>
              <div className="modal-rpp-row">
                <input
                  className="modal-input rpp"
                  value={newSetlistDraft.rppPath}
                  onChange={e => setNewSetlistDraft(d => ({ ...d, rppPath: e.target.value, error: "" }))}
                  placeholder="C:\path\to\project.rpp"
                  spellCheck={false}
                />
              </div>
              <div className="modal-rpp-btns">
                <button className="modal-rpp-btn" onClick={useCurrentForNewSetlist}>⟳ USE CURRENT</button>
              </div>
              {newSetlistDraft.error && (
                <div className="modal-error">{newSetlistDraft.error}</div>
              )}
            </div>
            <div className="modal-footer">
              <button className="modal-cancel" onClick={() => setShowNewSetlist(false)}>CANCEL</button>
              <button className="modal-confirm" onClick={confirmNewSetlist}>{newSetlistDraft.copyFrom ? "DUPLICATE SETLIST" : "CREATE SETLIST"}</button>
            </div>
          </div>
        </div>
      )}

      {/* ── Device naming gate — blocks everything until this device has a name ── */}
      {!HAS_DEVICE_LABEL && <DeviceNameGate />}

      {/* ── Welcome / First-Run Modal ── */}
      {showWelcome && (
        <div className="overlay welcome-overlay">
          <div className="welcome-modal" onClick={e => e.stopPropagation()}>
            <div className="welcome-header">
              <span className="logo-gem">◈</span>
              <span className="welcome-title">WELCOME TO GENIUS SETLIST</span>
            </div>
            <div className="welcome-body">
              <p className="welcome-subtitle">Before you can use the app, complete these one-time setup steps:</p>
              <div className="welcome-steps">
                <div className="welcome-step">
                  <span className="welcome-num">1</span>
                  <div>Open the <strong>Console</strong> <span className="welcome-key">⌨</span> and click <span className="welcome-key">↺ REFRESH</span> to run diagnostics.</div>
                </div>
                <div className="welcome-step">
                  <span className="welcome-num">2</span>
                  <div>Click <span className="welcome-key">⬇ INSTALL BRIDGE SCRIPT</span> in the Console to copy <code>genius_bridge.lua</code> into your Reaper Scripts folder.</div>
                </div>
                <div className="welcome-step">
                  <span className="welcome-num">3</span>
                  <div>In Reaper: <code>Actions → Load ReaScript → genius_bridge.lua → Run</code></div>
                </div>
                <div className="welcome-step">
                  <span className="welcome-num">4</span>
                  <div><strong>Recommended:</strong> In Reaper: <code>Actions → Add to startup actions</code> so the bridge auto-starts with Reaper.</div>
                </div>
                <div className="welcome-step">
                  <span className="welcome-num">5</span>
                  <div>Click <span className="welcome-key">☰</span> → <span className="welcome-key">NEW SETLIST</span> to create your first setlist and link it to a <code>.rpp</code> project.</div>
                </div>
              </div>
              <p className="welcome-note">Regions must exist in your Reaper project — use <code>Insert → Region from time selection</code> to create them.</p>
            </div>
            <div className="welcome-footer">
              <button className="welcome-help-btn" onClick={() => { setShowWelcome(false); fetchInstructions(); }}>VIEW FULL INSTRUCTIONS</button>
              <button className="welcome-start-btn" onClick={() => setShowWelcome(false)}>GOT IT — LET'S GO</button>
            </div>
          </div>
        </div>
      )}

      {/* ── Instructions Modal ── */}
      {showInstructions && (
        <div className="overlay" onClick={() => setShowInstructions(false)}>
          <div className="instructions-modal" onClick={e => e.stopPropagation()}>
            <div className="drawer-hdr">
              <span>SETUP GUIDE</span>
              <button className="fm-close" onClick={() => setShowInstructions(false)}>✕</button>
            </div>
            <pre className="instructions-body">{instructionsText}</pre>
          </div>
        </div>
      )}
    </div>
  );
}
