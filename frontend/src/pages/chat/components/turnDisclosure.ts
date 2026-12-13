import type { ChatMessage } from "@/types/chat";
import type { RunSnapshot } from "@/types/run";
import { timelineChanges } from "@/stores/messageReplacements";
import { changedSocialAuthRequests, type SocialAuthRequestEntry } from "@/stores/socialAuthRequests";
import { socialAuthRequestRefs } from "./activity/primaryActivity";
import type { TurnChunk, TurnLayout } from "./turnLayout";
import type { RunTimingMessage } from "./runTiming";
import { executionDisclosurePolicy, executionSections, socialAuthNeedsUserAction } from "./executionDisclosurePolicy";
import { buildMessagePresentationSegments } from "./toolActivityPresentation";

interface TurnDisclosure {
  id: string;
  headerId: string;
  timing: RunTimingMessage;
  enabled: boolean;
  collapse: boolean;
}

export interface TurnRow {
  turn: TurnDisclosure;
  segments: ReturnType<typeof buildMessagePresentationSegments>;
  sections: ReturnType<typeof executionSections>;
  policy: ReturnType<typeof executionDisclosurePolicy>;
}

type Auth = Record<string, SocialAuthRequestEntry>;
type Group = NonNullable<ReturnType<TurnChunk["shape"]["turnAt"]["get"]>>;
type Parts = Omit<TurnRow, "turn">;
interface RowContent {
  row: ChatMessage;
  refs: ReturnType<typeof socialAuthRequestRefs>;
  actionable: string[];
  parts: Parts;
  hasExecution: boolean;
  staysOpen: boolean;
  presented?: TurnRow;
}

const content = new WeakMap<ChatMessage, { refs: RowContent["refs"]; segments: TurnRow["segments"] }>();
function blocksFor(row: ChatMessage) {
  let hit = content.get(row);
  if (!hit) {
    hit = { refs: socialAuthRequestRefs([row]), segments: buildMessagePresentationSegments(row.blocks) };
    content.set(row, hit);
  }
  return hit;
}
function actions(refs: RowContent["refs"], auth: Auth) {
  return refs.filter(ref => socialAuthNeedsUserAction(auth[ref.requestId]?.snapshot?.status))
    .map(ref => ref.toolCallId);
}

interface GroupCache {
  rows: Map<number, RowContent>;
  authRows: Map<string, Set<number>>;
  enabled: number;
  open: number;
  input?: WeakRef<ChatMessage[]>;
  count: number;
  lastIndex?: number;
  auth?: WeakRef<Auth>;
  render?: object;
  status?: ChatMessage["status"];
  outcome?: ChatMessage["runOutcome"];
  final?: TurnRow["policy"];
  last?: ChatMessage;
  turn?: TurnDisclosure;
}

// Only these fields feed RunExecutionDisclosure, RunDurationLabel and runTiming.
function sameTiming(a: RunTimingMessage, b: RunTimingMessage, prior: number | null | undefined) {
  return a.runId === b.runId && a.messageSource === b.messageSource && a.status === b.status
    && a.runOutcome === b.runOutcome && a.runStartedAt === b.runStartedAt && a.runFinishedAt === b.runFinishedAt
    && a.priorExecutionSeconds === prior && Boolean(a.blocks.length) === Boolean(b.blocks.length);
}

function updateGroup(cache: GroupCache, layout: TurnChunk, group: Group, auth: Auth, snapshot?: RunSnapshot) {
  const facts = layout.factAt(group.latest);
  const prior = group.continuation ? group.continuation.priorSeconds : facts.priorExecutionSeconds;
  const outcome = snapshot?.status === "terminal" ? snapshot.outcome ?? undefined : snapshot ? undefined : facts.runOutcome;
  const status = snapshot && snapshot.status !== "terminal" ? "streaming"
    : outcome === "completed" ? "complete" : outcome === "failed" ? "error" : outcome ? "interrupted" : facts.status;
  const lastIndex = group.visible[group.count - 1];
  const last = layout.rowAt(lastIndex);
  const priorInput = cache.input?.deref();
  const changed = priorInput && timelineChanges(priorInput, layout.input);
  const policyChanged = cache.status !== status || cache.outcome !== outcome;
  const final = last === cache.last && !policyChanged && cache.final ? cache.final
    : executionDisclosurePolicy({ ...last, status, runOutcome: outcome });
  if (group.count < cache.count) {
    cache.rows.clear();
    cache.authRows.clear();
    cache.open = cache.enabled = cache.count = 0;
  }
  const full = !changed || policyChanged || final.collapse !== cache.final?.collapse;
  const updates = new Set(full ? [] : [...changed].filter(i => cache.rows.has(i)));
  for (let pos = full ? 0 : cache.count; pos < group.count; pos++) updates.add(group.visible[pos]);
  if (cache.lastIndex !== undefined && lastIndex !== cache.lastIndex && cache.rows.has(cache.lastIndex)) updates.add(cache.lastIndex);
  if (cache.auth?.deref() !== auth && !full) {
    const requests = changedSocialAuthRequests(cache.auth?.deref(), auth) ?? cache.authRows.keys();
    for (const request of requests) for (const i of cache.authRows.get(request) ?? []) {
      const row = cache.rows.get(i)!;
      const next = actions(row.refs, auth);
      if (next.length !== row.actionable.length || next.some((id, j) => id !== row.actionable[j])) updates.add(i);
    }
  }
  for (const i of updates) {
    const row = layout.rowAt(i);
    const previous = cache.rows.get(i);
    const sameRole = (i === lastIndex) === (i === cache.lastIndex);
    if (previous?.row === row && sameRole && !policyChanged && cache.final?.collapse === final.collapse
      && cache.auth?.deref() === auth) continue;
    if (previous?.hasExecution) cache.enabled--;
    if (previous?.staysOpen) cache.open--;
    const { refs, segments } = blocksFor(row);
    const actionable = actions(refs, auth);
    if (previous?.refs !== refs) {
      for (const ref of previous?.refs ?? []) {
        const indices = cache.authRows.get(ref.requestId);
        indices?.delete(i);
        if (!indices?.size) cache.authRows.delete(ref.requestId);
      }
      for (const ref of refs) {
        let indices = cache.authRows.get(ref.requestId);
        if (!indices) cache.authRows.set(ref.requestId, indices = new Set());
        indices.add(i);
      }
    }
    const policy = i === lastIndex ? final : executionDisclosurePolicy({ ...row, status, runOutcome: outcome }, final.collapse);
    const sections = executionSections(row, segments, policy, actionable);
    const hasExecution = sections.some(section => section.execution);
    const staysOpen = hasExecution && !policy.collapse;
    cache.enabled += Number(hasExecution);
    cache.open += Number(staysOpen);
    cache.rows.set(i, { row, refs, actionable, parts: { policy, segments, sections }, hasExecution, staysOpen });
  }
  cache.input = new WeakRef(layout.input);
  cache.auth = new WeakRef(auth);
  cache.status = status;
  cache.outcome = outcome;
  cache.final = final;
  cache.last = last;
  cache.lastIndex = lastIndex;
  cache.count = group.count;
  const enabled = cache.enabled > 0;
  const collapse = final.collapse && !cache.open;
  const turn = cache.turn;
  const id = facts.runId && !facts.messageSource ? `run:${facts.runId}` : group.id;
  const headerId = layout.rowAt(group.visible[0]).id;
  if (!turn || turn.id !== id || turn.headerId !== headerId || turn.enabled !== enabled
    || turn.collapse !== collapse || !sameTiming(turn.timing, facts, prior)) {
    cache.turn = {
      id, headerId,
      timing: { runId: facts.runId, runOutcome: facts.runOutcome, messageSource: facts.messageSource, status: facts.status,
        runStartedAt: facts.runStartedAt, runFinishedAt: facts.runFinishedAt, priorExecutionSeconds: prior,
        blocks: { length: facts.blocks.length } },
      enabled, collapse,
    };
  }
}

/** Detail for a virtual row; facts outside the viewport still affect its whole turn. */
export function createTurnDisclosureProjection() {
  const groups = new WeakMap<object, GroupCache>();
  return (timeline: TurnLayout, snapshots: Record<string, RunSnapshot>, ready: boolean, auth: Auth) => {
    const render = {};
    return (visibleIndex: number): TurnRow | undefined => {
      const { chunk: layout, index } = timeline.locate(visibleIndex);
      const i = layout.shape.visible[index];
      if (!layout.shape.turnAt.has(i)) return;
      const group = layout.shape.only ?? layout.shape.turnAt.get(i)!;
      let cache = groups.get(group.cacheKey);
      if (!cache) {
        cache = { rows: new Map(), authRows: new Map(), count: 0, enabled: 0, open: 0 };
        groups.set(group.cacheKey, cache);
      }
      if (cache.render !== render) {
        const run = layout.factAt(group.latest).runId;
        const snapshot = run ? snapshots[run] : undefined;
        updateGroup(cache, layout, group, auth, ready || snapshot?.status === "terminal" ? snapshot : undefined);
        cache.render = render;
      }
      const row = cache.rows.get(i)!;
      if (!row.presented || row.presented.turn !== cache.turn) row.presented = { ...row.parts, turn: cache.turn! };
      return row.presented;
    };
  };
}
