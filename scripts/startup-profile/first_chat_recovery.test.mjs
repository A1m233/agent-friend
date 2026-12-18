import assert from "node:assert/strict";
import test from "node:test";
import { checkDesktop, observeServiceRecovery, readyDesktop } from "./first_chat_recovery.mjs";
import { checkResult, observeIdleVoice, stageMigration, verifyRestart } from "./first_chat_migration.mjs";

test("legacy status must match the pending operation with no backup or service", () => {
  const state = {
    checking: false, blocked: true, reason: "migration_legacy_unconfirmed", operationId: "op",
    hasBackup: false, canRestore: false,
    services: ["bridge", "voice"].map(service =>
      ({service, hostId: "one", phase: "blocked", instanceId: null, recovering: false})),
  };
  checkDesktop(state, "op");
  assert.throws(() => checkDesktop(state, "stale"));
  assert.throws(() => checkDesktop({...state, hasBackup: true}, "op"));
  assert.throws(() => checkDesktop({...state, canRestore: true}, "op"));
  state.services[0].phase = "ready";
  assert.throws(() => checkDesktop(state, "op"));
  Object.assign(state.services[0], {instanceId: "running", generation: 2});
  Object.assign(state, {blocked: false, reason: null, operationId: null});
  checkDesktop(state, null);
  state.services[1].hostId = "other";
  assert.throws(() => checkDesktop(state, null));
});

test("recovery awaits a ready snapshot from the original shell and fails on a wrong owner", async () => {
  const snapshot = phase => ({
    checking: false, blocked: false, reason: null, operationId: null, hasBackup: false, canRestore: false,
    services: [{service: "bridge", hostId: "current", instanceId: "running", generation: 1, phase},
      {service: "voice", hostId: "current"}],
  });
  const ready = snapshot("ready");
  const states = [snapshot("starting"), ready, ready, snapshot("failed")];
  const page = {evaluate: async () => states.shift()};
  const result = await readyDesktop(page, "current", async read => {
    assert.equal(await read(), null);
    return read();
  });
  assert.equal(result, ready);
  await assert.rejects(readyDesktop(page, "previous", read => read()), assert.AssertionError);
  await assert.rejects(readyDesktop(page, "current", read => read()), assert.AssertionError);
});

test("service recovery checks both generations, the unchanged peer and the original receipt", async () => {
  const config = {processSessionId: "host", previousReceipt: {
    sessionId: "s", messageId: "m", ownerRunId: "r",
  }};
  const ready = (service, n) => ({service, hostId: "host", phase: "ready", generation: n,
    revision: n, bootGeneration: n, instanceId: service + n});
  const run = async (peer = 1, messageId = "m") => {
    const snapshots = [[1, 1], [peer, 2], [2, 2]];
    const observations = [];
    const page = {evaluate: async (_, path) => {
      if (path) {
        assert.equal(path, "bridge/v1/sessions/s/inputs/m");
        return {...config.previousReceipt, accepted: true, messageId};
      }
      const [b, v] = snapshots.shift();
      return {checking: false, blocked: false, reason: null, operationId: null,
        canRestore: false, hasBackup: false, services: [ready("bridge", b), ready("voice", v)]};
    }};
    const lines = {next: async () => ({value: '{"exited":true}'})};
    await observeServiceRecovery(page, config, "bridge", lines,
      (event, state) => observations.push([event, state.instanceId]), fn => fn());
    return observations;
  };
  assert.deepEqual(await run(), [
    ["interruptService", "voice1"], ["serviceRecovered", "voice2"],
    ["interruptService", "bridge1"], ["serviceRecovered", "bridge2"],
  ]);
  await assert.rejects(run(2), assert.AssertionError);
  await assert.rejects(run(1, "other"), assert.AssertionError);
});

test("only preflight the matching isolated export; keep migration code and paths in the page", async t => {
  const calls = [];
  const manifest = {entries: [
    {path: "assets/sessions/original.jsonl", size: 42}, {path: "state/settings.json", size: 10},
  ]};
  const destination = {sessionFileCount: 1, hasMeaningfulData: true, imCredentialCount: 0, managedCredentialCount: 0};
  const staged = {manifest, operationId: "staged", destination};
  const written = {snapshot: {theme: "dark", settingsRevision: 2}, notified: true, applicationFailed: false};
  const outputPath = "isolated-target";
  const args = {source: "package", outputPath, sessionId: "original"};
  const transferCode = "synthetic-secret";
  const invoke = async (name, {payload} = {}) => {
    calls.push(name);
    if (name === "get_migration_inventory") return destination;
    if (name === "get_latest_migration_backup") return null;
    if (name === "export_migration_package") return {manifest, outputPath, transferCode};
    if (name === "set_setting") return written;
    if (name === "get_setting") return written.snapshot;
    if (name === "preflight_migration_package") {
      assert.deepEqual(payload, {inputPath: outputPath, transferCode});
      return staged;
    }
    if (name === "preflight_latest_migration_backup") return staged;
    assert.fail("unexpected write");
  };
  globalThis.window = {__TAURI_INTERNALS__: {invoke}};
  t.after(() => { delete globalThis.window; });
  const proof = {operationId: "staged", entries: 2, revision: undefined};
  assert.deepEqual(await stageMigration(args), {...proof, revision: 2});
  assert.deepEqual(calls.splice(0), ["get_migration_inventory", "get_latest_migration_backup", "export_migration_package",
    "set_setting", "get_setting", "preflight_migration_package"]);
  assert.deepEqual(await stageMigration({...args, source: "backup"}), proof);
  assert.deepEqual(calls.splice(0), ["get_migration_inventory", "preflight_latest_migration_backup"]);
  destination.imCredentialCount = 1;
  assert.equal((await stageMigration(args)).failure, "starting");
  assert.deepEqual(calls.splice(0), ["get_migration_inventory"]);
  destination.imCredentialCount = 0;
  written.notified = false;
  assert.equal((await stageMigration(args)).failure, "destination-marker");
  written.notified = true;
  assert.equal((await stageMigration({...args, sessionId: "other"})).failure, "package-preflight");
  staged.manifest = {...manifest, schemaVersion: 2};
  assert.equal((await stageMigration(args)).failure, "package-preflight");
  window.__TAURI_INTERNALS__.invoke = async () => { throw "migration_failed: " + outputPath + transferCode; };
  assert.deepEqual(await stageMigration(args), {failure: "starting", code: "migration_failed"});
});

test("restart must preserve the commit result, rollback backup and the correct marker", async t => {
  const result = {completedAt: "now", pausedTasks: 0,
    assets: ["sessions", "settings"].map(group => ({group, itemCount: 1, status: "success"}))};
  checkResult(result);
  assert.throws(() => checkResult({...result, assets: []}));
  const backup = {createdAt: "before", source: "beforeMigrationImport", size: 123};
  globalThis.window = {__TAURI_INTERNALS__: {
    invoke: async name => name === "get_last_migration_result" ? result : backup,
  }};
  t.after(() => { delete globalThis.window; });
  const page = {evaluate: async fn => fn()};
  const check = (source, theme, completedAt = "now") =>
    verifyRestart(page, {source, completedAt}, theme, "new", () => {});
  await check("package", "light");
  await check("backup", "dark");
  await assert.rejects(check("backup", "light"));
  await assert.rejects(check("package", "light", "stale"));
  backup.size = 0;
  await assert.rejects(check("package", "light"));
});

test("voice window stays idle and must receive the same broadcast revision and rendered theme", async t => {
  const commands = [];
  const hostId = "owned";
  let theme = "light";
  let listener;
  globalThis.document = {
    visibilityState: "visible", documentElement: {getAttribute: () => theme},
  };
  globalThis.window = {
    __AGENT_FRIEND_LOCAL_SERVICES__: {profileId: "installer-smoke",
      bridge: "http://127.0.0.1:1234", voice: "http://127.0.0.1:1235"},
    __TAURI_INTERNALS__: {
      metadata: {currentWindow: {label: "voice-call"}},
      transformCallback: fn => fn,
      invoke: async (cmd, args) => {
        commands.push(cmd);
        if (cmd === "open_voice_call") return;
        if (cmd === "get_runtime_service_snapshot") return {hostId};
        assert.equal(cmd, "plugin:event|listen");
        assert.equal(args.event, "settings://changed");
        listener = args.handler;
      },
    },
  };
  t.after(() => { delete globalThis.window; delete globalThis.document; });
  const visible = {waitFor: async ({state}) => assert.equal(state, "visible")};
  const voice = {
    url: () => "http://tauri.localhost/voice-call.html",
    getByText: name => { assert.equal(name, "准备拨号"); return visible; },
    getByRole: (role, {name}) => { assert.equal(role, "button"); assert.equal(name, "拨号"); return visible; },
    evaluate: fn => fn(),
    waitForFunction: (fn, value) => assert.ok(fn(value)),
    screenshot: ({path}) => assert.equal(path, "voice-idle.png"),
  };
  const snapshots = [];
  const checkTheme = await observeIdleVoice(
    {url: () => "http://tauri.localhost/chat.html", evaluate: fn => fn()},
    {contexts: () => [{pages: () => [voice]}]},
    {processSessionId: hostId, bridgePort: 1234, voicePort: 1235, voiceScreenshot: "voice-idle.png"},
    fn => fn(), (...args) => snapshots.push(args));
  theme = "dark";
  const snapshot = {theme, settingsRevision: 9};
  window.__AGENT_FRIEND_SETTINGS__ = snapshot;
  await assert.rejects(checkTheme(9));
  listener({payload: {key: "theme", snapshot}});
  await assert.rejects(checkTheme(8));
  await checkTheme(9);
  assert.deepEqual(commands, ["open_voice_call", "get_runtime_service_snapshot", "plugin:event|listen"]);
  assert.deepEqual(snapshots, [["voiceIdle", {hostId, initial: "light", theme, revision: 9, dialVisible: true}]]);
});
