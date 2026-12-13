import assert from "node:assert/strict";
import { test } from "node:test";
import { checkPendingBubble, fillEditor, guardSenderClick, requestMismatch } from "./first_chat_checks.mjs";

test("request checks distinguish target, content, role, count and model without disclosing data", () => {
  const expected = {target: "original-room", reference: "original-model", prompt: "original-text"};
  const body = {
    messages: [{content: expected.prompt, role: "user"}],
    threadId: expected.target,
    forwardedProps: {modelConfig: {model: expected.reference}},
  };
  assert.equal(requestMismatch(body, expected), null);
  assert.equal(requestMismatch({...body, threadId: "new-room"}, {...expected, target: null}), null);
  const changed = requestMismatch({
    messages: [{content: "changed-text", role: "changed-role"}, {}],
    threadId: "changed-room",
    forwardedProps: {modelConfig: {model: "changed-model", apiKey: "changed-secret"}},
  }, expected);
  assert.deepEqual(changed.fields, [
    "messages.length", "messages[0].content", "messages[0].role", "forwardedProps.modelConfig.model", "threadId",
  ]);
  assert.equal(changed.observedLength, "changed-text".length);
  assert.equal(changed.expectedLength, expected.prompt.length);
  assert.doesNotMatch(JSON.stringify(changed), /changed-|original-/);
  const missing = requestMismatch({...body, forwardedProps: {}}, expected);
  assert.deepEqual(missing.fields, ["forwardedProps.modelConfig.model"]);
  assert.equal(missing.equal.threadId, true);
  assert.equal(missing.equal["messages[0].content"], true);
  assert.equal(requestMismatch(null, expected).observedLength, null);
});

test("optimistic sends have a unique bubble, no extra actions and one reply indicator", async () => {
  const counts = new Map([
    ["[data-startup-delivery]", 1],
    ["[data-startup-reply-waiting]", 1],
    ["prompt", 1],
    ["[data-message-id]", 1],
  ]);
  let rowId = "original";
  const control = {waitFor: async () => {}};
  const page = {
    getByText: label => ({count: async () => counts.get(label) ?? 0}),
    getByRole: () => ({count: async () => counts.get("extra-action") ?? 0}),
    locator: selector => ({
      ...control,
      count: async () => counts.get(selector) ?? 0,
      getByText: () => control,
      evaluate: async fn => fn({closest: () => ({dataset: {messageId: rowId}})}),
      filter: () => ({
        count: async () => counts.get(selector),
        evaluate: async (fn, id) => fn({dataset: {messageId: "original"}}, id),
      }),
    }),
  };
  assert.equal(await checkPendingBubble(page, "prompt"), "original");
  for (const key of [...counts.keys(), "就绪后自动发送", "待发送", "正在确认收件", "extra-action",
    "[data-startup-delivery] button", '.chat-content-surface[data-home="true"]']) {
    const before = counts.get(key) ?? 0;
    counts.set(key, before + 1);
    await assert.rejects(checkPendingBubble(page, "prompt"));
    counts.set(key, before);
  }
  rowId = "different";
  await assert.rejects(checkPendingBubble(page, "prompt"), /share a message/);
  rowId = null;
  await assert.rejects(checkPendingBubble(page, "prompt"), /optimistic message/);
});

test("a changed editor blocks sending without logging its contents", async () => {
  let selected = false;
  const editor = {
    value: "",
    isConnected: true,
    selectText() { selected = true; },
    matches: () => true,
    evaluate(fn, expected) { return fn(this, expected); },
  };
  const page = {keyboard: {insertText(text) {
    assert.ok(selected);
    editor.value = text + "x";
  }}};
  await assert.rejects(fillEditor(page, editor, "private"), error => {
    assert.doesNotMatch(error.message, /private/);
    assert.match(error.message, /"observedLength":8/);
    return true;
  });
});

test("a changed or detached textarea stops the click before its sender consumes it", () => {
  const previous = {document: globalThis.document, window: globalThis.window, Element: globalThis.Element};
  let handler, observed;
  globalThis.document = {
    addEventListener(type, fn) { assert.equal(type, "click"); handler = fn; },
    removeEventListener() {},
  };
  globalThis.window = {af195Action: info => { observed = info; }};
  globalThis.Element = class { matches() { return true; } };
  try {
    for (const mode of ["unchanged", "changed", "detached"]) {
      const textarea = {value: "private", isConnected: true};
      assert.ok(guardSenderClick(textarea, "private").afterFill);
      if (mode === "changed") textarea.value += "x";
      if (mode === "detached") textarea.isConnected = false;
      let prevented = false, stopped = false;
      handler({
        composedPath: () => [new Element()],
        preventDefault() { prevented = true; },
        stopImmediatePropagation() { stopped = true; },
      });
      assert.equal(prevented, mode !== "unchanged");
      assert.equal(stopped, prevented);
      assert.equal(observed.atClick, !prevented);
      assert.doesNotMatch(JSON.stringify(observed), /private/);
    }
  } finally {
    for (const [key, value] of Object.entries(previous)) {
      if (value === undefined) delete globalThis[key];
      else globalThis[key] = value;
    }
  }
});
