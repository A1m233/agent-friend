import { invoke } from "@tauri-apps/api/core";
import { listen, type UnlistenFn } from "@tauri-apps/api/event";
import type { LocalService } from "@/constants";
import { isTauri } from "@/utils/tauri";

interface ServiceError {
  code: string;
  message: string;
  retryable: boolean;
}

export interface LocalServiceSnapshot {
  service: LocalService;
  phase: "stopped" | "starting" | "ready" | "quiescing" | "stopping" | "blocked" | "unavailable" | "failed";
  hostId: string;
  generation: number;
  bootGeneration?: number;
  revision: number;
  instanceId: string | null;
  operationId: string | null;
  desired: boolean;
  recovering: boolean;
  error: ServiceError | null;
  lastError: ServiceError | null;
}

export type RuntimeStartReason =
  | "controlled_restart"
  | "default_model_changed"
  | "model_provider_changed"
  | "request_settings_changed"
  | "service_recovery";

type Observer = (snapshot: LocalServiceSnapshot) => void;
interface Subscription {
  observers: Set<Observer>;
  registration: Promise<UnlistenFn>;
  read?: Promise<void>;
  beforeRead?: LocalServiceSnapshot;
}

// A snapshot orders notifications and guards a particular action. It never grants
// a future request permission to skip the native supervisor.
const snapshots = new Map<LocalService, LocalServiceSnapshot>();
const subscriptions = new Map<LocalService, Subscription>();
const starting = new Map<LocalService, Promise<LocalServiceSnapshot>>();
const probing = new Map<LocalService, { expected: LocalServiceSnapshot; task: Promise<void> }>();

function accepts(service: LocalService, next: LocalServiceSnapshot): boolean {
  if (next?.service !== service || !next.hostId
      || !Number.isSafeInteger(next.revision) || !Number.isSafeInteger(next.generation)
      || (next.phase === "ready" && !next.instanceId)) return false;
  const current = snapshots.get(service);
  if (!current) return true;
  if (current.hostId !== next.hostId || next.generation < current.generation) return false;
  if (next.revision !== current.revision) return next.revision > current.revision;
  return current.generation === next.generation && current.bootGeneration === next.bootGeneration
    && current.instanceId === next.instanceId && current.operationId === next.operationId
    && current.phase === next.phase;
}

function publish(service: LocalService, next: LocalServiceSnapshot): LocalServiceSnapshot {
  const stream = subscriptions.get(service);
  const earlier = stream?.beforeRead;
  if (stream) stream.beforeRead = undefined;
  // A native reply establishes the host identity. An event may have overtaken
  // that first reply while a new WebView was waiting for its initial snapshot.
  if (earlier && earlier.hostId === next?.hostId && earlier.revision > next.revision) {
    publish(service, earlier);
  }
  if (!accepts(service, next)) throw new Error("本机服务状态已变更，请重新核对。");
  const current = snapshots.get(service);
  const snapshot = current?.revision === next.revision ? current : next;
  snapshots.set(service, snapshot);
  stream?.observers.forEach((notify) => notify(snapshot));
  return snapshot;
}

export async function getLocalServiceSnapshot(service: LocalService): Promise<LocalServiceSnapshot> {
  const value = await invoke<LocalServiceSnapshot>("get_runtime_service_snapshot", { service });
  return publish(service, value);
}

function refresh(service: LocalService, stream: Subscription) {
  if (stream !== subscriptions.get(service) || stream.read) return;
  stream.read = invoke<LocalServiceSnapshot>("get_runtime_service_snapshot", { service }).then((value) => {
    if (subscriptions.get(service) === stream) publish(service, value);
  }).catch(() => {
    // A newer event can supersede this read. Never drop valid state on an error.
  }).finally(() => { stream.read = undefined; });
}

function openSubscription(service: LocalService): Subscription {
  const onFocus = () => refresh(service, stream);
  const registration = listen<LocalServiceSnapshot>("runtime-service://changed", ({ payload }) => {
    if (subscriptions.get(service) !== stream || !accepts(service, payload)) return;
    if (!snapshots.has(service)) {
      if (!stream.beforeRead || stream.beforeRead.revision < payload.revision) stream.beforeRead = payload;
      refresh(service, stream);
      return;
    }
    publish(service, payload);
  }).catch(() => undefined);
  const stream: Subscription = {
    observers: new Set(),
    registration: registration.then((off) => {
      if (subscriptions.get(service) === stream && typeof window !== "undefined") {
        window.addEventListener("focus", onFocus);
      }
      return () => {
        if (typeof window !== "undefined") window.removeEventListener("focus", onFocus);
        off?.();
      };
    }),
  };
  subscriptions.set(service, stream);
  return stream;
}

export function subscribeLocalService(service: LocalService, callback: Observer): () => void {
  if (!isTauri()) return () => {};
  const owner = subscriptions.get(service) ?? openSubscription(service);
  let delivered: number | undefined;
  const notify: Observer = (snapshot) => {
    if (delivered === snapshot.revision) return;
    delivered = snapshot.revision;
    try {
      callback(snapshot);
    } catch (error) {
      console.warn("Local service state listener failed", error);
    }
  };
  owner.observers.add(notify);
  const read = () => refresh(service, owner);
  void owner.registration.then(read);
  return () => {
    if (!owner.observers.delete(notify) || owner.observers.size) return;
    subscriptions.delete(service);
    void owner.registration.then((off) => off());
  };
}

async function start(
  service: LocalService,
  command: "start_runtime_service" | "restart_runtime_service",
  args: { expected?: LocalServiceSnapshot; reason?: RuntimeStartReason; retry?: true },
): Promise<LocalServiceSnapshot> {
  if (args.expected && !accepts(service, args.expected)) {
    throw new Error("本机服务状态已变更，请重新核对。");
  }
  try {
    const value = await invoke<LocalServiceSnapshot>(command, { service, ...args });
    const result = publish(service, value);
    if (result.phase !== "ready") throw new Error("本机服务尚未就绪");
    return result;
  } catch (error) {
    // A failed configuration restart can leave the previous service accepting.
    // Reconcile the display, preserving the original operation's failure.
    await getLocalServiceSnapshot(service).catch(() => {});
    throw error;
  }
}

/** The native supervisor alone owns automatic recovery and retry limits. */
export function ensureLocalServiceReady(service: LocalService): Promise<LocalServiceSnapshot | undefined> {
  if (!isTauri()) return Promise.resolve(undefined);
  const pending = starting.get(service);
  if (pending) return pending;
  const task = start(service, "start_runtime_service", {}).finally(() => {
    if (starting.get(service) === task) starting.delete(service);
  });
  starting.set(service, task);
  return task;
}

/** Recheck the instance that served this request. Never replay the request. */
export function probeLocalService(expected: LocalServiceSnapshot): Promise<void> {
  const { service } = expected;
  if (!isTauri() || !accepts(service, expected)) return Promise.resolve();
  const pending = probing.get(service);
  if (pending?.expected.revision === expected.revision) return pending.task;
  const task = invoke<LocalServiceSnapshot>("probe_runtime_service", { service, expected })
    .then((value) => { publish(service, value); })
    .catch(() => getLocalServiceSnapshot(service).then(() => {}, () => {}))
    .finally(() => {
      if (probing.get(service)?.task === task) probing.delete(service);
    });
  probing.set(service, { expected, task });
  return task;
}

export async function retryLocalService(expected: LocalServiceSnapshot): Promise<void> {
  if (!isTauri()) return;
  await start(expected.service, "start_runtime_service", { retry: true, expected });
}

export async function restartLocalService(
  service: LocalService,
  reason: RuntimeStartReason = "controlled_restart",
  original?: LocalServiceSnapshot,
): Promise<void> {
  if (!isTauri()) return;
  const expected = original ?? await getLocalServiceSnapshot(service);
  await start(service, "restart_runtime_service", { reason, expected });
}

export function resetRuntimeForTests(): void {
  starting.clear();
  probing.clear();
  snapshots.clear();
  for (const stream of subscriptions.values()) void stream.registration.then((off) => off());
  subscriptions.clear();
}
