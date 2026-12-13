// @vitest-environment jsdom

import { act, createElement, type ComponentProps, type ReactNode } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useConversationStore } from "@/stores";
import { useSocialAuthRequestsStore } from "@/stores/socialAuthRequests";
import type { SocialAuthRequestSnapshot, SocialAuthRequestStatus } from "@/services";
import type { ChatAttachment, ChatMessage, ChatTextReference } from "@/types/chat";
import type { SessionEvent } from "@/types/meta";
import { applyTimelineEvent } from "@/stores/chatTimeline";
import * as runPresentation from "@/stores/runPresentation";
import { replaceTimelineRow } from "@/stores/messageReplacements";
import { projectSessionEvents } from "@/stores/sessionProjection";
import { MessageList, MessageTimeline } from "./MessageList";

// Rendering Markdown in a custom element is unrelated to scroll ownership.
// The timeline, actual disclosure controls, ScrollArea and virtualizer stay real.
vi.mock("@tdesign-react/chat", () => ({
  ChatMessage: ({ children, content }: {
    children?: ReactNode;
    content?: Array<{ data?: unknown }>;
  }) => createElement("div", null, createElement("div", { className: "cherry-previewer" },
    content?.map((item) => typeof item.data === "string" ? item.data : "").join("")), children),
}));
vi.mock("./MessageAttachments", () => ({
  MessageAttachments: ({ attachments }: { attachments: ChatAttachment[] }) => createElement("div",
    { "data-message-attachments": true },
    attachments.map(item => createElement("span", { key: item.assetId }, item.displayName))),
}));
vi.mock("@/services", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/services")>(),
  isAttachmentAssetAvailable: vi.fn(async () => true),
}));

(globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT?: boolean })
  .IS_REACT_ACT_ENVIRONMENT = true;

const VIEWPORT_HEIGHT = 400;
const ROW_HEIGHT = 180;
const EXPANDED_ROW_HEIGHT = 520;
const turnStart = "2026-09-06T12:00:00Z";

function steeredTurnHistory(runId = "turn", count = 2): SessionEvent[] {
  const meta = { run_id: runId };
  const events: SessionEvent[] = [];
  for (let n = 1; n <= count; n++) {
    const userId = `${runId}-user-${n}`;
    const owner = { ...meta, assistant_segment_id: `${runId}-segment-${n}`, reply_to_user_message_id: userId };
    events.push({ type: "user_input_received", uuid: userId, ts: turnStart, meta, payload: { content: userId } });
    if (n === 1) events.push({ type: "run_started", uuid: `${runId}-start`, ts: turnStart, meta,
      payload: { started_at: turnStart } });
    for (const phase of ["commentary", "final_answer"] as const) {
      const id = `${runId}-${phase}-${n}`;
      events.push({ type: "assistant_message", uuid: id, ts: turnStart, meta: owner, payload: { content: id, phase } });
    }
  }
  events.push({ type: "run_terminal", uuid: `${runId}-end`, ts: "2026-09-06T12:00:12Z", meta,
    payload: { status: "completed", started_at: turnStart, finished_at: "2026-09-06T12:00:12Z" } });
  return events;
}

function messages(prefix = "session-a"): ChatMessage[] {
  return Array.from({ length: 6 }, (_, index) => ({
    id: `${prefix}-${index}`,
    role: "assistant",
    status: "complete",
    createdAt: "2026-09-06T00:00:00Z",
    blocks: [{
      kind: "tool",
      toolCallId: `tool-${index}`,
      name: "web_search",
      args: JSON.stringify({ query: `query-${index}` }),
      result: `result-${index}`,
      status: "done",
    }],
  }));
}

/** Supply only browser layout/observer primitives that jsdom does not implement. */
class ResizeObserverHarness implements ResizeObserver {
  static instances = new Set<ResizeObserverHarness>();
  readonly targets = new Set<Element>();

  constructor(private readonly callback: ResizeObserverCallback) {
    ResizeObserverHarness.instances.add(this);
  }

  observe(target: Element) { this.targets.add(target); }
  unobserve(target: Element) { this.targets.delete(target); }
  disconnect() {
    this.targets.clear();
    ResizeObserverHarness.instances.delete(this);
  }

  static notify(target: HTMLElement) {
    const rect = target.getBoundingClientRect();
    const entry: ResizeObserverEntry = {
      target,
      contentRect: rect,
      borderBoxSize: [{ inlineSize: rect.width, blockSize: rect.height }],
      contentBoxSize: [{ inlineSize: rect.width, blockSize: rect.height }],
      devicePixelContentBoxSize: [],
    };
    for (const observer of [...this.instances]) {
      if (observer.targets.has(target)) observer.callback([entry], observer);
    }
  }
}

describe("MessageTimeline disclosure scrolling", () => {
  it.each(["user", "assistant"] as const)("renders %s history attachments once after refresh", async (role) => {
    const events = [{ type: `${role}_message`, uuid: "delivery", ts: "2026-11-05T02:01:00Z",
      payload: { content: "A small discovery", phase: "final_answer", attachments: [
        { asset_id: "a".repeat(64), display_name: "picture.png", kind: "image", media_type: "image/png", size_bytes: 80 },
        { asset_id: "b".repeat(64), display_name: "notes.pdf", kind: "document", media_type: "application/pdf", size_bytes: 90 },
      ] }, meta: { run_id: "delivery", message_source: { kind: "agent_initiated", delivery_id: "one" } } }];
    await renderTimeline(projectSessionEvents(events));
    await renderTimeline(projectSessionEvents(events));
    expect(container.querySelectorAll("[data-message-attachments]")).toHaveLength(1);
    expect(container.textContent).toContain("picture.png");
    expect(container.textContent).toContain("notes.pdf");
    expect(container.textContent).toContain("A small discovery");
  });

  it("keeps native generated images in their image block without an extra attachment row", async () => {
    const items = projectSessionEvents([{ type: "assistant_message", uuid: "generated", ts: "2026-11-05T02:01:00Z",
      payload: { content: "internal reference", item_index: 0, generated_image: { error_code: null }, attachments: [
        { asset_id: "a".repeat(64), sha256: "a".repeat(64), display_name: "picture.png", kind: "image", media_type: "image/png", size_bytes: 80 },
      ] } }]);
    await renderTimeline(items);
    expect(container.querySelectorAll("[data-message-attachments]")).toHaveLength(0);
    expect(container.querySelectorAll("img")).toHaveLength(1);
    expect(container.textContent).not.toContain("internal reference");
  });

  it("measures rows during mount and session changes without nested flushSync", async () => {
    const error = vi.spyOn(console, "error");
    try {
      await mountTimeline(messages());
      await renderTimeline(messages("session-b"));
      await flushFrames();
      expect(error.mock.calls.flat().some(value => String(value).includes("flushSync"))).toBe(false);
      expect(container.querySelectorAll("[data-message-id]").length).toBeGreaterThan(0);
    } finally {
      error.mockRestore();
    }
  });

  let container: HTMLDivElement;
  let root: Root;
  let rowHeights: Map<string, number>;
  let scrollPositions: WeakMap<HTMLElement, number>;
  let frames: Map<number, FrameRequestCallback>;
  let scrollEvents: Set<HTMLElement>;
  let nextFrame: number;
  let originalProperties: Map<string, PropertyDescriptor | undefined>;
  let initialStore: ReturnType<typeof useConversationStore.getState>;

  const isViewport = (element: HTMLElement) =>
    element.dataset.slot === "scroll-area-viewport" && !element.closest("[data-index]");

  function rowHeight(element: HTMLElement) {
    if (element.parentElement?.matches("[data-quoteable-text]")) return 40;
    const id = element.querySelector<HTMLElement>("[data-message-id]")?.dataset.messageId;
    return id ? rowHeights.get(id) ?? ROW_HEIGHT : 0;
  }

  function contentHeight(element: HTMLElement) {
    // Radix places its display:table content wrapper between viewport and timeline.
    return Number.parseFloat(element.querySelector<HTMLElement>(":scope > div > div")?.style.height ?? "0") || 0;
  }

  function overrideProperty(name: string, descriptor: PropertyDescriptor) {
    originalProperties.set(name, Object.getOwnPropertyDescriptor(HTMLElement.prototype, name));
    Object.defineProperty(HTMLElement.prototype, name, { configurable: true, ...descriptor });
  }

  beforeEach(() => {
    vi.useFakeTimers();
    initialStore = useConversationStore.getState();
    useConversationStore.setState({ runSnapshots: {}, runCalibrationPhase: "ready" });
    rowHeights = new Map();
    scrollPositions = new WeakMap();
    frames = new Map();
    scrollEvents = new Set();
    nextFrame = 1;
    originalProperties = new Map();
    ResizeObserverHarness.instances.clear();
    vi.stubGlobal("ResizeObserver", ResizeObserverHarness);
    vi.stubGlobal("requestAnimationFrame", (callback: FrameRequestCallback) => {
      const id = nextFrame++;
      frames.set(id, callback);
      return id;
    });
    vi.stubGlobal("cancelAnimationFrame", (id: number) => { frames.delete(id); });
    overrideProperty("offsetWidth", { get() { return 800; } });
    overrideProperty("clientWidth", { get() { return 800; } });
    overrideProperty("offsetHeight", {
      get(this: HTMLElement) { return isViewport(this) ? VIEWPORT_HEIGHT : rowHeight(this); },
    });
    overrideProperty("clientHeight", {
      get(this: HTMLElement) { return isViewport(this) ? VIEWPORT_HEIGHT : 0; },
    });
    overrideProperty("scrollHeight", {
      get(this: HTMLElement) { return isViewport(this) ? Math.max(this.clientHeight, contentHeight(this)) : this.clientHeight; },
    });
    overrideProperty("scrollTop", {
      get(this: HTMLElement) { return scrollPositions.get(this) ?? 0; },
      set(this: HTMLElement, value: number) {
        scrollPositions.set(this, Math.max(0, Math.min(value, this.scrollHeight - this.clientHeight)));
      },
    });
    overrideProperty("scrollTo", {
      value(this: HTMLElement, options: ScrollToOptions) {
        this.scrollTop = options.top ?? this.scrollTop;
        scrollEvents.add(this);
      },
    });
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
      const height = this.offsetHeight;
      return { x: 0, y: 0, left: 0, top: 0, width: 800, height, right: 800, bottom: height, toJSON: () => ({}) };
    });
    container = document.createElement("div");
    document.body.append(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
    useConversationStore.setState(initialStore, true);
    for (const [name, descriptor] of originalProperties) {
      if (descriptor) Object.defineProperty(HTMLElement.prototype, name, descriptor);
      else Reflect.deleteProperty(HTMLElement.prototype, name);
    }
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  function viewport() {
    const element = container.querySelector<HTMLDivElement>('[data-slot="scroll-area-viewport"]');
    expect(element).not.toBeNull();
    return element!;
  }

  function row(messageId: string) {
    const element = container.querySelector(`[data-message-id="${messageId}"]`)?.closest<HTMLElement>("[data-index]");
    expect(element).toBeInstanceOf(HTMLElement);
    return element!;
  }

  function toolTrigger(messageId: string) {
    const element = row(messageId).querySelector<HTMLButtonElement>('button[aria-expanded]');
    expect(element).toBeInstanceOf(HTMLButtonElement);
    return element!;
  }

  async function flushFrames() {
    for (let iteration = 0; (frames.size || scrollEvents.size) && iteration < 20; iteration += 1) {
      const pending = [...frames.entries()];
      const pendingScrolls = [...scrollEvents];
      frames.clear();
      scrollEvents.clear();
      await act(async () => {
        for (const element of pendingScrolls) element.dispatchEvent(new Event("scroll"));
        for (const [, callback] of pending) callback(performance.now());
      });
    }
    expect(frames.size, "animation frames should settle").toBe(0);
  }

  async function renderTimeline(items: ChatMessage[] = messages(), streaming = false, overlayComposer = false,
    options: Partial<ComponentProps<typeof MessageTimeline>> = {}) {
    await act(async () => root.render(createElement(MessageTimeline, {
      messages: items, streaming, overlayComposer, ...options,
    })));
  }

  async function mountTimeline(items = messages(), overlayComposer = false) {
    await renderTimeline(items, false, overlayComposer);
    await measureMountedRows();
    await flushFrames();
    expectAtBottom();
    return items.at(-1)!.id;
  }

  async function measureMountedRows() {
    await act(async () => {
      for (const element of container.querySelectorAll<HTMLElement>("[data-index]")) {
        ResizeObserverHarness.notify(element);
      }
    });
  }

  async function resize(messageId: string, height: number) {
    rowHeights.set(messageId, height);
    await act(async () => ResizeObserverHarness.notify(row(messageId)));
  }

  async function clickTool(messageId: string) {
    await act(async () => toolTrigger(messageId).click());
  }

  async function scrollUp(distance = 100) {
    const element = viewport();
    await act(async () => {
      element.dispatchEvent(new WheelEvent("wheel", { deltaY: -distance, bubbles: true }));
      element.scrollTop -= distance;
      element.dispatchEvent(new Event("scroll", { bubbles: true }));
    });
  }

  function expectAtBottom() {
    const element = viewport();
    expect(element.scrollHeight).toBeGreaterThan(element.clientHeight);
    expect(element.scrollTop).toBe(element.scrollHeight - element.clientHeight);
  }

  it("renders only the changed mounted message during a stream replacement", async () => {
    const rows = messages();
    await mountTimeline(rows);
    const mounted = container.querySelectorAll("[data-message-id]").length;
    expect(mounted).toBeGreaterThan(2);
    const rendered = vi.spyOn(runPresentation, "shouldShowMessageActionBar");
    const last = rows.length - 1;
    const updated = replaceTimelineRow(rows, last, { ...rows[last], blocks: [
      { kind: "text", mid: "update", text: "updated" },
    ] });
    await renderTimeline(updated);
    await flushFrames();
    expect(rendered.mock.calls.map(([message]) => message.id)).toEqual([rows[last].id]);
  });

  function durationHeaders() {
    return [...container.querySelectorAll("[data-run-duration]")].map(label => [
      label.closest<HTMLElement>("[data-message-id]")?.dataset.messageId, label.textContent,
    ]);
  }

  it("keeps one running clock while receipts seal earlier replies and new segments appear", async () => {
    vi.setSystemTime(new Date("2026-09-06T12:00:05Z"));
    useConversationStore.setState({ runSnapshots: { turn: {
      run_id: "turn", session_id: "session", status: "running", outcome: null, reason_code: "", channel: "text",
      origin: null, control_scope: null, created_at: turnStart, started_at: turnStart, finished_at: null, version: 1,
    } } });
    let items: ChatMessage[] = [];
    for (let n = 1; n <= 3; n++) {
      items = applyTimelineEvent(items, "turn", { type: "input_received", message_id: `user-${n}`,
        text: `input ${n}`, previous_event_id: n === 1 ? null : `text-${n - 1}` });
      await renderTimeline(items, true, false, { activeRunId: "turn" });
      if (n > 1) expect(durationHeaders()).toEqual([["segment-1", "已进行 5秒"]]);
      const owner = { assistant_segment_id: `segment-${n}`, reply_to_user_message_id: `user-${n}` };
      items = applyTimelineEvent(items, "turn", { type: "assistant_segment_started", ...owner });
      items = applyTimelineEvent(items, "turn", { type: "text_delta", message_id: `text-${n}`, text: `reply ${n}`, ...owner });
      await renderTimeline(items, true, false, { activeRunId: "turn" });
      expect(durationHeaders()).toEqual([["segment-1", "已进行 5秒"]]);
    }
    expect(container.querySelector('[aria-label="收起执行过程"]')).toBeNull();
    await act(async () => { vi.advanceTimersByTime(1_000); });
    expect(durationHeaders()).toEqual([["segment-1", "已进行 6秒"]]);
  });

  it("moves the only header when an older page arrives and applies its manual choice to all segments", async () => {
    const events = steeredTurnHistory();
    const secondInput = events.findIndex(event => event.uuid === "turn-user-2");
    const next = steeredTurnHistory("next", 1);
    await renderTimeline(projectSessionEvents([...events.slice(secondInput), ...next]));
    expect(durationHeaders()).toEqual([["turn-segment-2", "用时 12秒"], ["next-segment-1", "用时 12秒"]]);
    const toggle = (id: string) => row(id).querySelector<HTMLButtonElement>('button[aria-label$="执行过程"]')!;
    await act(async () => toggle("turn-segment-2").click());
    const items = projectSessionEvents([...events, ...next]);
    await renderTimeline(items);
    expect(durationHeaders()).toEqual([["turn-segment-1", "用时 12秒"], ["next-segment-1", "用时 12秒"]]);
    expect(toggle("turn-segment-2")).toBeNull();
    expect(toggle("turn-segment-1").getAttribute("aria-expanded")).toBe("true");
    for (const n of [1, 2]) expect(row(`turn-segment-${n}`).textContent).toContain(`turn-commentary-${n}`);
    expect(row("next-segment-1").textContent).not.toContain("next-commentary-1");
    await act(async () => toggle("turn-segment-1").click());
    for (const n of [1, 2]) {
      expect(row(`turn-segment-${n}`).textContent).not.toContain(`turn-commentary-${n}`);
      expect(row(`turn-segment-${n}`).textContent).toContain(`turn-final_answer-${n}`);
      expect(row(`turn-user-${n}`).textContent).toContain(`turn-user-${n}`);
    }

    overrideProperty("scrollBy", { value: vi.fn() });
    const handled = vi.fn();
    await renderTimeline(items, false, false, {
      searchTarget: { token: 51, sessionId: "session", query: "commentary", anchorEventUuid: "turn-commentary-2", loading: false },
      onSearchTargetHandled: handled,
    });
    await flushFrames();
    expect(handled).toHaveBeenCalledExactlyOnceWith(51, true);
    expect(row("turn-segment-2").querySelector('[data-search-anchor="turn-commentary-2"]')).not.toBeNull();
    expect(toggle("turn-segment-1").getAttribute("aria-expanded")).toBe("true");
    await act(async () => { vi.advanceTimersByTime(3_000); });
    expect(toggle("turn-segment-1").getAttribute("aria-expanded")).toBe("false");
  });

  it.each([false, true])("adds an explicit continuation's execution time once (steering during continuation=%s)", async (steerAgain) => {
    const original = steeredTurnHistory();
    const end = original.at(-1)!;
    end.payload = { ...end.payload, status: "cancelled" };
    const continued = { run_id: "continued" };
    const resumedAt = "2026-09-06T15:00:00Z";
    const finishedAt = "2026-09-06T15:00:03Z";
    const items = projectSessionEvents([...original,
      { type: "run_started", uuid: "resume", ts: resumedAt, meta: continued,
        payload: { source_run_id: "turn", root_run_id: "turn", started_at: resumedAt } },
      ...(steerAgain ? [
        { type: "assistant_message", uuid: "resumed-text", ts: resumedAt,
          meta: { ...continued, assistant_segment_id: "resumed-first" }, payload: { content: "progress", phase: "commentary" } },
        { type: "user_input_received", uuid: "later-input", ts: resumedAt, meta: continued, payload: { content: "one more detail" } },
      ] : []),
      { type: "assistant_message", uuid: "resumed-answer", ts: finishedAt,
        meta: { ...continued, assistant_segment_id: "resumed-final" },
        payload: { content: "resumed answer", phase: "final_answer" } },
      { type: "run_terminal", uuid: "completed", ts: finishedAt, meta: continued,
        payload: { status: "completed", started_at: resumedAt, finished_at: finishedAt } },
    ]);
    await renderTimeline(items);
    expect(durationHeaders()).toEqual([["turn-segment-1", "用时 15秒"]]);
    expect(container.textContent).toContain("resumed answer");
  });

  it("keeps the header assigned to the first loaded segment when that segment scrolls out of the virtual window", async () => {
    const items = projectSessionEvents(steeredTurnHistory("long", 16));
    await mountTimeline(items);
    expect(container.querySelector('[data-message-id="long-segment-1"]')).toBeNull();
    expect(row("long-segment-16").textContent).toContain("long-final_answer-16");
    expect(durationHeaders()).toEqual([]);
    await scrollUp(viewport().scrollTop);
    await flushFrames();
    expect(durationHeaders()).toEqual([["long-segment-1", "用时 12秒"]]);
  });

  it.each([false, true])("places an empty stopped continuation after the last source segment (recovered=%s)", async (recovered) => {
    const source = steeredTurnHistory();
    const end = source.at(-1)!;
    end.payload = { ...end.payload, status: "cancelled" };
    const continued = { run_id: "continued" };
    const started = "2026-09-06T15:00:00Z";
    const finished = "2026-09-06T15:00:03Z";
    const items = projectSessionEvents([...source,
      { type: "run_started", uuid: "resume", ts: started, meta: continued,
        payload: { source_run_id: "turn", root_run_id: "turn", started_at: started } },
      { type: "run_terminal", uuid: "stop", ts: finished, meta: continued,
        payload: { status: "cancelled", started_at: started, finished_at: finished, recovered } },
    ]);
    const continuedRow = items.at(-1)!;
    expect(continuedRow).toMatchObject({ role: "assistant", runId: "continued", blocks: [] });
    expect(items.slice(0, -1).map(item => item.id)).toEqual(["turn-user-1", "turn-segment-1", "turn-user-2", "turn-segment-2"]);
    await renderTimeline(items);
    expect(durationHeaders()).toEqual([["turn-segment-1", recovered ? "已停止，用时未知" : "15秒 后被停止"]]);
    const displayed = [...container.querySelectorAll<HTMLElement>("[data-message-id]")].map(el => el.dataset.messageId);
    expect(displayed).toEqual(["turn-user-1", "turn-segment-1", "turn-user-2", continuedRow.id]);
    expect(row(continuedRow.id).textContent).toContain("turn-final_answer-2");
  });

  it("keeps terminal timing on the last sealed reply when a received input was never handled", async () => {
    const history = steeredTurnHistory("turn", 1);
    const items = projectSessionEvents([...history.slice(0, -1),
      { type: "user_input_received", uuid: "late-input", ts: turnStart,
        meta: { run_id: "turn", input_status: "received" }, payload: { content: "unprocessed addition" } },
      history.at(-1)!,
    ]);
    await renderTimeline(items);
    expect(items.map(item => item.id)).toEqual(["turn-user-1", "turn-segment-1", "late-input"]);
    expect(durationHeaders()).toEqual([["turn-segment-1", "用时 12秒"]]);
    expect(row("turn-segment-1").textContent).toContain("turn-final_answer-1");
    expect(row("late-input").textContent).toContain("unprocessed addition");
    expect(row("late-input").textContent).toContain("这次执行结束前未处理这条消息");
  });

  it("retains a local find hit after closing find, then restores the turn's manual collapse when navigating away", async () => {
    const items = projectSessionEvents([...steeredTurnHistory(), ...steeredTurnHistory("next", 1)]);
    const highlights = new Map<string, { range: Range }>();
    vi.stubGlobal("CSS", { highlights });
    vi.stubGlobal("Highlight", class { constructor(public range: Range) {} });
    vi.spyOn(document, "createRange").mockImplementation(() => {
      const range = new Range();
      range.getBoundingClientRect = () => new DOMRect(0, 100, 60, 20);
      return range;
    });
    overrideProperty("scrollBy", { value: vi.fn() });
    await mountTimeline(items);
    const turnButton = () => row("turn-segment-1").querySelector<HTMLButtonElement>('button[aria-label$="执行过程"]')!;
    await act(async () => turnButton().click());
    await act(async () => turnButton().click());
    expect(turnButton().getAttribute("aria-expanded")).toBe("false");

    const find = (token: number, anchorEventUuid: string) => renderTimeline(items, false, false, {
      searchTarget: { token, sessionId: "session", query: "commentary", occurrence: 0, anchorEventUuid, loading: false },
    });
    await find(61, "turn-commentary-2");
    await flushFrames();
    const firstHit = highlights.get("agent-friend-search-hit")!.range;
    expect(firstHit.toString()).toBe("commentary");
    expect(row("turn-segment-2").contains(firstHit.startContainer)).toBe(true);
    const readingPosition = viewport().scrollTop;
    await renderTimeline(items);
    await flushFrames();
    expect(highlights.has("agent-friend-search-hit")).toBe(false);
    expect(viewport().scrollTop).toBe(readingPosition);
    expect(row("turn-segment-2").textContent).toContain("turn-commentary-2");

    await find(62, "next-commentary-1");
    await flushFrames();
    expect(row("next-segment-1").contains(highlights.get("agent-friend-search-hit")!.range.startContainer)).toBe(true);
    expect(turnButton().getAttribute("aria-expanded")).toBe("false");
    expect(row("turn-segment-2").textContent).not.toContain("turn-commentary-2");
  });

  it("holds the reader's visible header while a single toggle changes several measured rows", async () => {
    const items = projectSessionEvents(steeredTurnHistory("turn", 3));
    await mountTimeline(items);
    await scrollUp(viewport().scrollTop - 100);
    const offset = () => Number.parseFloat(row("turn-segment-1").style.transform.replace("translateY(", ""))
      - viewport().scrollTop;
    const before = offset();
    expect(before).toBeGreaterThanOrEqual(0);
    expect(before).toBeLessThan(VIEWPORT_HEIGHT);
    await act(async () => row("turn-segment-1").querySelector<HTMLButtonElement>('button[aria-label="展开执行过程"]')!.click());
    for (const n of [1, 2, 3]) {
      await resize(`turn-segment-${n}`, EXPANDED_ROW_HEIGHT);
      await flushFrames();
      expect(offset()).toBe(before);
    }
  });

  it.each(["commentary", "final_answer"] as const)(
    "removes the compaction notice as soon as it finishes while %s is streaming",
    async (phase) => {
      const text = { kind: "text" as const, mid: "reply", text: "当前回复", phase };
      const activity = { kind: "compaction" as const, activityId: "compact" };
      const message: ChatMessage = {
        id: "reply", role: "assistant", runId: "run", status: "streaming", createdAt: "2026-09-10T00:00:00Z",
        blocks: [text, { ...activity, status: "running" }],
      };
      await renderTimeline([message], true, false, {
        activeRunId: "run", primaryActivity: { surface: "message", kind: "compaction", messageId: "reply", activityId: "compact" },
      });
      expect(container.textContent).toContain("正在整理较长对话…");

      await renderTimeline([{ ...message, blocks: [text, { ...activity, status: "complete" }] }], true, false, {
        activeRunId: "run", primaryActivity: { surface: "none", kind: "none" },
      });
      expect(container.textContent).toContain(text.text);
      expect(container.textContent).not.toContain("整理较长对话");
    },
  );

  it("keeps the error and recovery action when a failed run has only a past compaction", async () => {
    const onContinueToolResult = vi.fn();
    const message: ChatMessage = {
      id: "failed", role: "assistant", runId: "run", createdAt: "2026-09-10T00:00:00Z",
      status: "error", runOutcome: "failed", error: "上下文空间不足", canContinue: true,
      recoveryAction: "compact_then_resume", blocks: [{ kind: "compaction", activityId: "compact", status: "complete" }],
    };
    await renderTimeline([message], false, false, { onContinueToolResult });
    expect(container.textContent).toContain(message.error);
    expect(container.textContent).not.toContain("已整理较长对话");
    const retry = [...container.querySelectorAll("button")].find(button => button.textContent === "压缩后继续");
    expect(retry).toBeDefined();
    await act(async () => retry!.click());
    expect(onContinueToolResult).toHaveBeenCalledExactlyOnceWith(message.id);
  });

  it("renders a restored turn with one disclosure, grouped tools and directly copyable full text", async () => {
    const finalText = `full reply ${"正文".repeat(20_000)}`;
    const meta = { run_id: "restored-run" };
    const ts = "2026-09-10T00:00:00Z";
    const items = projectSessionEvents([
      { type: "compaction", uuid: "compact-only", ts, meta: { run_id: "previous" }, payload: {} },
      { type: "run_terminal", uuid: "previous-terminal", ts, meta: { run_id: "previous" }, payload: { status: "completed" } },
      { type: "assistant_message", uuid: "progress", ts, meta, payload: { content: "progress", phase: "commentary" } },
      ...[1, 2].flatMap((index) => [
        { type: "tool_call_request", uuid: `request:${index}`, ts, meta,
          payload: { event_tool_call_id: `tool:${index}`, tool_name: "recall_past_chats", args: { query: `query ${index}` } } },
        { type: "tool_call_result", uuid: `result:${index}`, ts, meta,
          payload: { event_tool_call_id: `tool:${index}`, content: `result ${index}` } },
        ...(index === 1 ? [{ type: "compaction", uuid: "between-tools", ts, meta, payload: {} }] : []),
      ]),
      { type: "assistant_message", uuid: "final", ts, meta, payload: { content: finalText, phase: "final_answer" } },
      { type: "compaction", uuid: "after-answer", ts, meta, payload: {} },
      { type: "run_terminal", uuid: "terminal", ts, meta, payload: { status: "completed" } },
    ]);
    expect(items).toHaveLength(2);
    const clipboard = Object.getOwnPropertyDescriptor(navigator, "clipboard");
    const writeText = vi.fn(async () => {});
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });
    try {
      await renderTimeline(items);
      await measureMountedRows();
      await flushFrames();
      expect(container.querySelectorAll("[data-message-id]")).toHaveLength(1);
      expect(container.querySelector('[data-message-id="compact-only"]')).toBeNull();
      expect(container.querySelectorAll("[data-run-separator]")).toHaveLength(1);
      expect(container.textContent).toContain(finalText);
      expect(container.textContent).not.toContain("加载完整内容");
      expect(container.textContent).not.toContain("加载较新的消息");
      await act(async () => container.querySelector<HTMLButtonElement>('button[aria-label="展开执行过程"]')!.click());
      expect(container.textContent).not.toContain("已整理较长对话");
      expect(container.textContent).toContain("执行了 2 个步骤：搜索");
      const copyButtons = container.querySelectorAll<HTMLButtonElement>('button[aria-label="复制消息"]');
      expect(copyButtons).toHaveLength(1);
      await act(async () => copyButtons[0].click());
      expect(writeText).toHaveBeenCalledExactlyOnceWith(`progress\n\n${finalText}`);
    } finally {
      if (clipboard) Object.defineProperty(navigator, "clipboard", clipboard);
      else Reflect.deleteProperty(navigator, "clipboard");
    }
  });

  it("reveals a composer reference with the existing exact-range highlight and consumes it once", async () => {
    const items = messages();
    items[0] = { ...items[0], blocks: [{ kind: "text", mid: "source-block", text: "before quoted text after" }] };
    const reference: ChatTextReference = {
      referenceId: "draft-reference", quotedText: "quoted text", sourceRole: "assistant", availability: "available",
      source: { kind: "session_message", messageEventUuid: items[0].id, textBlockId: "source-block", externalSourceKey: null },
      locator: { kind: "text_range", coordinateSpace: "rendered_text_utf16_v1", start: 7, end: 18 },
    };
    const setHighlight = vi.fn();
    vi.stubGlobal("CSS", { highlights: { set: setHighlight, delete: vi.fn() } });
    vi.stubGlobal("Highlight", class { constructor(public range: Range) {} });
    const scrollBy = vi.fn();
    overrideProperty("scrollBy", { value: scrollBy });
    await mountTimeline(items);
    const handled = vi.fn();
    await renderTimeline(items, false, false, { referenceTarget: reference, onReferenceTargetHandled: handled });
    await flushFrames();
    expect(handled).toHaveBeenCalledOnce();
    expect(scrollBy).toHaveBeenCalled();
    expect(setHighlight).toHaveBeenCalledWith("agent-friend-quoted-text", expect.anything());
    expect(setHighlight.mock.calls[0][1].range.toString()).toBe("quoted text");
    await renderTimeline([...items], false, false, { referenceTarget: reference, onReferenceTargetHandled: handled });
    await flushFrames();
    expect(handled).toHaveBeenCalledOnce();
    expect(setHighlight).toHaveBeenCalledOnce();
    await renderTimeline(items);
    await renderTimeline(items, false, false, { referenceTarget: reference, onReferenceTargetHandled: handled });
    await flushFrames();
    expect(handled).toHaveBeenCalledTimes(2);
    expect(setHighlight).toHaveBeenCalledTimes(2);
  });

  it("does not consume a pending navigation anchor before its history page arrives", async () => {
    const handled = vi.fn();
    const target = { token: 91, sessionId: "session-a", anchorEventUuid: "older-0", query: "", loading: true };
    await renderTimeline(messages(), false, false, { searchTarget: target, onSearchTargetHandled: handled });
    await flushFrames();
    expect(handled).not.toHaveBeenCalled();
    await renderTimeline(messages(), false, false, {
      searchTarget: { ...target, loading: false }, onSearchTargetHandled: handled,
    });
    await flushFrames();
    expect(handled).toHaveBeenCalledExactlyOnceWith(91, false);
  });

  it("looks for a reference after each older page and stops once its source is present", async () => {
    let finish!: (success: boolean) => void;
    const load = vi.fn(() => new Promise<boolean>((resolve) => { finish = resolve; }));
    const reference: ChatTextReference = {
      referenceId: "older-reference", quotedText: "quoted text", sourceRole: "assistant", availability: "available",
      source: { kind: "session_message", messageEventUuid: "older-source", textBlockId: "older-block", externalSourceKey: null },
      locator: { kind: "text_range", coordinateSpace: "rendered_text_utf16_v1", start: 0, end: 11 },
    };
    const options = { referenceTarget: reference, hasOlderHistory: true, onLoadReferenceHistory: load };
    const latest = messages();
    await renderTimeline(latest, false, false, options);
    expect(load).toHaveBeenCalledTimes(1);
    const middle = [...messages("middle"), ...latest];
    await renderTimeline(middle, false, false, options);
    await act(async () => finish(true));
    expect(load).toHaveBeenCalledTimes(2);
    const source: ChatMessage = { id: "older-source", role: "assistant", status: "complete",
      createdAt: "2026-09-01T00:00:00Z", blocks: [{ kind: "text", mid: "older-block", text: "quoted text" }] };
    vi.stubGlobal("CSS", { highlights: { set: vi.fn(), delete: vi.fn() } });
    vi.stubGlobal("Highlight", class { constructor(public range: Range) {} });
    overrideProperty("scrollBy", { value: vi.fn() });
    await renderTimeline([source, ...middle], false, false, options);
    await act(async () => finish(true));
    await flushFrames();
    expect(load).toHaveBeenCalledTimes(2);
  });

  it("loads one older page near the top and preserves the visible message through prepend", async () => {
    let finish!: (success: boolean) => void;
    const load = vi.fn(() => new Promise<boolean>((resolve) => { finish = resolve; }));
    const options = { hasOlderHistory: true, onLoadOlderHistory: load };
    const items = messages();
    await renderTimeline(items, false, false, options);
    await measureMountedRows();
    await flushFrames();
    expect(load).not.toHaveBeenCalled();
    expect(container.textContent).not.toContain("加载更早的消息");
    await scrollUp(viewport().scrollTop - 100);
    expect(load).toHaveBeenCalledTimes(1);
    expect(container.textContent).toContain("正在加载更早的消息");
    await scrollUp(10);
    expect(load).toHaveBeenCalledTimes(1);
    const anchorOffset = () => Number.parseFloat(row(items[0].id).style.transform.replace("translateY(", ""))
      - viewport().scrollTop;
    const before = anchorOffset();
    await renderTimeline([...messages("older"), ...items], false, false, options);
    await act(async () => finish(true));
    await measureMountedRows();
    await flushFrames();
    expect(anchorOffset()).toBe(before);
    expect(load).toHaveBeenCalledTimes(1);
    expect(container.textContent).not.toContain("正在加载更早的消息");
    expect(container.querySelector('[aria-label="滚到底部"]')).not.toBeNull();
  });

  it.each(["false", "reject"])("stops automatic retries after %s and permits explicit retry", async (failure) => {
    const load = vi.fn<() => Promise<boolean>>();
    if (failure === "false") load.mockResolvedValueOnce(false);
    else load.mockRejectedValueOnce(new Error("offline"));
    load.mockResolvedValue(false);
    await renderTimeline(messages(), false, false, { hasOlderHistory: true, onLoadOlderHistory: load });
    await measureMountedRows();
    await flushFrames();
    await scrollUp(viewport().scrollTop);
    expect(load).toHaveBeenCalledTimes(1);
    expect(container.textContent).toContain("更早的消息暂时未能加载");
    await scrollUp(20);
    expect(load).toHaveBeenCalledTimes(1);
    const retry = [...container.querySelectorAll("button")].find((button) => button.textContent === "重试");
    expect(retry).toBeDefined();
    await act(async () => retry!.click());
    expect(load).toHaveBeenCalledTimes(2);
  });

  it.each(["streaming", "historyLoading", "exhausted"])("does not fetch older history while %s", async (blocked) => {
    const load = vi.fn(async () => true);
    await renderTimeline(messages(), blocked === "streaming", false, {
      hasOlderHistory: blocked !== "exhausted", historyLoading: blocked === "historyLoading",
      onLoadOlderHistory: load,
    });
    await measureMountedRows();
    await flushFrames();
    await scrollUp(viewport().scrollTop);
    expect(load).not.toHaveBeenCalled();
  });

  it("does not load for automatic positioning or scrolling toward newer messages", async () => {
    const load = vi.fn(async () => true);
    await renderTimeline(messages(), false, false, { hasOlderHistory: true, onLoadOlderHistory: load });
    await measureMountedRows();
    await flushFrames();
    await act(async () => {
      viewport().scrollTop = 0;
      viewport().dispatchEvent(new Event("scroll"));
      viewport().dispatchEvent(new WheelEvent("wheel", { deltaY: 50, bubbles: true }));
      viewport().scrollTop = 50;
      viewport().dispatchEvent(new Event("scroll"));
    });
    expect(load).not.toHaveBeenCalled();
  });

  it("loads a short page on upward input without a scroll event and shows the history end", async () => {
    const load = vi.fn(async () => true);
    const items = messages().slice(0, 1);
    await renderTimeline(items, false, false, { hasOlderHistory: true, onLoadOlderHistory: load });
    await measureMountedRows();
    await flushFrames();
    expect(load).not.toHaveBeenCalled();
    await act(async () => {
      viewport().dispatchEvent(new KeyboardEvent("keydown", { key: "Home", bubbles: true }));
    });
    expect(load).toHaveBeenCalledTimes(1);
    await renderTimeline(items, false, false, { hasOlderHistory: false, onLoadOlderHistory: load });
    expect(container.textContent).toContain("已到最早的消息");
    await scrollUp(20);
    expect(load).toHaveBeenCalledTimes(1);
  });

  it.each(["pointerup", "pointercancel"])("keeps a held pointer scroll active across scrollend until %s", async (ending) => {
    await mountTimeline();
    const element = viewport();
    const pointer = (type: string) => {
      const event = new Event(type, { bubbles: true });
      Object.defineProperty(event, "pointerType", { value: "touch" });
      element.dispatchEvent(event);
    };
    await act(async () => {
      pointer("pointerdown");
      element.scrollTop -= 100;
      element.dispatchEvent(new Event("scroll"));
    });
    expect(container.querySelector('[aria-label="滚到底部"]')).not.toBeNull();
    await act(async () => {
      element.dispatchEvent(new Event("scrollend"));
      vi.advanceTimersByTime(300);
    });
    await act(async () => {
      element.scrollTop = element.scrollHeight;
      element.dispatchEvent(new Event("scroll"));
      pointer(ending);
      vi.advanceTimersByTime(300);
    });
    expectAtBottom();
    expect(container.querySelector('[aria-label="滚到底部"]')).toBeNull();
    // Once released, automatic movement must not be mistaken for a new gesture.
    await act(async () => {
      element.scrollTop -= 100;
      element.dispatchEvent(new Event("scroll"));
    });
    expect(container.querySelector('[aria-label="滚到底部"]')).toBeNull();
  });

  it("reveals live login actions and folds them again without reopening adjacent tools", async () => {
    const initialAuthStore = useSocialAuthRequestsStore.getState();
    const snapshot: SocialAuthRequestSnapshot = {
      requestId: "auth", sessionId: "session", platform: "bilibili", missingCapabilities: [],
      reason: "Login", originSurface: "chat", status: "pending", createdAt: "t", expiresAt: "t",
      continuationRunId: null, errorKind: null, challengeKind: "qr_image",
    };
    const updateAuth = (status?: SocialAuthRequestStatus) => act(async () => {
      useSocialAuthRequestsStore.setState({ entries: status ? {
        auth: { snapshot: { ...snapshot, status }, loading: false, submitting: false, error: null },
      } : {} });
    });
    const message: ChatMessage = {
      id: "login-message", role: "assistant", runId: "run", status: "complete", runOutcome: "completed",
      assistantPhase: { mode: "native", validation: "valid" }, createdAt: "2026-09-06T00:00:00Z",
      blocks: [
        { kind: "tool", toolCallId: "before", name: "calculate", args: "{}", status: "error" },
        { kind: "tool", toolCallId: "auth-tool", name: "request_social_auth", args: "{}", status: "done", result: '{"request_id":"auth","platform":"bilibili"}' },
        { kind: "tool", toolCallId: "after", name: "calculate", args: "{}", status: "done" },
        { kind: "text", mid: "answer", text: "Answer", phase: "final_answer" },
      ],
    };
    try {
      await updateAuth();
      await renderTimeline([message]);
      const visibleLoginButton = () => [...container.querySelectorAll("button")]
        .find((button) => button.textContent?.includes("开始登录") && !button.closest("[hidden]"));
      expect(visibleLoginButton()).toBeUndefined();
      await updateAuth("pending");
      expect(visibleLoginButton()).toBeDefined();
      expect(container.querySelector('button[aria-label="展开执行过程"]')).not.toBeNull();
      await updateAuth("login_in_progress");
      expect(container.querySelector('img[alt="Bilibili 登录二维码"]')?.closest("[hidden]")).toBeNull();
      for (const status of ["authenticated", "continuing", "completed", "cancelled", "expired"] as const) {
        await updateAuth(status);
        expect(visibleLoginButton()).toBeUndefined();
        expect([...container.querySelectorAll("button")].filter((button) => !button.closest("[hidden]") && button.getAttribute("aria-label") === "收起执行过程")).toHaveLength(0);
      }
      await act(async () => container.querySelector<HTMLButtonElement>('button[aria-label="展开执行过程"]')!.click());
      expect(container.textContent).toContain("已过期");
    } finally {
      await act(async () => useSocialAuthRequestsStore.setState(initialAuthStore, true));
    }
  });

  it.each([false, true])("keeps the bottom visible when a tool expands and collapses (overlayComposer=%s)", async (overlayComposer) => {
    const id = await mountTimeline(messages(), overlayComposer);
    expect(viewport().classList.contains("chat-composer-fade")).toBe(overlayComposer);
    const collapsedBottom = viewport().scrollTop;
    await clickTool(id);
    expect(toolTrigger(id).getAttribute("aria-expanded")).toBe("true");
    await resize(id, EXPANDED_ROW_HEIGHT);
    await flushFrames();
    expectAtBottom();
    expect(viewport().scrollTop).toBe(collapsedBottom + EXPANDED_ROW_HEIGHT - ROW_HEIGHT);

    await clickTool(id);
    expect(toolTrigger(id).getAttribute("aria-expanded")).toBe("false");
    await resize(id, ROW_HEIGHT);
    await flushFrames();
    expectAtBottom();
    expect(viewport().scrollTop).toBe(collapsedBottom);
  });

  it("holds the reading position when expanding after scrolling up", async () => {
    const id = await mountTimeline();
    await scrollUp();
    const readingPosition = viewport().scrollTop;
    await clickTool(id);
    await resize(id, EXPANDED_ROW_HEIGHT);
    await flushFrames();
    expect(viewport().scrollTop).toBe(readingPosition);
    expect(container.querySelector('[aria-label="滚到底部"]')).not.toBeNull();
  });

  it("commits row positions before a compensated resize callback returns", async () => {
    const items = messages();
    await mountTimeline(items);
    await scrollUp(100);
    await act(async () => { vi.advanceTimersByTime(200); });
    await flushFrames();
    const position = viewport().scrollTop;
    const readingRow = row(items[3].id);
    const rowStart = Number.parseFloat(readingRow.style.transform.replace("translateY(", ""));
    const growth = 80;
    rowHeights.set(items[0].id, ROW_HEIGHT + growth);

    await act(async () => {
      ResizeObserverHarness.notify(row(items[0].id));
      // Assert inside the observer delivery, before act/RAF can hide a stale-layout frame.
      expect(viewport().scrollTop).toBe(position + growth);
      const nextStart = Number.parseFloat(readingRow.style.transform.replace("translateY(", ""));
      expect(nextStart).toBe(rowStart + growth);
      expect(nextStart - viewport().scrollTop).toBe(rowStart - position);
    });
    await flushFrames();
  });

  it.each(["before measurement", "before animation frame"])(
    "lets an upward scroll take priority %s after disclosure",
    async (timing) => {
      const id = await mountTimeline();
      await clickTool(id);
      if (timing === "before animation frame") await resize(id, EXPANDED_ROW_HEIGHT);
      await scrollUp();
      const readingPosition = viewport().scrollTop;
      if (timing === "before measurement") await resize(id, EXPANDED_ROW_HEIGHT);
      await flushFrames();
      expect(viewport().scrollTop).toBe(readingPosition);
    },
  );

  it("honors an upward wheel intent before the browser applies its scroll offset", async () => {
    const id = await mountTimeline();
    await clickTool(id);
    const positionBeforeWheel = viewport().scrollTop;
    await act(async () => {
      viewport().dispatchEvent(new WheelEvent("wheel", { deltaY: -100, bubbles: true }));
    });
    await resize(id, EXPANDED_ROW_HEIGHT);
    await flushFrames();
    expect(viewport().scrollTop).toBe(positionBeforeWheel);
  });

  it("does not restore a stale disclosure hold over a later user scroll", async () => {
    const id = await mountTimeline();
    await scrollUp();
    await clickTool(id);
    await scrollUp(50);
    const readingPosition = viewport().scrollTop;
    await resize(id, EXPANDED_ROW_HEIGHT);
    await flushFrames();
    await act(async () => { vi.advanceTimersByTime(1_100); });
    expect(viewport().scrollTop).toBe(readingPosition);
  });

  it("preserves following through repeated measurement and streamed content growth", async () => {
    const items = messages();
    const id = await mountTimeline(items);
    await clickTool(id);
    for (const height of [300, 420, EXPANDED_ROW_HEIGHT]) {
      await resize(id, height);
      // Native layout/anchor scroll events are automatic, even when temporarily off the end.
      await act(async () => { viewport().dispatchEvent(new Event("scroll", { bubbles: true })); });
      await flushFrames();
      expectAtBottom();
    }
    await renderTimeline(items.map((message) => message.id === id
      ? { ...message, status: "streaming", blocks: [...message.blocks, { kind: "text", mid: "tail", text: "new output" }] }
      : message), true);
    await resize(id, 700);
    await flushFrames();
    expectAtBottom();
  });

  it.each([null, "session-a"])("renders one local echo while opening %s and replaces it on confirmation", async (currentSessionId) => {
    const preview: ChatMessage = {
      id: "queued-user", role: "user", createdAt: turnStart, status: "complete", inputDelivery: "submitting",
      blocks: [{ kind: "text", mid: "queued-user", text: "第一句话" }],
    };
    const echo = { message: preview, feedback: createElement("span", { "data-startup-delivery": "waiting" }, "正在准备回复…") };
    await act(async () => {
      useConversationStore.setState({ currentSessionId, messages: [], historyLoading: !!currentSessionId });
      root.render(createElement(MessageList, { localEcho: echo, primaryActivity: { surface: "none", kind: "none" } }));
    });
    await measureMountedRows();
    await flushFrames();
    expect(container.querySelectorAll('[data-message-id="queued-user"]')).toHaveLength(1);
    expect(container.querySelector('[data-message-id="queued-user"] [data-startup-delivery]')).not.toBeNull();
    expect(container.querySelector('[data-quote-message-id="queued-user"]')).toBeNull();
    expect(useConversationStore.getState().messages).toEqual([]);
    await act(async () => {
      useConversationStore.setState({ currentSessionId: "session-a", historyLoading: false,
        messages: [{ ...preview, inputDelivery: undefined, runId: "real" }] });
    });
    await measureMountedRows();
    await flushFrames();
    expect(container.querySelectorAll('[data-message-id="queued-user"]')).toHaveLength(1);
    await act(async () => {
      root.render(createElement(MessageList, { primaryActivity: {
        surface: "message", kind: "run", phase: "preparing", messageId: preview.id, label: "正在准备回复…",
      } }));
    });
    await flushFrames();
    expect(container.querySelector("[data-startup-delivery]")).toBeNull();
    expect(container.querySelector('[data-quote-message-id="queued-user"]')).not.toBeNull();
    expect(container.querySelectorAll('[data-message-id="queued-user"] [data-message-activity-tail]')).toHaveLength(1);
    expect(container.querySelectorAll('[data-message-id="queued-user"]')).toHaveLength(1);
  });

  it.each(["disclosure hold", "queued follow"])("discards the old session's %s on session change", async (pending) => {
    const first = messages();
    await act(async () => {
      useConversationStore.setState({
        currentSessionId: "session-a", messages: first, historyLoading: false,
        historyLoadSeq: 0, syncRefreshSeq: 0, editingMessage: null, searchTarget: null,
      });
      root.render(createElement(MessageList, { primaryActivity: { surface: "none", kind: "none" } }));
    });
    await measureMountedRows();
    await flushFrames();
    if (pending === "disclosure hold") await scrollUp();
    await clickTool(first.at(-1)!.id);
    if (pending === "queued follow") await resize(first.at(-1)!.id, EXPANDED_ROW_HEIGHT);
    const oldViewport = viewport();

    await act(async () => useConversationStore.setState({ currentSessionId: "session-b", messages: messages("session-b") }));
    await measureMountedRows();
    await flushFrames();
    expect(viewport()).not.toBe(oldViewport);
    await scrollUp(70);
    const readingPosition = viewport().scrollTop;
    await act(async () => { vi.advanceTimersByTime(1_100); });
    await flushFrames();
    expect(viewport().scrollTop).toBe(readingPosition);
  });

  it("preserves upward reading when a cached history refresh finishes", async () => {
    await act(async () => {
      useConversationStore.setState({
        currentSessionId: "session-a", messages: messages(), historyLoading: false,
        historyLoadSeq: 0, syncRefreshSeq: 0, editingMessage: null, searchTarget: null,
      });
      root.render(createElement(MessageList, { primaryActivity: { surface: "none", kind: "none" } }));
    });
    await measureMountedRows();
    await flushFrames();
    expectAtBottom();
    await act(async () => useConversationStore.setState({ historyLoading: true }));
    await scrollUp(100);
    const readingViewport = viewport();
    const readingPosition = readingViewport.scrollTop;
    await act(async () => useConversationStore.setState({ historyLoading: false, historyLoadSeq: 1 }));
    await flushFrames();
    expect(viewport()).toBe(readingViewport);
    expect(viewport().scrollTop).toBe(readingPosition);
  });
});
