import assert from "node:assert/strict";

// Never include the raw JSON, text, model configuration or target in a diagnostic.
export function requestMismatch(body, {prompt, target, reference}) {
  const messages = body?.messages;
  const content = messages?.[0]?.content;
  const equal = {
    "messages.length": Array.isArray(messages) && messages.length === 1,
    "messages[0].content": content === prompt,
    "messages[0].role": messages?.[0]?.role === "user",
    "forwardedProps.modelConfig.model": body?.forwardedProps?.modelConfig?.model === reference,
  };
  if (target) equal.threadId = body?.threadId === target;
  const fields = Object.keys(equal).filter(key => !equal[key]);
  if (!fields.length) return null;
  return {
    fields, equal, expectedLength: prompt.length,
    observedLength: typeof content === "string" ? content.length : null,
  };
}

// This function runs in the WebView. Refuse a changed or remounted editor
// synchronously, before the sender's handlers can consume the click.
export function guardSenderClick(textarea, expected) {
  const afterFill = textarea.isConnected && textarea.value === expected;
  if (afterFill) {
    const recordClick = event => {
      if (!event.composedPath().some(el => el instanceof Element && el.matches("t-button.t-chat__input__button"))) return;
      document.removeEventListener("click", recordClick, true);
      const atClick = textarea.isConnected && textarea.value === expected;
      if (!atClick) {
        event.preventDefault();
        event.stopImmediatePropagation();
      }
      window.af195Action({afterFill, atClick, observedLength: textarea.value.length});
    };
    document.addEventListener("click", recordClick, true);
  }
  return {afterFill, observedLength: textarea.value.length};
}

export async function fillEditor(page, editor, prompt) {
  await editor.selectText();
  if (!await editor.evaluate(el => el.matches(":focus"))) throw new Error("sender editor lost focus");
  try {
    await page.keyboard.insertText(prompt);
  } catch {
    throw new Error("failed to insert synthetic input");
  }
  const filled = await editor.evaluate(guardSenderClick, prompt);
  if (!filled.afterFill) {
    throw new Error("unexpected editor value " + JSON.stringify({...filled, expectedLength: prompt.length}));
  }
}

export async function checkPendingBubble(page, prompt) {
  const waiting = page.locator('[data-startup-delivery="waiting"]');
  const bubble = page.locator('.chat-content-surface[data-home="false"] [data-message-id] t-chat-item')
    .getByText(prompt, {exact: true});
  try { await bubble.waitFor({state: "visible"}); }
  catch { throw new Error("expected a single visible optimistic bubble"); }
  const reply = page.locator('[data-startup-reply-waiting] [role="status"]');
  await reply.waitFor({state: "visible"});
  assert.equal(await page.locator("[data-startup-delivery] button").count(), 0);
  assert.equal(await page.getByRole("button", {name: /取消发送|取消原对话发送|停止当前回复|正在停止/}).count(), 0);
  assert.equal(await page.locator("[data-startup-delivery]").count(), 1);
  assert.equal(await page.locator("[data-startup-reply-waiting]").count(), 1);
  assert.equal(await page.getByText(prompt, {exact: true}).count(), 1);
  for (const label of ["就绪后自动发送", "待发送", "正在确认收件"]) {
    assert.equal(await page.getByText(label).count(), 0);
  }
  assert.equal(await page.locator('.chat-content-surface[data-home="true"]').count(), 0);
  const rowId = await waiting.evaluate(el => el.closest("[data-message-id]")?.dataset.messageId);
  assert.ok(rowId, "waiting status must belong to the optimistic message");
  const pendingRow = page.locator("[data-message-id]").filter({hasText: prompt});
  assert.equal(await pendingRow.count(), 1);
  assert.ok(await pendingRow.evaluate((el, id) => el.dataset.messageId === id, rowId),
    "the pending text and waiting status must share a message");
  return rowId;
}
