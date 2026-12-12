import type { ChatMessage } from "@/types/chat";
import type { RunSnapshot } from "@/types/run";
import { groupRecoveryMessages, type RecoveryDisplayGroup } from "@/stores/taskRecovery";
import type { SocialAuthRequestEntry } from "@/stores/socialAuthRequests";
import { socialAuthRequestRefs } from "./activity/primaryActivity";
import { hideCompletedCompactions } from "./activity/compactionPresentation";
import { executionDisclosurePolicy, executionSections, socialAuthNeedsUserAction } from "./executionDisclosurePolicy";
import { buildMessagePresentationSegments } from "./toolActivityPresentation";

interface TurnDisclosure {
  id: string;
  headerId: string;
  timing: ChatMessage;
  enabled: boolean;
  collapse: boolean;
}

export interface TurnRow {
  turn: TurnDisclosure;
  segments: ReturnType<typeof buildMessagePresentationSegments>;
  sections: ReturnType<typeof executionSections>;
  policy: ReturnType<typeof executionDisclosurePolicy>;
}

function turnId(row: ChatMessage, combined: Map<string, RecoveryDisplayGroup>): string {
  const runId = row.messageSource ? undefined : row.runId;
  return runId ? `run:${combined.get(runId)?.firstRunId ?? runId}` : `message:${row.id}`;
}

export function prepareTurnRows(input: ChatMessage[], activeRunId?: string) {
  const combined = new Map<string, RecoveryDisplayGroup>();
  const grouped = groupRecoveryMessages(input, combined);
  const latestFacts = new Map<string, ChatMessage>();
  for (const row of grouped) {
    if (row.role === "assistant") latestFacts.set(turnId(row, combined), row);
  }
  // A hidden finished-compaction row may still carry the only terminal facts.
  return { messages: hideCompletedCompactions(grouped, activeRunId), combined, latestFacts };
}

/** Row layout belongs to the timeline, including rows currently outside the virtual viewport. */
export function createTurnDisclosureProjection() {
  type AuthEntries = Record<string, SocialAuthRequestEntry>;
  const cached = new WeakMap<ChatMessage, {
    id: string; rows: ChatMessage[]; snapshot?: RunSnapshot; auth: AuthEntries;
    facts: ChatMessage; priorSeconds?: number | null; presentation: TurnRow[];
  }>();
  return (
    { messages, combined, latestFacts }: ReturnType<typeof prepareTurnRows>,
    snapshots: Record<string, RunSnapshot>, ready: boolean, auth: AuthEntries,
  ) => {
    const groups = new Map<string, ChatMessage[]>();
    for (const row of messages) {
      if (row.role !== "assistant") continue;
      const id = turnId(row, combined);
      const group = groups.get(id);
      if (group) group.push(row);
      else groups.set(id, [row]);
    }
    const result = new Map<string, TurnRow>();
    for (const [id, rows] of groups) {
      const last = rows[rows.length - 1];
      const facts = latestFacts.get(id) ?? last;
      const rawSnapshot = facts.runId ? snapshots[facts.runId] : undefined;
      const snapshot = ready || rawSnapshot?.status === "terminal" ? rawSnapshot : undefined;
      const continuation = facts.runId ? combined.get(facts.runId) : undefined;
      const priorSeconds = continuation ? continuation.priorSeconds : facts.priorExecutionSeconds;
      let entry = cached.get(rows[0]);
      if (!entry || entry.id !== id || entry.facts !== facts || entry.snapshot !== snapshot || entry.auth !== auth
        || entry.priorSeconds !== priorSeconds || rows.length !== entry.rows.length
        || rows.some((row, index) => row !== entry!.rows[index])) {
        const timing = priorSeconds === facts.priorExecutionSeconds ? facts : { ...facts, priorExecutionSeconds: priorSeconds };
        const outcome = snapshot?.status === "terminal" ? snapshot.outcome : snapshot ? undefined : facts.runOutcome;
        const status = snapshot && snapshot.status !== "terminal" ? "streaming"
          : outcome === "completed" ? "complete" : outcome === "failed" ? "error" : outcome ? "interrupted" : facts.status;
        // The newest attempt is already present on a partial history page.
        // Discovering its source on prepend must not discard a manual choice.
        const turn: TurnDisclosure = {
          id: facts.runId && !facts.messageSource ? `run:${facts.runId}` : id,
          headerId: rows[0].id, timing, enabled: false, collapse: false,
        };
        const finalPolicy = executionDisclosurePolicy({ ...last, status, runOutcome: outcome ?? undefined });
        turn.collapse = finalPolicy.collapse;
        const presentation = rows.map((row) => {
          // Use the run's outcome to classify sealed segments, while keeping
          // their own content, phase validation and local streaming status intact.
          const policy = row === last ? finalPolicy : executionDisclosurePolicy(
            { ...row, status, runOutcome: outcome ?? undefined }, finalPolicy.collapse,
          );
          const segments = buildMessagePresentationSegments(row.blocks);
          const actionable = socialAuthRequestRefs([row])
            .filter((ref) => socialAuthNeedsUserAction(auth[ref.requestId]?.snapshot?.status))
            .map((ref) => ref.toolCallId);
          const sections = executionSections(row, segments, policy, actionable);
          if (sections.some((section) => section.execution)) {
            turn.enabled = true;
            if (!policy.collapse) turn.collapse = false;
          }
          return { turn, segments, sections, policy };
        });
        entry = { id, rows, facts, snapshot, auth, priorSeconds, presentation };
        cached.set(rows[0], entry);
      }
      rows.forEach((row, index) => result.set(row.id, entry.presentation[index]));
    }
    return result;
  };
}
