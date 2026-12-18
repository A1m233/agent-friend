// Real WebView input for an owned, isolated installer-smoke shell.
import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { writeSync } from "node:fs";
import { createInterface } from "node:readline";
import { setTimeout as wait } from "node:timers/promises";
import { observePet } from "./pet_surface.mjs";
import { observeBlocked, observeHealthy, observeServiceRecovery } from "./first_chat_recovery.mjs";
import { migrate, verifyRestart, observeIdleVoice } from "./first_chat_migration.mjs";
import { checkPendingBubble, fillEditor, requestMismatch } from "./first_chat_checks.mjs";

const require = createRequire(new URL("../../frontend/package.json", import.meta.url));
const { chromium } = require("playwright");
const emit = (event, details = {}) => writeSync(1, JSON.stringify({ event, ...details }) + "\n");
const lines = createInterface({ input: process.stdin })[Symbol.asyncIterator]();
emit("observerReady");
const config = JSON.parse((await lines.next()).value);
const { cdp, bridgePort, voicePort, prompt, target, scenario, reference, modelBase, screenshot } = config;
const bridge = "http://127.0.0.1:" + bridgePort;
const voice = "http://127.0.0.1:" + voicePort;
let deadline = Date.now() + 180_000;
async function until(operation, description) {
  while (Date.now() < deadline) {
    const value = await operation();
    if (value) return value;
    await wait(50);
  }
  throw new Error("timeout: " + description);
}
function chatPage(page) {
  const url = new URL(page.url());
  return [ "http://tauri.localhost", "https://tauri.localhost" ].includes(url.origin)
    && url.pathname === "/chat.html";
}
const connect = () => chromium.connectOverCDP("http://127.0.0.1:" + cdp);
let browser = await connect();
const recovery = scenario === "legacy-recovery" || scenario === "recovery-healthy";
const pet = recovery ? null : observePet(browser, {bridge, voice, path: config.petScreenshot}, emit);
let inspectedPage;
let editorMatches;
async function observe(hostId = config.processSessionId, priorCommit = null) {
  const page = await until(() => browser.contexts().flatMap(c => c.pages()).find(chatPage), "chat WebView");
  inspectedPage = page;
  page.setDefaultTimeout(140_000);
  let submits = 0;
  let checks = 0;
  let violation;
  let receipt;
  const optimistic = scenario === "optimistic-new" || scenario === "optimistic-restore";
  const restore = scenario === "restore" || scenario === "optimistic-restore";
  let blockHealth = optimistic;
  const watched = new Set(["/ag-ui/input", "/ag-ui/input/targeted", "/ag-ui/input/targeted/receipt"]);
  await page.route(url => url.origin === bridge && watched.has(url.pathname), async route => {
    const request = route.request();
    if (request.method() !== "POST") return route.continue();
    let mismatch;
    try { mismatch = requestMismatch(request.postDataJSON(), config); }
    catch { mismatch = {fields: ["request.json"]}; }
    const operation = new URL(request.url()).pathname;
    if (mismatch || blockHealth || !editorMatches?.atClick || violation) {
      violation ??= "unexpected chat request " + JSON.stringify({operation, ...mismatch, editorMatches, blockHealth});
      return route.abort();
    }
    if (operation.endsWith("/receipt")) checks++;
    else { submits++; emit("inputPost", { count: submits }); }
    return route.continue();
  });
  page.on("response", async response => {
    try {
      const url = new URL(response.url());
      if (url.origin !== bridge || !watched.has(url.pathname)
          || response.request().method() !== "POST") return;
      if (!response.ok()) {
        process.stderr.write(JSON.stringify({ operation: url.pathname, httpStatus: response.status() }) + "\n");
        return;
      }
      const ack = await response.json();
      const body = response.request().postDataJSON();
      assert.equal(ack.accepted, true);
      assert.equal(ack.sessionId, body.threadId);
      assert.equal(ack.messageId, body.messages[0].id);
      assert.ok(ack.ownerRunId);
      if (!receipt) {
        receipt = { sessionId: ack.sessionId, messageId: ack.messageId, ownerRunId: ack.ownerRunId };
        emit("durableReceipt", { receipt });
      }
    } catch { violation ??= "response does not confirm the submitted message"; }
  });
  if (blockHealth) {
    await page.route(bridge + "/healthz", async route => {
      await until(() => !blockHealth, "release optimistic send fixture");
      await route.continue().catch(() => {});
    });
    // Exercise the normal preparation period deterministically in a separate,
    // untimed sample. Never intercept submission responses.
    await page.reload({ waitUntil: "domcontentloaded" });
  }
  await page.waitForFunction(() => !!window.__TAURI_INTERNALS__?.invoke);
  const identity = await page.evaluate(() => ({
    endpoints: window.__AGENT_FRIEND_LOCAL_SERVICES__, settings: window.__AGENT_FRIEND_SETTINGS__,
  }));
  assert.equal(identity.endpoints.profileId, "installer-smoke");
  assert.equal(identity.endpoints.bridge, bridge);
  assert.equal(identity.endpoints.voice, voice);
  assert.equal(identity.settings.chatModel.model, reference);
  assert.equal(identity.settings.memoryModel.model, reference);
  assert.equal(identity.settings.modelConnections.connections.length, 1);
  assert.equal(identity.settings.modelConnections.connections[0].baseUrl, modelBase);
  if (recovery) {
    const host = await page.evaluate(async () =>
      (await window.__TAURI_INTERNALS__.invoke("get_runtime_service_snapshot", {service: "bridge"})).hostId);
    assert.ok(host && host === hostId, "WebView does not belong to the verified shell");
    if (scenario === "legacy-recovery") {
      await observeBlocked(page, config, emit);
    } else {
      await observeHealthy(page, config, bridge, emit, !!priorCommit, hostId, until);
      if (config.checkServices && !priorCommit) {
        await observeServiceRecovery(page, config, bridge, lines, emit, until);
      }
      if (priorCommit) {
        await verifyRestart(page, priorCommit, identity.settings.theme, hostId, emit);
      }
      if (config.transferTarget && priorCommit?.source !== "backup") {
        if (violation) throw new Error(violation);
        assert.equal(identity.settings.theme, "light");
        const source = priorCommit ? "backup" : "package";
        const verifyTheme = source === "package"
          ? await observeIdleVoice(page, browser, config, until, emit)
          : null;
        const commit = await migrate(page, source, config, lines, emit, verifyTheme);
        if (violation) throw new Error(violation);
        emit("migrationCommit", commit);
        await browser.close();
        const next = JSON.parse((await lines.next()).value);
        assert.ok(next.hostId && next.hostId !== hostId, "unconfirmed migration restart");
        deadline = Date.now() + 180_000;
        browser = await connect();
        return observe(next.hostId, commit);
      }
    }
    if (violation) throw new Error(violation);
    emit("finished", {submits, checks});
    return;
  }
  await page.evaluate(() => window.__TAURI_INTERNALS__.invoke("open_chat"));
  await page.waitForFunction(() => document.visibilityState === "visible");
  emit("chatVisible");
  if (!restore) {
    await page.getByRole("button", {name: "新对话", exact: true}).first().click();
  }
  const editor = page.locator("textarea:visible").first();
  await editor.waitFor({ state: "visible" });
  await until(async () => await editor.isEditable(), "editor editable");
  emit("editorUsable");
  if (restore) {
    const saved = await page.evaluate(() => window.__TAURI_INTERNALS__.invoke("get_chat_ui_persistence"));
    assert.equal(saved.lastChatSessionId, target);
    // Wait only for the original target. The old shell exposes restored, visible
    // message rows; new shells advertise their frozen target before history arrives.
    await until(async () => (await page.locator(`[data-startup-target="existing"][data-startup-target-session-id="${target}"]`).count())
      || (await page.locator(".chat-content-surface[data-home='false'] [data-message-id]").count()), "restored target");
  }
  const button = page.locator("t-button.t-chat__input__button button:visible").first();
  // Playwright waits for enabled state. Use the browser's actual click event as
  // the action timestamp, so baseline disabled-button time stays observable.
  await page.exposeFunction("af195Action", matches => {
    editorMatches = {afterFill: matches.afterFill === true, atClick: matches.atClick === true};
    if (!editorMatches.atClick) {
      violation ??= "unexpected editor value at click " + JSON.stringify({
        ...editorMatches, expectedLength: prompt.length, observedLength: matches.observedLength,
      });
      return;
    }
    emit("sendAction", {editorMatches});
  });
  await fillEditor(page, editor, prompt);
  emit("firstSendAttempt");
  await button.click();
  await until(() => { if (violation) throw new Error(violation); return editorMatches; }, "verified click");
  let optimisticId;
  if (optimistic) {
    optimisticId = await checkPendingBubble(page, prompt);
    emit("pendingBubble");
    await page.screenshot({ path: screenshot });
    if (violation) throw new Error(violation);
    assert.equal(submits, 0);
    assert.equal(checks, 0);
    assert.equal(receipt, undefined);
    blockHealth = false;
  }
  {
    await until(() => { if (violation) throw new Error(violation); return receipt; }, "durable receipt");
    if (optimistic) assert.ok(receipt.messageId === optimisticId, "optimistic message identity changed");
    const get = async path => page.evaluate(async url => {
      const response = await fetch(url);
      return { status: response.status, body: response.ok ? await response.json() : null };
    }, bridge + path);
    const lookup = async event => {
      const response = await get("/v1/sessions/" + encodeURIComponent(receipt.sessionId)
        + "/inputs/" + encodeURIComponent(receipt.messageId));
      emit(event, { status: response.status });
      if (response.status === 200) {
        assert.equal(response.body?.accepted, true);
        for (const key of ["sessionId", "messageId", "ownerRunId"]) {
          assert.equal(response.body[key], receipt[key]);
        }
      }
      return response.status;
    };
    // Keep the first observation, even when a concurrent append makes the
    // version temporarily unavailable. Never retry the POST in this probe.
    const initialStatus = await lookup("initialReceiptRead");
    const run = await until(async () => {
      const { body: snapshot } = await get("/v1/runs/" + encodeURIComponent(receipt.ownerRunId));
      return snapshot?.status === "terminal" ? snapshot : null;
    }, "terminal run");
    assert.equal(run.outcome, "completed");
    assert.equal(await lookup("terminalReceiptRead"), 200);
    assert.ok([200, 503].includes(initialStatus), "unexpected initial receipt status " + initialStatus);
    assert.equal(submits, 1);
    if (optimistic) {
      await page.waitForFunction(() => !document.querySelector("[data-startup-delivery], [data-startup-reply-waiting]"));
      const rows = page.locator("[data-message-id]").filter({hasText: prompt});
      await until(async () => (await rows.count()) === 1, "single accepted message");
      assert.ok(await rows.evaluate((el, id) => el.dataset.messageId === id, optimisticId),
        "accepted row identity differs from optimistic message");
      emit("optimisticAccepted");
    }
    await until(async () => (await page.evaluate(() =>
      window.__TAURI_INTERNALS__.invoke("get_chat_ui_persistence"))).lastChatSessionId === receipt.sessionId, "remember accepted session");
  }
  if (config.previousReceipt) {
    const prior = config.previousReceipt;
    const restored = await page.evaluate(async url => (await fetch(url)).json(),
      bridge + "/v1/sessions/" + encodeURIComponent(prior.sessionId) + "/inputs/" + encodeURIComponent(prior.messageId));
    assert.equal(restored.accepted, true);
    assert.equal(restored.messageId, prior.messageId);
    assert.equal(restored.ownerRunId, prior.ownerRunId);
    emit("previousReceiptVerified");
  }
  if (violation) throw new Error(violation);
  const avatar = await pet.finish();
  emit("petObservation", { avatar });
  emit("finished", { submits, checks });
}
try {
  await observe();
} catch (error) {
  if (inspectedPage && !inspectedPage.isClosed()) {
    const state = await inspectedPage.evaluate(() => ({
      connection: document.querySelector("[data-connection]")?.getAttribute("data-connection"),
      delivery: document.querySelector("[data-startup-delivery]")?.getAttribute("data-startup-delivery"),
      startupTarget: document.querySelector("[data-startup-target]")?.getAttribute("data-startup-target"),
    })).catch(() => null);
    process.stderr.write(JSON.stringify({ scenario, state, editorMatches }) + "\n");
  }
  throw error;
} finally {
  pet?.stop();
  // The Python owner closes the shell using its verified executable and PID.
  await browser.close();
  process.stdin.destroy();
}
