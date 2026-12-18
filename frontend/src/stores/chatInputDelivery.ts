import type { RuntimeConfigGroup } from "@/lib/runtime-config";
import { chatInputsApi, type ChatInput, type InputReceipt, type FriendlyError } from "@/services";
import type { InputTarget } from "@/services/api/chatInputs";
import type { ChatMessage } from "@/types/chat";
import type { PushEvent } from "@/types/push";
import type { ConversationState, SendOutcome } from "./conversation";
import { inputRefused, lookupInputReceipt } from "./chatInputTransport";
import { useVoiceStore } from "./voice";
import { isSameVoiceSession, isVoiceCallBlockingText } from "./voiceStateMachine";

/** Check both when accepting startup text and immediately before every write. */
export function inputConflict(chat: ConversationState, sessionId: string, target?: InputTarget): string | undefined {
  const voice = useVoiceStore.getState();
  if (chat.readOnlySessionIds[sessionId]) return "原会话只读";
  if (isSameVoiceSession(voice, sessionId, target?.kind === "existing" ? target.createdAt : null)
    && isVoiceCallBlockingText(voice.phase)) return "原会话正在语音通话";
  if (chat.pendingEditRuns[sessionId] || chat.editingMessage?.sessionId === sessionId) return "原会话正在编辑消息";
  if (chat.currentSessionId === sessionId && (chat.modelSwitching || chat.approvalModeChanging)) return "原会话的配置正在更改";
}

interface Submission {
  input: ChatInput;
  userMessage: ChatMessage;
  origin: "startup" | "ordinary";
  activeAtClick?: string;
  credential?: { group: RuntimeConfigGroup; revision: string };
  onDelivery?: (state: "received" | "unknown" | "rejected", reason?: string, receipt?: InputReceipt) => void;
}

export interface PendingInput extends Submission {
  /** Shared only by the original new message and the follow-ups queued before its ACK. */
  creation?: { createdAt?: string };
  postEpoch?: number;
  adoption?: { epoch: number; runId: string };
  stopped?: boolean;
  lookup?: { epoch: number; result: Promise<InputReceipt> };
  confirmation: Promise<void>;
  confirm: () => void;
}

interface DeliveryOptions {
  epoch: () => number;
  matchesSelection: (entry: PendingInput) => boolean;
  canSubmit: (entry: PendingInput) => boolean;
  received: (entry: PendingInput, receipt: InputReceipt) => void;
  changed: (entry: PendingInput) => void;
}

/** A lookup failure, including a conflict, says nothing about whether the original POST committed. */
function missingOriginal(error: unknown, target: InputTarget | undefined): boolean {
  const result = error as Partial<FriendlyError> | null;
  return target?.kind === "existing" && result?.status === 404 && result.code === "input_not_found";
}

export function createChatInputDelivery(options: DeliveryOptions) {
  const pending = new Map<string, PendingInput>();
  const tails = new Map<string, Promise<SendOutcome>>();
  const current = (entry: PendingInput) => pending.get(entry.input.messageId) === entry;

  function accept(entry: PendingInput, receipt: InputReceipt) {
    if (!current(entry) || entry.input.threadId !== receipt.sessionId || entry.input.messageId !== receipt.messageId) return;
    pending.delete(receipt.messageId);
    if (entry.creation && entry.input.inputTarget?.kind === "new") entry.creation.createdAt = receipt.sessionCreatedAt;
    entry.confirm();
    options.received(entry, receipt);
  }

  // A newly arrived runtime never joins the old runtime's in-flight lookup.
  function lookup(entry: PendingInput): Promise<InputReceipt> {
    const epoch = options.epoch();
    if (entry.lookup?.epoch === epoch) return entry.lookup.result;
    const result = lookupInputReceipt(entry.input).finally(() => {
      if (entry.lookup?.result === result) entry.lookup = undefined;
    });
    entry.lookup = { epoch, result };
    return result;
  }

  /** Used by calibration and history. These paths never authorize a POST. */
  function reconcile(entry: PendingInput) {
    if (!current(entry) || entry.postEpoch === undefined || entry.userMessage.inputDelivery === "rejected") return;
    const epoch = options.epoch();
    void lookup(entry).then((receipt) => {
      if (epoch === options.epoch()) accept(entry, receipt);
    }).catch(() => { /* Remain available for an explicit check. */ });
  }

  function observeAdoption(messageId: string, threadId: string, runId: string) {
    const entry = pending.get(messageId);
    if (entry?.input.threadId === threadId && entry.postEpoch !== undefined && options.matchesSelection(entry)) {
      // Keep this evidence off the optimistic row until its actual owner is established.
      entry.adoption = { epoch: options.epoch(), runId };
    }
  }

  function observeEvent(sessionId: string, runId: string, event: PushEvent): boolean {
    if (event.type === "input_applied" && Array.isArray(event.message_ids)) {
      for (const id of event.message_ids) if (typeof id === "string") observeAdoption(id, sessionId, runId);
    }
    if (event.type !== "input_received" || typeof event.message_id !== "string") return true;
    const entry = pending.get(event.message_id);
    if (!entry) return true;
    if (entry.input.threadId !== sessionId || !options.matchesSelection(entry)) return false;
    const { input } = entry;
    const creation = typeof event.session_created_at === "string" && event.session_created_at
      ? event.session_created_at : undefined;
    // Only a live push for this exact original request can stand in for HTTP.
    // Follow-ups with a different owner and rich inputs require a fingerprint check.
    if (entry.postEpoch !== options.epoch() || input.runId !== runId || input.text !== event.text
        || input.attachments?.length || input.references?.length || entry.userMessage.inputDelivery === "rejected"
        || (input.inputTarget?.kind === "existing" && creation && creation !== input.inputTarget.createdAt)
        || (entry.origin === "ordinary" && !creation)) {
      reconcile(entry);
      return false;
    }
    accept(entry, {
      sessionId, ownerRunId: runId, messageId: event.message_id, accepted: true,
      previousEventId: typeof event.previous_event_id === "string" ? event.previous_event_id : null,
      sessionCreatedAt: creation ?? (input.inputTarget?.kind === "existing" ? input.inputTarget.createdAt : undefined),
    });
    return true;
  }

  function failure(entry: PendingInput, error: unknown): SendOutcome {
    if (!current(entry)) return "completed";
    const refused = inputRefused(error);
    const state = refused ? "rejected" : "unknown";
    entry.userMessage = { ...entry.userMessage, inputDelivery: state };
    entry.onDelivery?.(state, (error as FriendlyError | null)?.friendly);
    options.changed(entry);
    return refused ? "rejected" : "failed";
  }

  function mayPost(entry: PendingInput) {
    return current(entry) && !entry.stopped && options.matchesSelection(entry) && options.canSubmit(entry);
  }

  async function post(entry: PendingInput): Promise<boolean> {
    const epoch = options.epoch();
    entry.postEpoch = epoch;
    let receipt: InputReceipt;
    try {
      receipt = await chatInputsApi.submit(entry.input);
    } catch (error) {
      if (epoch === options.epoch() && inputRefused(error)) throw error;
      return false;
    }
    if (epoch !== options.epoch()) return false;
    accept(entry, receipt);
    return true;
  }

  async function sendOrCheck(entry: PendingInput, checkFirst: boolean) {
    const epoch = options.epoch();
    if (!checkFirst) {
      if (!entry.input.inputTarget && entry.creation?.createdAt) {
        entry.input = { ...entry.input, inputTarget: {
          purpose: "ordinary", kind: "existing", createdAt: entry.creation.createdAt,
        } };
      }
      if (!entry.input.inputTarget || !mayPost(entry)) throw { status: 409 };
      if (await post(entry)) return;
    }
    if (!current(entry)) return;
    // A POST can finish in the middle of replacement. Check the durable original
    // in the new runtime, but never let a late failure initiate another write.
    const lookupEpoch = options.epoch();
    let receipt: InputReceipt;
    try {
      receipt = await lookup(entry);
    } catch (error) {
      if (epoch === options.epoch() && missingOriginal(error, entry.input.inputTarget)) {
        // A stop can retire the owner while checking an interjection whose candidate
        // ID differs. Confirmed absence is safe to return to the draft, not to post.
        if (entry.stopped) throw { status: 409, friendly: "已停止，原消息未发送。" };
        if (mayPost(entry) && await post(entry)) return;
      }
      throw new Error("receipt_unknown", { cause: error });
    }
    if (lookupEpoch !== options.epoch()) throw new Error("receipt_unknown");
    accept(entry, receipt);
  }

  async function settle(entry: PendingInput, checkFirst: boolean): Promise<SendOutcome> {
    try {
      await Promise.race([sendOrCheck(entry, checkFirst), entry.confirmation]);
      return "completed";
    } catch (error) {
      return failure(entry, error);
    }
  }

  function enqueue(entry: PendingInput, checkFirst = false): Promise<SendOutcome> {
    const { threadId } = entry.input;
    const queuedAt = options.epoch();
    const deliver = async (): Promise<SendOutcome> => {
      if (!current(entry)) return "completed";
      if (!checkFirst && queuedAt !== options.epoch()) return failure(entry, { status: 409 });
      // A later input may not overtake a previous POST whose result was lost.
      for (const prior of pending.values()) {
        if (prior === entry) break;
        if (prior.input.threadId !== threadId || prior.userMessage.inputDelivery !== "unknown") continue;
        if (await settle(prior, true) === "failed") {
          // This message has never left the window and can safely return to the draft.
          return failure(entry, entry.postEpoch === undefined ? { status: 409 } : undefined);
        }
      }
      if (!checkFirst && queuedAt !== options.epoch()) return failure(entry, { status: 409 });
      return settle(entry, checkFirst);
    };
    const previous = tails.get(threadId);
    const next = previous ? previous.then(deliver, deliver) : deliver();
    tails.set(threadId, next);
    const release = () => { if (tails.get(threadId) === next) tails.delete(threadId); };
    void next.then(release, release);
    return next;
  }

  return {
    pending,
    reconcile,
    observeEvent,
    observeAdoption,
    submit(submission: Submission) {
      // Draft edits after the click must never change a submitted payload.
      const input = structuredClone(submission.input);
      const first = submission.origin === "ordinary" && [...pending.values()].find((item) =>
        item.input.threadId === input.threadId && item.input.inputTarget?.kind === "new");
      const creation = first ? first.creation : input.inputTarget?.kind === "new" ? {} : undefined;
      if (first) input.inputTarget = undefined;
      let confirm!: () => void;
      const confirmation = new Promise<void>((resolve) => { confirm = resolve; });
      const entry = { ...submission, input, creation, confirmation, confirm };
      pending.set(input.messageId, entry);
      return enqueue(entry);
    },
    async retry(messageId: string): Promise<SendOutcome> {
      const entry = pending.get(messageId);
      if (!entry || entry.userMessage.inputDelivery === "submitting") return "failed";
      const checkFirst = entry.userMessage.inputDelivery === "unknown";
      entry.userMessage = { ...entry.userMessage, inputDelivery: "submitting" };
      options.changed(entry);
      return enqueue(entry, checkFirst);
    },
    clear() { pending.clear(); tails.clear(); },
  };
}
