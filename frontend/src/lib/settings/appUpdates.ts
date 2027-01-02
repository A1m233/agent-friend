import { invoke } from "@tauri-apps/api/core";
import { listen } from "@tauri-apps/api/event";

interface ReleaseNotes {
  notes: string;
  url: string | null;
}

export interface ManualUpdateRequest {
  id: string;
  version: string;
  state: "awaiting_reply" | "downloading" | "waiting" | "paused" | "preparing"
    | "installing" | "cancelled" | "expired" | "failed" | "superseded";
  reason: string | null;
}

export interface AppUpdateSnapshot extends ReleaseNotes {
  revision: number;
  supported: boolean;
  currentVersion: string | null;
  targetVersion: string | null;
  size: number | null;
  downloaded: number;
  bytesPerSecond?: number | null;
  remainingSeconds?: number | null;
  phase: "unsupported" | "idle" | "checking" | "available" | "downloading" | "ready"
    | "waiting" | "preparing" | "installing" | "failed" | "installed";
  reason: string | null;
  lastCheckedAt: string | null;
  autoUpdate: boolean;
  notify: boolean;
  manualPending: boolean;
  manualRequest: ManualUpdateRequest | null;
  lastResult: (ReleaseNotes & {
    kind: "installed" | "failed";
    version: string;
    fromVersion: string | null;
    reason: string | null;
  }) | null;
}

export type AppUpdateAction =
  | { action: "check" }
  | { action: "install" | "retry"; version: string }
  | { action: "resume" | "cancel"; version: string; requestId: string }
  | { action: "set_auto_update" | "set_notify"; enabled: boolean };

export function getAppUpdateStatus(): Promise<AppUpdateSnapshot> {
  return invoke("get_app_update_status");
}

// The host commits the preference and publishes the resulting update state to all clients.
export function runAppUpdateAction(request: AppUpdateAction): Promise<AppUpdateSnapshot> {
  return invoke("app_update_action", request);
}

export function listenAppUpdates(receive: (snapshot: AppUpdateSnapshot) => void) {
  return listen<AppUpdateSnapshot>("app-update://changed", ({ payload }) => receive(payload));
}

export function canInstall(snapshot: AppUpdateSnapshot): boolean {
  return snapshot.supported && !snapshot.manualPending && !!snapshot.targetVersion && !canRetryDownload(snapshot)
    && ["available", "downloading", "ready", "waiting", "failed"].includes(snapshot.phase);
}

// A newer request can target the very same version. Only control the displayed one.
export function canControlRequest(snapshot: AppUpdateSnapshot, action: "resume" | "cancel"): boolean {
  const task = snapshot.manualRequest;
  if (!snapshot.supported || !snapshot.manualPending || !task || task.version !== snapshot.targetVersion
    || snapshot.phase === "installing") return false;
  if (action === "resume") return task.state === "paused";
  return ["awaiting_reply", "downloading", "waiting", "paused", "preparing"].includes(task.state);
}

const downloadReasons = {
  download_offline: "网络已断开，联网后会继续下载。",
  download_metered: "当前网络按流量计费。你可以等到切换网络后再下载，也可以使用当前流量。",
  download_network_unknown: "暂时无法判断当前网络是否按流量计费，已暂停自动下载。",
  download_retry: "下载中断，AF 会自动重试。",
  download_stalled: "下载暂时没有进展，AF 会自动重试。",
  update_proxy_unavailable: "无法连接代理服务器，请检查系统代理设置后重试。",
  update_proxy_auth: "代理服务器需要登录，请完成验证后重试。",
  update_timeout: "连接超时，请检查网络后重试。",
  update_unavailable: "暂时无法获取更新，请检查网络后重试。",
};

// A retry resumes the transfer only. It never grants or renews permission to restart.
export function canRetryDownload(snapshot: AppUpdateSnapshot): boolean {
  return snapshot.supported && !!snapshot.targetVersion && snapshot.phase === "waiting"
    && !!snapshot.reason && Object.hasOwn(downloadReasons, snapshot.reason);
}

const reasons: Record<string, string> = {
  ...downloadReasons,
  check_failed: "检查更新失败，请稍后重试。",
  download_failed: "下载失败，请检查网络后重试。",
  installation_failed: "安装未完成，请确认当前版本后重试。",
  update_busy: "正在处理另一项更新，请稍后重试。",
  invalid_candidate: "可用版本已变化，请重新检查更新。",
  not_supported: "目前仅支持 Windows x64 正式安装版。",
  window_busy: "有内容尚未保存或发送，请处理后再试。",
  window_unavailable: "暂时无法确认窗口状态，请稍后重试。",
  recent_interaction: "最近仍在使用 AF，已推迟自动安装。",
  not_locked: "等待电脑锁屏。",
  waiting_lock: "等待电脑持续锁屏 5 分钟。",
  waiting_idle: "等待 AF 空闲。",
  lock_unknown: "暂时无法确认电脑是否已锁屏。",
  on_battery: "等待接通电源。",
  power_unknown: "暂时无法确认电脑供电状态。",
  activity_unknown: "暂时无法确认 AF 是否空闲。",
  tasks_due: "未来 10 分钟内有任务或提醒，已推迟自动安装。",
  approval_pending: "有任务正在等待你的确认，请先处理。",
  command_active: "仍有命令或程序在运行，请等它结束后重试。",
  task_active: "AF 还有任务未完成，请等任务结束后重试。",
  schedule_busy: "正在处理定时任务或提醒，请稍后重试。",
  delivery_pending: "还有消息未确认送达，请稍后重试。",
  input_pending: "正在接收新消息，请稍后重试。",
  im_busy: "正在处理 QQ 消息，请稍后重试。",
  im_unavailable: "暂时无法确认 QQ 消息状态，请稍后重试。",
  bridge_unavailable: "暂时无法确认会话状态，请稍后重试。",
  voice_activity_blocked: "正在处理通话或语音，请等它结束后重试。",
  voice_unavailable: "暂时无法确认通话状态，请稍后重试。",
  service_busy: "AF 正在处理任务或通话，请稍后重试。",
  service_unavailable: "暂时无法确认本机服务状态，请稍后重试。",
  data_maintenance_in_progress: "正在维护本机数据，请稍后重试。",
  data_maintenance_busy: "本机数据仍在使用，请稍后重试。",
  settings_unavailable: "暂时无法读取更新偏好，请稍后重试。",
  settings_lock_failed: "暂时无法读取更新偏好，请稍后重试。",
  input_changed: "收到新消息，已暂停重启。准备好后可继续更新。",
  reply_timeout: "等待更新回复送达超时，请重新发起更新。",
  source_invalid: "原请求已失效，请重新发起更新。",
  install_expired: "已超过 30 分钟，需重新发起更新。",
  install_cancelled: "本次安装已取消。",
  verification_failed: "安装包校验失败，请重新检查更新。",
  insufficient_space: "磁盘空间不足，请释放空间后重试。",
  update_not_configured: "当前安装包未配置更新服务。",
  update_identity_unverified: "无法确认当前安装版本，请检查是否使用了正式安装包。",
  update_reservation_expired: "准备重启超时，已取消本次安装。请稍后重试。",
  install_confirmation_required: "安装前请重新确认。手动确认最多有效 30 分钟，重开 AF 后失效。",
  update_invalid_manifest: "更新信息不完整或已失效，请稍后重试。",
  update_invalid_signature: "无法确认更新来源，已停止本次更新。",
  update_invalid_package: "安装包校验失败，请重新检查更新。",
  update_cache_error: "无法保存安装包，请检查磁盘空间和写入权限。",
  update_handoff_failed: "未能启动安装程序，请稍后重试或从发布页下载安装包。",
  update_state_error: "无法读写更新记录，请检查磁盘空间和写入权限后重启 AF。",
  update_startup_incomplete: "新版已启动，但部分服务尚未就绪。请检查服务状态或重启 AF。",
  update_insufficient_space: "磁盘空间不足，请释放空间后重试。",
  update_cancelled: "本次更新已取消。",
};

export function updateReason(code: unknown, fallback = "暂时无法确认更新状态，请稍后重试。") {
  return typeof code === "string" && Object.hasOwn(reasons, code) ? reasons[code] : fallback;
}
