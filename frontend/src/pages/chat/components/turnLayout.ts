import type { ChatMessage } from "@/types/chat";
import { timelineChanges, recordTimelineChanges } from "@/stores/messageReplacements";
import { historyRowPages } from "@/stores/historyRowPages";
import { findMessageAnchorIndex } from "@/stores/messageNavigation";
import { groupRecoveryMessages, type RecoveryDisplayGroup } from "@/stores/taskRecovery";
import { visibleCompactionRow, visibilityDependsOnRun } from "./activity/compactionPresentation";

interface TurnGroup {
  id: string;
  // Positions in the source array stay valid across a witnessed row replacement.
  visible: number[];
  count: number;
  cacheKey: object;
  hasMergedRows: boolean;
  latest: number;
  continuation?: RecoveryDisplayGroup;
}

function indexTimeline(input: ChatMessage[], activeRunId?: string, previous?: Map<string, TurnGroup>) {
  const identities = new Set<string>();
  for (const row of input) visitIdentities(row, key => identities.add(key));
  const positions: number[] = [];
  const continuations = new Map<number, (row: ChatMessage) => ChatMessage>();
  const combined = new Map<string, RecoveryDisplayGroup>();
  const grouped = groupRecoveryMessages(input, combined, { positions, continuations });
  const direct = new Set<number>();
  const merged = new Map<number, WeakMap<ChatMessage, ChatMessage>>();
  const visible: number[] = [];
  const groups = new Map<string, TurnGroup>();
  const turnAt = new Map<number, TurnGroup>();
  const keys: string[] = [];
  let latestUser = -1;
  const sensitive = new Set<string>();
  for (const [position, row] of grouped.entries()) {
    const index = positions[position];
    if (input[index] === row) direct.add(index);
    else merged.set(index, new WeakMap([[input[index], row]]));
    const shown = visibleCompactionRow(row, activeRunId);
    const dependsOn = visibilityDependsOnRun(row);
    if (dependsOn) sensitive.add(dependsOn);
    if (shown) {
      if (row.role === "user") latestUser = visible.length;
      visible.push(index);
      keys.push(row.id);
    }
    if (row.role !== "assistant") continue;
    const run = row.messageSource ? undefined : row.runId;
    const continuation = run ? combined.get(run) : undefined;
    const id = run ? `run:${continuation?.firstRunId ?? run}` : `message:${row.id}`;
    let group = groups.get(id);
    if (!group) {
      group = { id, visible: [], count: 0, cacheKey: {}, hasMergedRows: false, latest: index };
      groups.set(id, group);
    }
    if (shown) { group.visible.push(index); group.count++; }
    group.hasMergedRows ||= input[index] !== row;
    group.latest = index;
    group.continuation = continuation;
    turnAt.set(index, group);
  }
  if (previous) for (const [id, group] of groups) {
    const old = previous.get(id);
    if (!old || old.hasMergedRows || group.hasMergedRows || old.latest !== group.latest || old.continuation?.firstRunId !== group.continuation?.firstRunId
      || old.continuation?.priorSeconds !== group.continuation?.priorSeconds || old.count !== group.count
      || group.visible.some((position, i) => position !== old.visible[i])) continue;
    groups.set(id, old);
    for (const i of group.visible) turnAt.set(i, old);
  }
  const only = groups.size === 1 && !merged.size && visible.length === input.length
    ? groups.values().next().value : undefined;
  return { identities, sensitive, groups, direct, merged, continuations, visible, turnAt, latestUser, keys, only, count: visible.length,
    // Stable across content-only updates, so virtual measurements keep their keys.
    getItemKey: (index: number) => keys[index] ?? index };
}

type Shape = ReturnType<typeof indexTimeline>;

function samePosition(shape: Shape, a: ChatMessage, b: ChatMessage, index: number, active?: string) {
  // A changed contributor of a merged continuation can affect timing and blocks at its seam.
  if ((!shape.direct.has(index) && !shape.merged.has(index)) || !sameOwner(a, b)) return false;
  const before = effectiveRow(shape, index, a), after = effectiveRow(shape, index, b);
  return visibilityDependsOnRun(before) === visibilityDependsOnRun(after)
    && Boolean(visibleCompactionRow(before, active)) === Boolean(visibleCompactionRow(after, active));
}

function sameOwner(a: ChatMessage, b: ChatMessage) {
  return a.id === b.id && a.role === b.role && a.runId === b.runId && a.sourceRunId === b.sourceRunId
    && Boolean(a.messageSource) === Boolean(b.messageSource);
}

function effectiveRow(shape: Shape, index: number, raw: ChatMessage) {
  const versions = shape.merged.get(index);
  if (!versions) return raw;
  let row = versions.get(raw);
  if (!row) {
    row = shape.continuations.get(index)!(raw);
    versions.set(raw, row);
  }
  return row;
}

// A chunk never splits occurrences of the same run, direct source or row ID.
function visitIdentities(row: ChatMessage, visit: (key: string) => void) {
  if (row.role !== "assistant") return;
  if (!row.runId || row.messageSource) visit(`message:${row.id}`);
  if (row.runId) visit(`run:${row.runId}`);
  if (row.sourceRunId) visit(`run:${row.sourceRunId}`);
}

// Keep normal appends on a small trailing chunk. A long turn stays together so
// interjections, late tool results and timing share exactly the same owner.
const CHUNK_ROWS = 64;
function splitChunks(rows: ChatMessage[]) {
  if (rows.length <= CHUNK_ROWS) return [rows];
  const last = new Map<string, number>();
  rows.forEach((row, index) => visitIdentities(row, key => last.set(key, index)));
  const chunks: ChatMessage[][] = [];
  let start = 0, through = 0;
  rows.forEach((row, index) => {
    visitIdentities(row, key => { through = Math.max(through, last.get(key)!); });
    if (index >= through && index - start + 1 >= CHUNK_ROWS && index + 1 < rows.length) {
      chunks.push(rows.slice(start, index + 1));
      start = index + 1;
    }
  });
  chunks.push(start ? rows.slice(start) : rows);
  return chunks;
}

function chunkWithRows(shape: Shape, input: ChatMessage[], active?: string) {
  const count = shape.count;
  const factAt = (index: number) => effectiveRow(shape, index, input[index]);
  const rowAt = (index: number) => visibleCompactionRow(factAt(index), active)!;
  return {
    input, active, shape, factAt, rowAt,
    length: count,
    at: (i: number) => rowAt(shape.visible[i]),

  };
}
export type TurnChunk = ReturnType<typeof chunkWithRows>;

// Long single-run turns can span many interjections. Extend append-only index
// arrays while each published view keeps its own immutable counts and last facts.
function extendTurn(previous: TurnChunk, added: ChatMessage[], rows: ChatMessage[], active?: string) {
  const old = previous.shape, group = old.only;
  if (!group || previous.length < CHUNK_ROWS || old.visible.length !== previous.length
    || group.visible.length !== group.count || group.continuation) return;
  const run = previous.factAt(group.latest).runId;
  if (!run || group.id !== `run:${run}` || !added.every(row => row.role === "user" || (
    row.runId === run && !row.sourceRunId && !row.messageSource && visibleCompactionRow(row, active) === row
  ))) return;

  const next = { ...group };
  let latestUser = old.latestUser;
  for (const [delta, row] of added.entries()) {
    const index = previous.input.length + delta;
    old.direct.add(index);
    old.visible.push(index);
    old.keys.push(row.id);
    if (row.role === "user") latestUser = index;
    else {
      next.visible.push(index);
      next.count++;
      next.latest = index;
      old.turnAt.set(index, next);
    }
  }
  return chunkWithRows({ ...old, count: rows.length, latestUser, only: next, groups: new Map([[next.id, next]]) }, rows, active);
}

function pageAt(starts: number[], index: number) {
  let first = 0, last = starts.length;
  while (first + 1 < last) {
    const middle = (first + last) >>> 1;
    if (starts[middle] <= index) first = middle;
    else last = middle;
  }
  return first;
}

function pagePositions(chunks: TurnChunk[]) {
  const starts: number[] = [], rawStarts: number[] = [];
  let length = 0, rawLength = 0, latestUser = -1;
  for (const chunk of chunks) {
    starts.push(length);
    rawStarts.push(rawLength);
    if (chunk.shape.latestUser >= 0) latestUser = length + chunk.shape.latestUser;
    length += chunk.length;
    rawLength += chunk.input.length;
  }
  const shapes = chunks.map(chunk => chunk.shape);
  const sensitive = new Set(shapes.flatMap(shape => [...shape.sensitive]));
  const positions = new Map(shapes.map((shape, i) => [shape, i]));
  return { starts, rawStarts, length, latestUser, positions, sensitive, getItemKey: (index: number) => {
    const page = pageAt(starts, index);
    return shapes[page].getItemKey(index - starts[page]);
  } };
}

export function createTimelineLayout() {
  const historic = new WeakMap<ChatMessage[], TurnChunk[]>();
  let prior: { input: ChatMessage[]; chunks: TurnChunk[]; active?: string; shape: ReturnType<typeof pagePositions> } | undefined;
  const owners = new Map<string, Shape>();
  const anchors = new WeakMap<ReturnType<typeof pagePositions>, { input: WeakRef<ChatMessage[]>; id: string; index: number }>();
  function build(rows: ChatMessage[], active?: string, previous?: TurnChunk) {
    return splitChunks(rows).map((part, i) =>
      chunkWithRows(indexTimeline(part, active, i === 0 ? previous?.shape.groups : undefined), part, active));
  }
  return (input: ChatMessage[], active?: string) => {
    let chunks: TurnChunk[] | undefined;
    let shape: ReturnType<typeof pagePositions> | undefined;
    const pages = historyRowPages(input);
    if (pages?.length) {
      chunks = pages.flatMap(page => {
        const cached = historic.get(page);
        if (cached && cached[0].active === active) return cached;
        const next = build(page, active);
        historic.set(page, next);
        return next;
      });
    } else if (prior && (prior.active === active || (!prior.shape.sensitive.has(prior.active ?? "") && !prior.shape.sensitive.has(active ?? "")))) {
      const changed = timelineChanges(prior.input, input);
      if (changed) {
        chunks = prior.chunks;
        shape = prior.shape;
        const byPart = new Map<number, number[]>();
        for (const index of changed) {
          const part = pageAt(prior.shape.rawStarts, index), local = index - prior.shape.rawStarts[part];
          if (!sameOwner(prior.chunks[part].input[local], input[index])) { chunks = undefined; break; }
          const locals = byPart.get(part);
          if (locals) locals.push(local);
          else byPart.set(part, [local]);
        }
        if (!chunks) shape = undefined;
        else if (byPart.size) {
          chunks = chunks.slice();
          for (const [part, locals] of byPart) {
            const start = prior.shape.rawStarts[part], previous = prior.chunks[part];
            const rows = start === 0 && previous.input.length === input.length ? input
              : recordTimelineChanges(previous.input, input.slice(start, start + previous.input.length), locals);
            if (locals.every(i => samePosition(previous.shape, previous.input[i], rows[i], i, active))) {
              chunks[part] = chunkWithRows(previous.shape, rows, active);
            } else {
              // A late result in the predecessor of a merged continuation can change its display row.
              chunks[part] = chunkWithRows(indexTimeline(rows, active, previous.shape.groups), rows, active);
              shape = undefined;
            }
          }
        }
        if (chunks && input.length > prior.input.length) {
          let start = chunks.at(-1)!.input.length < CHUNK_ROWS ? chunks.length - 1 : chunks.length;
          for (let i = prior.input.length; i < input.length; i++) {
            visitIdentities(input[i], key => {
              const owner = owners.get(key);
              if (owner) start = Math.min(start, prior!.shape.positions.get(owner)!);
            });
          }
          const previous = chunks[start];
          const added = input.slice(prior.input.length);
          const source = start === 0 ? input : input.slice(prior.shape.rawStarts[start] ?? prior.input.length);
          const lastChunk = start === chunks.length - 1 && previous;
          if (lastChunk && source !== input) recordTimelineChanges(previous.input, source, []);
          const growth = lastChunk ? extendTurn(previous, added, source, active) : undefined;
          const tail = growth ? [growth] : build(source, active, previous);
          chunks = chunks.slice(0, start).concat(tail);
          shape = undefined;
        }
      }
    }
    if (!chunks) chunks = build(input, active);
    if (!shape) {
      shape = pagePositions(chunks);
      if (prior) for (const old of prior.shape.positions.keys()) {
        if (!shape.positions.has(old)) for (const key of old.identities) owners.delete(key);
      }
      for (const current of shape.positions.keys()) {
        if (!prior?.shape.positions.has(current)) for (const key of current.identities) owners.set(key, current);
      }
    }
    prior = { input, active, chunks, shape };
    const layout = shape;
    const displayed = chunks;
    const locate = (i: number) => {
      const part = pageAt(layout.starts, i);
      return { chunk: displayed[part], index: i - layout.starts[part] };
    };
    const at = (i: number) => {
      const { chunk, index } = locate(i);
      return chunk.at(index);
    };
    const find = (matches: (row: ChatMessage) => boolean) => {
      for (let i = 0; i < layout.length; i++) if (matches(at(i))) return i;
      return -1;
    };
    function findAnchor(id: string) {
      const hit = anchors.get(layout);
      const before = hit?.id === id ? hit.input.deref() : undefined;
      const changed = before && timelineChanges(before, input);
      const matches = (row: ChatMessage) => findMessageAnchorIndex([row], id) === 0;
      let index = hit?.index ?? -1;
      if (!changed || (index >= 0 && !matches(at(index)))) index = find(matches);
      else for (const raw of changed) {
        const part = pageAt(layout.rawStarts, raw), chunk = displayed[part];
        const local = raw - layout.rawStarts[part];
        const visible = pageAt(chunk.shape.visible, local);
        if (chunk.shape.visible[visible] !== local) continue;
        const i = layout.starts[part] + visible;
        if ((index < 0 || i < index) && matches(at(i))) index = i;
      }
      anchors.set(layout, { id, index, input: new WeakRef(input) });
      return index;
    }
    return { length: shape.length, shape, locate, at, find, findAnchor };
  };
}
export type TurnLayout = ReturnType<ReturnType<typeof createTimelineLayout>>;
