// Exercise real controls. Only read native state and subscribe to the owner's
// result event: never invoke retry, restore or service control from the probe.
import assert from "node:assert/strict";

async function readDesktop(page) {
  return page.evaluate(async () => {
    const {invoke} = window.__TAURI_INTERNALS__;
    const services = [];
    for (const key of ["bridge", "voice"]) {
      const {service, phase, hostId, generation, bootGeneration, revision, instanceId, recovering} =
        await invoke("get_runtime_service_snapshot", {service: key});
      services.push({service, phase, hostId, generation, bootGeneration, revision, instanceId, recovering});
    }
    const {checking, blocked, reason, operationId, restoreToken, backup} =
      await invoke("get_migration_recovery_status");
    return {services, checking, blocked, reason, operationId,
      canRestore: restoreToken !== null, hasBackup: backup !== null};
  });
}

export function checkDesktop(state, operationId) {
  assert.equal(state.checking, false);
  assert.equal(state.blocked, !!operationId);
  assert.equal(state.reason, operationId ? "migration_legacy_unconfirmed" : null);
  assert.equal(state.operationId, operationId);
  assert.equal(state.canRestore, false);
  assert.equal(state.hasBackup, false);
  const [bridge, voice] = state.services;
  assert.equal(bridge.service, "bridge");
  assert.equal(voice.service, "voice");
  assert.ok(bridge.hostId && bridge.hostId === voice.hostId);
  if (operationId) {
    for (const service of state.services) {
      assert.ok(["blocked", "stopped"].includes(service.phase));
      assert.equal(service.instanceId, null);
      assert.equal(service.recovering, false);
    }
  } else {
    assert.equal(bridge.phase, "ready");
    assert.ok(bridge.instanceId && bridge.generation > 0);
  }
}

export async function observeBlocked(page, {recoveryOperation, screenshot}, emit) {
  assert.match(recoveryOperation, /^\d{13}-[0-9a-f]{16}$/);
  // The native shell must bring the chat window forward on its own.
  await page.waitForFunction(() => document.visibilityState === "visible");
  const retry = page.getByRole("button", {name: "重新核对", exact: true});
  const inspect = async step => {
    await page.getByText("本机数据恢复", {exact: true}).waitFor({state: "visible"});
    await page.getByText("迁移记录 " + recoveryOperation, {exact: true}).waitFor({state: "visible"});
    await page.getByRole("alert").filter({hasText: "旧版记录无法确认是否已回滚"}).waitFor();
    await retry.waitFor({state: "visible"});
    assert.ok(await retry.isEnabled());
    assert.equal(await page.getByRole("button", {name: /从此备份恢复|新对话/}).count(), 0);
    assert.equal(await page.locator("textarea:visible").count(), 0);
    const state = await readDesktop(page);
    checkDesktop(state, recoveryOperation);
    emit("recoveryObservation", {step, ...state});
    return state;
  };
  const before = await inspect("blocked");
  await page.evaluate(async () => {
    const {invoke, transformCallback} = window.__TAURI_INTERNALS__;
    window.__afRecoveryRechecks = 0;
    const handler = transformCallback(() => { window.__afRecoveryRechecks++; });
    await invoke("plugin:event|listen", {
      event: "migration://recovery-required", target: {kind: "Any"}, handler,
    });
  });
  await retry.click();
  await page.waitForFunction(() => window.__afRecoveryRechecks > 0);
  await page.waitForFunction(() => !document.querySelector("button:disabled"));
  const after = await inspect("rechecked");
  assert.equal(after.services[0].hostId, before.services[0].hostId);
  await page.screenshot({path: screenshot});
}

export async function readyDesktop(page, hostId, until) {
  // Await the native read before testing the phase. Check the very same
  // snapshot we observed, including the shell that owns the WebView.
  return until(async () => {
    const state = await readDesktop(page);
    const [bridge] = state.services;
    assert.equal(bridge.hostId, hostId);
    if (!state.blocked && ["stopped", "starting"].includes(bridge.phase)) return null;
    checkDesktop(state, null);
    return state;
  }, "ready Bridge in the recovered shell");
}

async function checkReceipt(page, bridge, previousReceipt) {
  const url = bridge + "/v1/sessions/" + encodeURIComponent(previousReceipt.sessionId)
    + "/inputs/" + encodeURIComponent(previousReceipt.messageId);
  const receipt = await page.evaluate(async path => (await fetch(path)).json(), url);
  assert.equal(receipt.accepted, true);
  for (const key of ["sessionId", "ownerRunId", "messageId"]) assert.equal(receipt[key], previousReceipt[key]);
}

export async function observeServiceRecovery(page, config, bridge, lines, emit, until) {
  const bothReady = async (previous = null) => {
    const state = await readDesktop(page);
    assert.equal(state.blocked, false);
    for (const service of state.services) {
      assert.equal(service.hostId, config.processSessionId);
      if (service.phase !== "ready" || service.recovering) return null;
      assert.ok(service.instanceId && service.bootGeneration > 0);
      if (service.instanceId === previous?.instanceId) return null;
    }
    checkDesktop(state, null);
    return state.services;
  };
  let pair = await until(bothReady, "both services ready");
  for (const index of [1, 0]) {
    const original = pair[index];
    emit("interruptService", original);
    assert.equal(JSON.parse((await lines.next()).value).exited, true);
    const next = await until(() => bothReady(original), "automatic service recovery");
    assert.equal(next[index].service, original.service);
    assert.equal(next[index].bootGeneration, original.bootGeneration + 1);
    assert.ok(next[index].revision > original.revision);
    assert.equal(next[1 - index].instanceId, pair[1 - index].instanceId);
    await checkReceipt(page, bridge, config.previousReceipt);
    emit("serviceRecovered", next[index]);
    pair = next;
  }
}

export async function observeHealthy(page, {previousReceipt, screenshot}, bridge, emit, restarted, hostId, until) {
  await page.evaluate(() => window.__TAURI_INTERNALS__.invoke("open_chat"));
  await page.waitForFunction(() => document.visibilityState === "visible");
  const desktop = await readyDesktop(page, hostId, until);
  await checkReceipt(page, bridge, previousReceipt);
  emit("previousReceiptVerified");
  if (restarted) return;
  await page.getByRole("button", {name: "设置", exact: true}).click();
  await page.getByRole("button", {name: "数据与迁移", exact: true}).click();
  await page.getByText("还没有回滚备份。", {exact: true}).waitFor({state: "visible"});
  for (const name of ["生成迁移包", "检查并恢复"]) {
    const button = page.getByRole("button", {name, exact: true});
    await button.waitFor({state: "visible"});
    assert.ok(await button.isEnabled());
  }
  const state = await readDesktop(page);
  checkDesktop(state, null);
  assert.equal(state.services[0].hostId, desktop.services[0].hostId);
  assert.equal(state.services[0].instanceId, desktop.services[0].instanceId);
  await page.screenshot({path: screenshot});
  emit("recoveryObservation", {step: "settings", ...state});
}
