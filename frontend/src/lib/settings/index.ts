import { useCallback, useEffect, useState } from "react";
import { invoke } from "@tauri-apps/api/core";
import { listen, type UnlistenFn } from "@tauri-apps/api/event";
import { toast } from "sonner";
import { DEFAULT_AVATAR_MODEL_ID } from "@/avatar-models";
import { syncDocumentTheme } from "@/lib/settings/theme";
import { beginUpdateBlocker } from "@/lib/app-updates/windowBlockers";

export type ThemeMode = "light" | "dark";
export type BackgroundOnlinePolicy = "followSystem" | "pluggedIn" | "always";
export type ReminderNotificationMode = "smart" | "all";
export type NotificationCompletionMode = "never" | "whenNotViewing" | "always";
export type NotificationSound = { kind: "default" } | { kind: "custom"; assetId: string; name: string };

export function isNotificationSound(value: unknown): value is NotificationSound {
  if (!value || typeof value !== "object") return false;
  const sound = value as Record<string, unknown>;
  return sound.kind === "default" || (sound.kind === "custom"
    && typeof sound.assetId === "string" && /^[a-f0-9]{64}\.(mp3|wav)$/.test(sound.assetId)
    && typeof sound.name === "string" && sound.name.length > 0);
}
export type DeepseekModel =
  | "deepseek/deepseek-v4-flash"
  | "deepseek/deepseek-v4-pro";
export type ModelProvider = "deepseek" | "kimi" | "openrouter" | "custom";
export interface ModelSelection {
  provider: ModelProvider;
  model: string;
  reasoningPreset?: string;
}
export type AvatarModelId = string;
export type PetAvatarSize = "normal" | "mini";
type LegacyPetDisplayMode = "normal" | "edgeRecall";

export interface CustomConnection {
  imageModel?: string;
  id: string;
  name: string;
  baseUrl: string;
  protocol: "chat_completions" | "responses";
  responsesTransport?: "auto" | "http";
  credentialRevision: string;
  models: { id: string; name: string; contextWindow: number }[];
}
export interface ModelConnections {
  revision: number;
  connections: CustomConnection[];
}

export interface Settings {
  onboardingCompleted: boolean;
  onboardingDismissed: boolean;
  companionshipLimits: {
    interval_minutes: number;
    minimum_interval_minutes: number;
  };
  imReplyStyle: "natural" | "original";
  authorizationMode: "auto_review" | "full_access";
  authorizationPolicyVersion: number;
  modelConnections: ModelConnections;
  theme: ThemeMode;
  backgroundOnlinePolicy: BackgroundOnlinePolicy;
  appAutoUpdate: boolean;
  appUpdateNotify: boolean;
  reminderNotificationMode: ReminderNotificationMode;
  notificationCompletionMode: NotificationCompletionMode;
  notificationNeedsActionEnabled: boolean;
  notificationFailureEnabled: boolean;
  notificationSoundEnabled: boolean;
  notificationSound: NotificationSound;
  voiceTunnelConsentAccepted: boolean;
  immersiveMode: boolean;
  displayRecoveryProtectionEnabled: boolean;
  chatModel: ModelSelection;
  memoryModel: ModelSelection;
  avatarModelId: AvatarModelId;
  petAvatarSize: PetAvatarSize;
  petActionBarPage: number;
  avatarModelScalePercents: Record<string, number>;
  petMiniScalePercent: number;
  /** Zero opts out of limiting visible frames. Hidden pets still pause. */
  petFrameRateLimit: number;
}

export const DEFAULT_SETTINGS: Settings = {
  onboardingCompleted: false,
  onboardingDismissed: false,
  companionshipLimits: { interval_minutes: 60, minimum_interval_minutes: 10 },
  imReplyStyle: "natural",
  authorizationMode: "auto_review",
  authorizationPolicyVersion: 0,
  modelConnections: { revision: 0, connections: [] },
  theme: "light",
  backgroundOnlinePolicy: "followSystem",
  appAutoUpdate: false,
  appUpdateNotify: true,
  reminderNotificationMode: "smart",
  notificationCompletionMode: "whenNotViewing",
  notificationNeedsActionEnabled: true,
  notificationFailureEnabled: true,
  notificationSoundEnabled: true,
  notificationSound: { kind: "default" },
  voiceTunnelConsentAccepted: false,
  immersiveMode: true,
  displayRecoveryProtectionEnabled: false,
  chatModel: { provider: "deepseek", model: "deepseek/deepseek-flash" },
  memoryModel: { provider: "deepseek", model: "deepseek/deepseek-flash", reasoningPreset: "max" },
  avatarModelId: DEFAULT_AVATAR_MODEL_ID,
  petAvatarSize: "normal",
  petActionBarPage: 0,
  avatarModelScalePercents: {},
  petMiniScalePercent: 50,
  petFrameRateLimit: 60,
};

export function isPetFrameRateLimit(value: number): boolean {
  return Number.isInteger(value) && value >= 0 && value <= 0xffff_ffff;
}

export const AVATAR_MODEL_SCALE_MIN_PERCENT = 50;
export const AVATAR_MODEL_SCALE_MAX_PERCENT = 200;
export const PET_MINI_SCALE_MIN_PERCENT = 25;
export const PET_MINI_SCALE_MAX_PERCENT = 75;
export const AVATAR_SCALE_STEP_PERCENT = 1;

export function getAvatarModelScalePercent(
  scales: Readonly<Record<string, number>>,
  modelId: string,
): number {
  const value = scales[modelId] ?? 100;
  return Math.min(
    AVATAR_MODEL_SCALE_MAX_PERCENT,
    Math.max(AVATAR_MODEL_SCALE_MIN_PERCENT, value),
  );
}

const EVENT_CHANGED = "settings://changed";

type SettingsSnapshotPayload = Partial<Settings> & {
  settingsRevision?: number;
  deepseekModel?: DeepseekModel;
  deepseekMemoryModel?: DeepseekModel;
  petDisplayMode?: LegacyPetDisplayMode;
};

declare global {
  interface Window {
    __AGENT_FRIEND_SETTINGS__?: SettingsSnapshotPayload;
  }
}

function normalizeSettingsSnapshot(
  payload?: SettingsSnapshotPayload,
): Settings {
  const { petDisplayMode, deepseekModel, deepseekMemoryModel, settingsRevision: _revision, ...current } =
    payload ?? {};
  const settings = { ...DEFAULT_SETTINGS, ...current };
  if (!isPetFrameRateLimit(settings.petFrameRateLimit)) {
    settings.petFrameRateLimit = DEFAULT_SETTINGS.petFrameRateLimit;
  }
  if (!["auto_review", "full_access"].includes(settings.authorizationMode)) {
    settings.authorizationMode = "auto_review";
  }
  if (
    !Number.isInteger(settings.petActionBarPage) ||
    settings.petActionBarPage < 0 ||
    settings.petActionBarPage > 0xffff_ffff
  ) {
    settings.petActionBarPage = DEFAULT_SETTINGS.petActionBarPage;
  }
  if (
    settings.reminderNotificationMode !== "smart" &&
    settings.reminderNotificationMode !== "all"
  ) {
    settings.reminderNotificationMode = "smart";
  }
  if (!payload?.chatModel && deepseekModel) {
    settings.chatModel = { provider: "deepseek", model: deepseekModel };
  }
  if (
    !["never", "whenNotViewing", "always"].includes(
      settings.notificationCompletionMode,
    )
  ) {
    settings.notificationCompletionMode =
      DEFAULT_SETTINGS.notificationCompletionMode;
  }
  for (const key of [
    "appAutoUpdate",
    "appUpdateNotify",
    "notificationNeedsActionEnabled",
    "notificationFailureEnabled",
    "notificationSoundEnabled",
  ] as const) {
    if (typeof settings[key] !== "boolean")
      settings[key] = DEFAULT_SETTINGS[key];
  }
  if (!isNotificationSound(settings.notificationSound))
    settings.notificationSound = { kind: "default" };
  if (!payload?.memoryModel && deepseekMemoryModel) {
    settings.memoryModel = {
      provider: "deepseek",
      model: deepseekMemoryModel,
    };
  }
  if (!payload?.petAvatarSize && petDisplayMode === "edgeRecall") {
    settings.petAvatarSize = "mini";
  }
  return settings;
}

type NativeSnapshot = Settings & { settingsRevision?: number };
type Change = { key: string; value: unknown; snapshot?: NativeSnapshot };
type WriteReceipt = { snapshot: NativeSnapshot; notified: boolean; applicationFailed: boolean };

const observers = new Set<(settings: Settings) => void>();
const pending = new Map<keyof Settings, { value: Settings[keyof Settings]; preview: boolean }>();
let cacheWrites = 0;

/** Do not use optimistic controls as evidence for authorizing another operation. */
export function getCommittedSettingsSnapshot(): Settings {
  return normalizeSettingsSnapshot(typeof window === "undefined" ? undefined : window.__AGENT_FRIEND_SETTINGS__);
}

function revision(): number | undefined {
  return window.__AGENT_FRIEND_SETTINGS__?.settingsRevision;
}

/** Optimistic writes are a window-local overlay. They never replace the confirmed baseline. */
export function getSettingsSnapshot(): Settings {
  const snapshot = getCommittedSettingsSnapshot();
  for (const [key, { value, preview }] of pending) {
    if (preview) Object.assign(snapshot, { [key]: value });
  }
  return snapshot;
}

function notifyObservers() {
  const settings = getSettingsSnapshot();
  syncDocumentTheme(settings.theme);
  for (const update of observers) update(settings);
}

function replaceSettingsCache(snapshot: NativeSnapshot, changedKey?: string) {
  const received = snapshot.settingsRevision;
  const current = revision();
  if (current !== undefined && (received === undefined || received <= current)) return;
  const previous = getCommittedSettingsSnapshot();
  const next = normalizeSettingsSnapshot(snapshot);
  // Avoid resetting another panel's model draft when only a simple preference changed.
  for (const key of Object.keys(DEFAULT_SETTINGS) as (keyof Settings)[]) {
    if (typeof next[key] === "object" && JSON.stringify(previous[key]) === JSON.stringify(next[key])) {
      Object.assign(next, { [key]: previous[key] });
    }
  }
  // A later confirmed value must be visible even if an earlier command's IPC
  // response is delayed indefinitely. Keep unrelated previews in place.
  for (const [key, write] of pending) {
    if (key === changedKey || previous[key] !== next[key]) write.preview = false;
  }
  window.__AGENT_FRIEND_SETTINGS__ = { ...next, settingsRevision: received };
  cacheWrites += 1;
  notifyObservers();
}

/** 兼容旧调用名；新代码优先用 getSettingsSnapshot 表达"当前快照"。 */
export function getInitialSettings(): Settings {
  return getSettingsSnapshot();
}

export function applySettingCache<K extends keyof Settings>(key: K, value: Settings[K]): void {
  window.__AGENT_FRIEND_SETTINGS__ = { ...window.__AGENT_FRIEND_SETTINGS__, [key]: value };
  cacheWrites += 1;
  notifyObservers();
}

export async function refreshSettings(current = () => true): Promise<boolean> {
  for (let attempt = 0; attempt < 3; attempt += 1) {
    const beforeRead = cacheWrites;
    try {
      const snapshot = await invoke<NativeSnapshot>("get_setting");
      if (!current()) return false;
      if (!snapshot || typeof snapshot !== "object" || !snapshot.theme) return false;
      // Old shells only supplied unversioned key/value events.
      if (snapshot.settingsRevision === undefined && beforeRead !== cacheWrites) continue;
      replaceSettingsCache(snapshot);
      return true;
    } catch (error) {
      console.warn("current settings unavailable; using cached bootstrap settings", error);
      return false;
    }
  }
  console.warn("settings changed during bootstrap; retaining the latest received cache");
  return false;
}

interface SettingsSubscription {
  users: number;
  ready: Promise<UnlistenFn>;
  stop?: UnlistenFn;
}

let subscription: SettingsSubscription | undefined;

/** Page bootstrap and standalone controls share one native subscription per WebView. */
export function subscribeSettings() {
  if (!subscription) {
    const owner: SettingsSubscription = {
      users: 0,
      ready: listen<Change>(EVENT_CHANGED, ({ payload }) => {
        if (subscription !== owner) return;
        if (payload.snapshot) {
          replaceSettingsCache(payload.snapshot, payload.key);
        } else if (revision() === undefined && Object.hasOwn(DEFAULT_SETTINGS, payload.key)) {
          applySettingCache(payload.key as keyof Settings, payload.value as Settings[keyof Settings]);
        }
      }),
    };
    subscription = owner;
    void owner.ready.then((stop) => {
      if (subscription !== owner) stop();
      else owner.stop = stop;
    }, () => {
      if (subscription === owner) subscription = undefined;
    });
  }
  const current = subscription;
  current.users += 1;
  return {
    ready: current.ready,
    dispose() {
      if (--current.users !== 0 || subscription !== current) return;
      subscription = undefined;
      current.stop?.();
    },
  };
}

export async function setSetting<K extends keyof Settings>(key: K, next: Settings[K]): Promise<void> {
  const write = { value: next, preview: true };
  const beforeWrite = cacheWrites;
  pending.set(key, write);
  notifyObservers();
  const done = beginUpdateBlocker();
  try {
    const result = await invoke<WriteReceipt | null>("set_setting", { payload: { key, value: next } });
    if (result?.snapshot) {
      replaceSettingsCache(result.snapshot);
      if (pending.get(key) === write && result.snapshot.settingsRevision === revision()) {
        if (result.applicationFailed) toast.warning("设置已保存，当前窗口未能应用更改");
        else if (!result.notified) toast.warning("设置已保存，部分窗口可能尚未同步");
      }
    } else if (pending.get(key) === write && beforeWrite === cacheWrites && revision() === undefined) {
      applySettingCache(key, next);
    }
  } catch (error) {
    if (pending.get(key) === write) {
      const verified = await refreshSettings(() => pending.get(key) === write);
      // A lost IPC response does not establish failure. Explicit command rejections
      // (including a maintenance refusal) must still reach the original caller.
      if (verified && error instanceof Error && cacheWrites !== beforeWrite
        && JSON.stringify(getCommittedSettingsSnapshot()[key]) === JSON.stringify(next)) return;
    }
    throw error;
  } finally {
    done();
    if (pending.get(key) === write) {
      pending.delete(key);
      notifyObservers();
    }
  }
}

/** React controls and long-lived renderers share the same native subscription. */
export function observeSettings(update: (settings: Settings) => void): () => void {
  const listener = subscribeSettings();
  const observer = (settings: Settings) => update(settings);
  observers.add(observer);
  void listener.ready.catch((error) => console.warn("setting subscription unavailable", error));
  const dispose = () => {
    if (observers.delete(observer)) listener.dispose();
  };
  try {
    observer(getSettingsSnapshot());
  } catch (error) {
    dispose();
    throw error;
  }
  return dispose;
}

export function useSetting<K extends keyof Settings>(
  key: K,
): [Settings[K], (next: Settings[K]) => Promise<void>, (confirmed: Settings[K]) => void] {
  const [value, setValueState] = useState<Settings[K]>(() => getSettingsSnapshot()[key]);
  useEffect(() => observeSettings((settings) => setValueState(settings[key])), [key]);

  const setValue = useCallback(async (next: Settings[K]) => {
    try {
      await setSetting(key, next);
    } catch (error) {
      if (error === "data_maintenance_in_progress" || error === "data_maintenance_busy") {
        toast.error("正在维护本机数据，请稍后再保存设置");
      } else {
        toast.error(error instanceof Error ? "设置保存结果未确认" : "设置保存失败", { description: String(error) });
      }
    }
  }, [key]);

  // Domain commands return a value without a revision. An older reply must not
  // override a later selection made in another window.
  const acceptConfirmed = useCallback((confirmed: Settings[K]) => {
    if (revision() !== undefined) void refreshSettings();
    else applySettingCache(key, confirmed);
  }, [key]);

  return [value, setValue, acceptConfirmed];
}
