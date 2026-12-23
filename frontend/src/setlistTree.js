// The setlist is a tree. Its nodes are
//   a song        { id, name, region_id, start, end, ... }
//   a folder      { isFolder: true, children: [...] }   the choices of a "pick a cover" (key command) folder
//   a section     { isContainer: true, children: [...] } songs in order; can hold songs, folders and more sections
// A section may also be one of a folder's choices: picking it plays its songs one after the other.
// Sections / folders nest at most MAX_NEST deep (a song may sit inside the last one).

export const MAX_NEST = 5;

export const isBranch = n => !!(n && (n.isContainer || n.isFolder));

// The node with this id: { node, parent, list, index, ancestors } (ancestors from the top down), or null.
export function findNode(items, id, ancestors = []) {
  const list = items || [];
  for (let index = 0; index < list.length; index++) {
    const node = list[index];
    if (node.id === id) return { node, parent: ancestors[ancestors.length - 1] || null, list, index, ancestors };
    if (node.children && node.children.length) {
      const found = findNode(node.children, id, [...ancestors, node]);
      if (found) return found;
    }
  }
  return null;
}

export function updateNode(items, id, fn) {
  return (items || []).map(n => {
    if (n.id === id) return fn(n);
    return n.children && n.children.length ? { ...n, children: updateNode(n.children, id, fn) } : n;
  });
}

export function removeNode(items, id) {
  return (items || []).filter(n => n.id !== id)
    .map(n => (n.children && n.children.length ? { ...n, children: removeNode(n.children, id) } : n));
}

// `node` goes into the children of `parentId` (null: the top level) at `index` (default: the end).
export function insertNode(items, parentId, node, index) {
  const put = list => {
    const at = index === undefined || index === null || index > list.length ? list.length : Math.max(0, index);
    return [...list.slice(0, at), node, ...list.slice(at)];
  };
  if (parentId === null || parentId === undefined) return put(items || []);
  return updateNode(items, parentId, n => ({ ...n, children: put(n.children || []) }));
}

// Inserts `node` right after the node `targetId` (in whatever list it is in), or at the very end.
export function insertAfter(items, targetId, node) {
  const found = findNode(items, targetId);
  if (!found) return [...(items || []), node];
  return insertNode(items, found.parent ? found.parent.id : null, node, found.index + 1);
}

export function isInside(node, id) {
  return !!node && (node.children || []).some(c => c.id === id || isInside(c, id));
}

// Is `node` (or anything in it) a folder that holds a section?
export function folderHoldsSection(node) {
  if (!node) return false;
  const kids = node.children || [];
  if (node.isFolder && kids.some(c => c.isContainer)) return true;
  return kids.some(folderHoldsSection);
}

// How many levels of sections / folders a node is (a song: 0; an empty section: 1; a section holding a section: 2...).
export function branchDepth(node) {
  if (!isBranch(node)) return 0;
  let deepest = 0;
  for (const c of node.children || []) deepest = Math.max(deepest, branchDepth(c));
  return 1 + deepest;
}

// How many sections / folders `node` sits in.
export function nestLevel(items, id) {
  const found = findNode(items, id);
  return found ? found.ancestors.length : 0;
}

// May `node` be put into the branch `parentId` (null: the top level)?
export function canNest(items, node, parentId) {
  if (parentId === null || parentId === undefined) return branchDepth(node) <= MAX_NEST;
  const parent = findNode(items, parentId);
  if (!parent || !isBranch(parent.node)) return false;
  if (node.id === parentId || isInside(node, parentId)) return false;     // not into itself
  if (parent.node.isFolder && node.isFolder) return false;                 // a folder's choices are songs or sections
  // A folder inside another folder's choice (its sub-choices) offers songs only: no sections in it.
  const inFolder = [...parent.ancestors, parent.node].some(a => a.isFolder);
  if (parent.node.isFolder && parent.ancestors.some(a => a.isFolder) && node.isContainer) return false;
  if (inFolder && folderHoldsSection(node)) return false;
  return parent.ancestors.length + 1 + branchDepth(node) <= MAX_NEST;      // sections / folders nest at most MAX_NEST deep
}

// Can a new section go inside the branch `parentId`?
export function canAddSection(items, parentId) {
  return canNest(items, { id: "\0new", isContainer: true, children: [] }, parentId);
}

// The songs and folders that play, in order. Sections open up (switched-off ones are left out); the songs of a
// soundcheck section are tagged. A folder's choices are not part of the order.
export function playOrder(items, soundcheck = false) {
  const out = [];
  for (const n of items || []) {
    if (n.isContainer) {
      if (!n.disabled) out.push(...playOrder(n.children, soundcheck || !!n.isSoundcheck));
    } else out.push(soundcheck ? { ...n, _isSoundcheck: true } : n);
  }
  return out;
}

// What a section plays, one after the other (a section used as a folder's choice).
export function sequence(node) {
  if (!node) return [];
  if (!node.isContainer) return [node];
  const out = [];
  for (const c of node.children || []) if (!(c.isContainer && c.disabled)) out.push(...sequence(c));
  return out;
}

// The whole seconds a song adds to the set. Each song is cut to whole seconds first, as its row shows it, so the
// rows, the section headers and the set total add up exactly.
//  - A pick-a-cover counts its longest choice (not its waiting region), so the set time is the most it can run.
//    The tie breaker is extra and not counted.
//  - Any other folder plays its own region and then its choice.
//  - A looping region lasts as long as you let it, so it counts nothing.
export function songTime(item, getLiveItem) {
  const own = () => { if (item.infiniteLoop) return 0; const r = getLiveItem(item); return Math.max(0, Math.floor((r.end || 0) - (r.start || 0))) || 0; };
  const choices = (item.isFolder && item.children) || [];
  if (!choices.length || (item.infiniteLoop && !item.keycommand)) return own();
  const length = choice => sequence(choice).reduce((sum, song) => sum + songTime(song, getLiveItem), 0);
  if (item.keycommand) return Math.max(...choices.map(length));
  return own() + length(choices[Math.min(item.selectedChildIdx ?? 0, choices.length - 1)]);
}

// The set's length: everything that plays in order. A soundcheck is not part of the set.
export function setTime(songs, getLiveItem) {
  return songs.filter(s => !s._isSoundcheck).reduce((sum, song) => sum + songTime(song, getLiveItem), 0);
}

// The song that is playing: `item` itself, or its choice number `childIdx` (and, when that choice is a section,
// the song number `subIdx` of it).
export function targetOf(item, childIdx, subIdx = 0, subChild = -1) {
  if (!item || childIdx === undefined || childIdx < 0) return item;
  const choice = (item.children || [])[childIdx];
  if (!choice) return item;
  if (!choice.isContainer) return choice;
  const songs = sequence(choice);
  const at = songs[Math.min(Math.max(0, subIdx || 0), songs.length - 1)] || null;
  // a folder inside the choice has choices of its own (sub-choices): the one picked, or the folder itself (waiting)
  if (at && at.isFolder && subChild >= 0) return (at.children || [])[subChild] || at;
  return at;
}

// Every song and folder in a section, at any depth (not the folders' choices).
export function itemsOf(container) {
  const out = [];
  for (const c of (container && container.children) || []) {
    if (c.isContainer) out.push(...itemsOf(c));
    else out.push(c);
  }
  return out;
}

// Every section anywhere in the list.
export function sections(items) {
  const out = [];
  for (const n of items || []) {
    if (n.isContainer) { out.push(n, ...sections(n.children)); }
    else if (n.isFolder) out.push(...sections(n.children));
  }
  return out;
}

export function mapSections(items, fn) {
  return (items || []).map(n => {
    const kids = n.children && n.children.length ? mapSections(n.children, fn) : n.children;
    const next = kids === n.children ? n : { ...n, children: kids };
    return next.isContainer ? fn(next) : next;
  });
}

// Moves the node `activeId` to where it was dropped. `overId` is another node (it takes that node's place), or
// "into:ID" / "hdr:ID" (the end of that section's or folder's list; "into:root": the end of the setlist).
// Returns the new list, or null when that isn't allowed.
export function moveNode(items, activeId, overId) {
  const from = findNode(items, activeId);
  if (!from || activeId === overId) return null;
  const parsed = /^(into|hdr):(.*)$/.exec(String(overId));
  let parentId, index;
  if (parsed) {
    const target = parsed[2];
    if (target === "root") { parentId = null; } else {
      const t = findNode(items, target);
      if (!t || !isBranch(t.node)) return null;
      parentId = target;
    }
    if (parsed[1] === "hdr" && from.parent && from.parent.id === parentId) return null;   // already in there
    index = undefined;
  } else {
    const over = findNode(items, overId);
    if (!over) return null;
    parentId = over.parent ? over.parent.id : null;
    index = over.index;
  }
  if (parentId !== null && !canNest(items, from.node, parentId)) return null;
  if (parentId === null && !canNest(items, from.node, null)) return null;
  const sameList = (from.parent ? from.parent.id : null) === (parentId === undefined ? null : parentId);
  if (sameList && index !== undefined) {
    // reorder within the list: the node takes the place of the one it was dropped on
    const list = from.list.slice();
    const [moved] = list.splice(from.index, 1);
    list.splice(index, 0, moved);
    return replaceList(items, parentId, list);
  }
  const without = removeNode(items, activeId);
  const placed = findNode(without, overId);
  const at = parsed ? undefined : (placed ? placed.index : undefined);
  return insertNode(without, parentId, from.node, at);
}

function replaceList(items, parentId, list) {
  if (parentId === null || parentId === undefined) return list;
  return updateNode(items, parentId, n => ({ ...n, children: list }));
}

// A new node (a region added by dragging) dropped on `overId`: [parentId, index], or null when not allowed.
export function dropSpot(items, node, overId) {
  const parsed = /^(into|hdr):(.*)$/.exec(String(overId));
  let parentId, index;
  if (parsed) {
    if (parsed[2] === "root") parentId = null;
    else {
      const t = findNode(items, parsed[2]);
      if (!t || !isBranch(t.node)) return null;
      parentId = parsed[2];
    }
  } else {
    const over = findNode(items, overId);
    if (!over) return null;
    parentId = over.parent ? over.parent.id : null;
    index = over.index;
  }
  if (!canNest(items, node, parentId)) return null;
  return [parentId, index];
}

// ── regions ──────────────────────────────────────────────────────────────────
const regionName = v => String(v || "").split(/\s+/).filter(Boolean).join(" ").toLowerCase();

// The region a setlist entry stands for, however REAPER's regions have been moved or reordered since: by the
// region's own identity (GUID, then REAPER's region number), never by where it sits in the list. Same rules as
// find_region() in companion/sequencer.py.
export function findRegion(item, regions) {
  if (!item || !regions || !regions.length) return null;
  const has = v => v !== undefined && v !== null && v !== "";
  if (has(item.guid)) {
    const hit = regions.find(r => r.guid === item.guid);
    if (hit) return hit;
  }
  const name = regionName(item.name);
  if (has(item.rid)) {
    const hit = regions.find(r => r.rid === item.rid && regionName(r.name) === name);
    if (hit) return hit;
  }
  const named = name ? regions.filter(r => regionName(r.name) === name) : [];
  if (named.length) {
    const same = named.find(r => r.id === item.region_id);
    if (same) return same;
    if (!has(item.start)) return named[0];
    return named.reduce((a, b) => (Math.abs(b.start - item.start) < Math.abs(a.start - item.start) ? b : a));
  }
  // renamed: the number still says which it is (unless a GUID said otherwise: numbers of deleted regions get reused)
  if (has(item.rid) && !(has(item.guid) && regions.some(r => r.guid))) {
    const hit = regions.find(r => r.rid === item.rid);
    if (hit) return hit;
  }
  return regions.find(r => r.id === item.region_id) || null;
}

// The entry brought up to date with its region (unchanged when the region isn't in this project).
export function withRegion(item, r) {
  if (!r) return item;
  return {
    ...item, start: r.start, end: r.end, name: r.name, color: r.color, region_id: r.id,
    ...(r.rid !== undefined ? { rid: r.rid } : {}), ...(r.guid ? { guid: r.guid } : {}),
  };
}

// Every song and folder (at any depth) brought up to date with the project's regions.
export function syncRegions(items, regions) {
  return (items || []).map(n => {
    const node = n.isContainer ? n : withRegion(n, findRegion(n, regions));
    return n.children ? { ...node, children: syncRegions(n.children, regions) } : node;
  });
}
