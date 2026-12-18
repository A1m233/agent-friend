// Run only inside an owned installer-smoke WebView. The transfer code, package
// metadata and raw IPC errors never leave the page.
import assert from "node:assert/strict";

export async function observeIdleVoice(page, browser, config, until, emit) {
  await page.evaluate(() => window.__TAURI_INTERNALS__.invoke("open_voice_call"));
  const voice = await until(() => browser.contexts().flatMap(c => c.pages()).find(p => {
    const url = new URL(p.url());
    return url.origin === new URL(page.url()).origin && url.pathname === "/voice-call.html";
  }), "owned voice WebView");
  await voice.waitForFunction(() => document.visibilityState === "visible" && !!window.__TAURI_INTERNALS__?.invoke);
  const identity = await voice.evaluate(async () => ({
    endpoints: window.__AGENT_FRIEND_LOCAL_SERVICES__,
    label: window.__TAURI_INTERNALS__.metadata.currentWindow.label,
    hostId: (await window.__TAURI_INTERNALS__.invoke("get_runtime_service_snapshot", {service: "voice"})).hostId,
  }));
  assert.equal(identity.label, "voice-call");
  assert.equal(identity.endpoints.profileId, "installer-smoke");
  assert.equal(identity.endpoints.bridge, "http://127.0.0.1:" + config.bridgePort);
  assert.equal(identity.endpoints.voice, "http://127.0.0.1:" + config.voicePort);
  assert.equal(identity.hostId, config.processSessionId);
  const idle = async () => {
    await voice.getByText("准备拨号", {exact: true}).waitFor({state: "visible"});
    await voice.getByRole("button", {name: "拨号", exact: true}).waitFor({state: "visible"});
  };
  await idle();
  const initial = await voice.evaluate(async () => {
    const {invoke, transformCallback} = window.__TAURI_INTERNALS__;
    window.__afVoiceThemeRevision = null;
    const handler = transformCallback(({payload}) => {
      if (payload?.key === "theme" && payload.snapshot?.theme === "dark") {
        window.__afVoiceThemeRevision = payload.snapshot.settingsRevision;
      }
    });
    await invoke("plugin:event|listen", {event: "settings://changed", target: {kind: "Any"}, handler});
    return document.documentElement.getAttribute("theme");
  });
  assert.equal(initial, "light");
  return async revision => {
    await voice.waitForFunction(expected =>
      window.__afVoiceThemeRevision === expected
        && window.__AGENT_FRIEND_SETTINGS__?.theme === "dark"
        && window.__AGENT_FRIEND_SETTINGS__?.settingsRevision >= expected
        && document.documentElement.getAttribute("theme") === "dark"
        && document.documentElement.getAttribute("theme-mode") === "dark"
        && document.visibilityState === "visible", revision);
    await idle();
    await voice.screenshot({path: config.voiceScreenshot});
    emit("voiceIdle", {hostId: identity.hostId, initial, theme: "dark", revision, dialVisible: true});
  };
}

export async function stageMigration({source, outputPath, sessionId}) {
  const {invoke} = window.__TAURI_INTERNALS__;
  let stage = "starting";
  try {
    let staged;
    let revision;
    const inventory = await invoke("get_migration_inventory");
    if (inventory.imCredentialCount !== 0 || inventory.managedCredentialCount !== 0) throw new Error();
    if (source === "package") {
      stage = "export";
      if (await invoke("get_latest_migration_backup")) throw new Error();
      const exported = await invoke("export_migration_package", {payload: {outputPath}});
      if (exported.outputPath !== outputPath || !exported.transferCode || exported.restoreWarning) {
        throw new Error();
      }
      // Distinguish the export from the destination and hence its rollback
      // backup. The synthetic profile starts light, the destination is dark.
      stage = "destination-marker";
      const write = await invoke("set_setting", {payload: {key: "theme", value: "dark"}});
      revision = write.snapshot?.settingsRevision;
      if (write.snapshot?.theme !== "dark" || !Number.isInteger(revision) || revision < 1
          || write.notified !== true || write.applicationFailed !== false) throw new Error();
      const saved = await invoke("get_setting");
      if (saved.theme !== "dark" || saved.settingsRevision < revision) throw new Error();
      stage = "package-preflight";
      staged = await invoke("preflight_migration_package", {
        payload: {inputPath: outputPath, transferCode: exported.transferCode},
      });
      if (JSON.stringify(staged.manifest) !== JSON.stringify(exported.manifest)) throw new Error();
    } else if (source === "backup") {
      stage = "backup-preflight";
      staged = await invoke("preflight_latest_migration_backup");
    } else {
      throw new Error();
    }
    const {entries} = staged.manifest;
    if (!entries.some(e => e.path === "assets/sessions/" + sessionId + ".jsonl" && e.size > 0)
        || !entries.some(e => e.path === "state/settings.json" && e.size > 0)
        || !staged.destination?.sessionFileCount || !staged.destination.hasMeaningfulData
        || staged.destination.imCredentialCount !== 0 || staged.destination.managedCredentialCount !== 0) {
      throw new Error();
    }
    return {operationId: staged.operationId, entries: entries.length, revision};
  } catch (error) {
    return {failure: stage, code: String(error).match(/^[a-z_]{3,80}(?=:|$)/)?.[0] ?? "unconfirmed"};
  }
}

export function checkResult(result) {
  assert.ok(result?.completedAt && Array.isArray(result.assets), "missing migration result");
  assert.equal(result.pausedTasks, 0);
  assert.ok(result.assets.every(a => ["success", "notPresent"].includes(a.status)));
  for (const group of ["settings", "sessions"]) {
    assert.ok(result.assets.some(a => a.group === group && a.status === "success" && a.itemCount > 0));
  }
}

export async function migrate(page, source, config, lines, emit, verifyTheme) {
  const staged = await page.evaluate(stageMigration, {
    source, outputPath: config.transferTarget, sessionId: config.previousReceipt.sessionId,
  });
  if (staged.failure) throw new Error(staged.failure + " failed (" + staged.code + ")");
  assert.match(staged.operationId, /^\d{13}-[0-9a-f]{16}$/);
  if (source === "package") {
    emit("migrationStaged");
    assert.equal(JSON.parse((await lines.next()).value).removed, true);
    await verifyTheme(staged.revision);
  }
  const result = await page.evaluate(async operationId => {
    try {
      return await window.__TAURI_INTERNALS__.invoke("commit_migration_package", {payload: {operationId}});
    } catch (error) {
      return {failure: String(error).match(/^[a-z_]{3,80}(?=:|$)/)?.[0] ?? "unconfirmed"};
    }
  }, staged.operationId);
  if (result.failure) throw new Error(source + " commit failed (" + result.failure + ")");
  checkResult(result);
  return {source, entries: staged.entries, completedAt: result.completedAt, pausedTasks: result.pausedTasks};
}

export async function verifyRestart(page, commit, theme, hostId, emit) {
  const [result, backup] = await page.evaluate(async () => {
    const {invoke} = window.__TAURI_INTERNALS__;
    return [await invoke("get_last_migration_result"), await invoke("get_latest_migration_backup")];
  }).catch(() => { throw new Error("cannot confirm migration result and rollback backup"); });
  checkResult(result);
  assert.equal(result.completedAt, commit.completedAt);
  assert.equal(theme, commit.source === "package" ? "light" : "dark");
  assert.ok(backup?.createdAt && backup.size > 0 && backup.source === "beforeMigrationImport");
  emit("migrationVerified", {source: commit.source, hostId, theme, backupBytes: backup.size});
}
