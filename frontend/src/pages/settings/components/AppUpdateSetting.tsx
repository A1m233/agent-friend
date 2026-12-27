import { useEffect } from "react";
import { openUrl } from "@tauri-apps/plugin-opener";
import { ChevronDown, ExternalLink } from "lucide-react";
import { toast } from "sonner";
import {
  Button, Collapsible, CollapsibleContent, CollapsibleTrigger, StatusDot, Switch,
} from "@/components/ui";
import { canInstall, updateReason, type AppUpdateSnapshot } from "@/lib/settings/appUpdates";
import { startAppUpdateSync, useAppUpdateStore } from "@/stores/appUpdates";
import { isTauri } from "@/utils/tauri";
import { SettingsGroup } from "./SettingsGroup";
import { SettingsRow } from "./SettingsRow";

function sizeLabel(bytes: number) {
  return `${(bytes / 1024 / 1024).toFixed(1)} MiB`;
}

function statusLabel(s: AppUpdateSnapshot) {
  switch (s.phase) {
    case "unsupported": return "当前版本不支持应用内更新";
    case "idle": return s.lastCheckedAt ? "已是最新版本" : "尚未检查更新";
    case "checking": return "正在检查更新";
    case "available": return "发现新版本";
    case "downloading": {
      if (!s.size) return `已下载 ${sizeLabel(s.downloaded)}`;
      const percent = Math.min(100, Math.floor(s.downloaded / s.size * 100));
      return `正在下载 ${percent}% · ${sizeLabel(s.downloaded)} / ${sizeLabel(s.size)}`;
    }
    case "ready": return "新版已下载";
    case "waiting": return "等待安装";
    case "preparing": return "正在准备重启";
    case "installing": return "正在安装更新";
    case "failed":
      if (s.reason === "update_state_error") return "无法确认更新状态";
      if (s.reason === "update_startup_incomplete") return "正在等待新版服务恢复";
      return s.targetVersion || s.reason === "installation_failed" ? "更新未完成" : "检查更新失败";
    case "installed": return "已更新";
  }
}

function ReleaseNotes({ version, url, notes }: {
  version: string;
  url: string | null;
  notes: string;
}) {
  // Only the official release page is actionable. Text from the release cannot add links.
  const officialUrl = `https://github.com/A1m233/agent-friend/releases/tag/v${version}`;
  const text = notes.trim() || "暂时没有可用的更新说明。";
  const preview = Array.from(text.split("\n", 4).join("\n")).slice(0, 180).join("");
  return (
    <div className="flex min-w-0 flex-col items-start gap-2 break-words text-sm leading-relaxed">
      {preview === text ? <p className="whitespace-pre-wrap">{text}</p> : (
        <Collapsible className="group w-full">
          <p className="whitespace-pre-wrap group-data-[state=open]:hidden">{preview}…</p>
          <CollapsibleContent className="whitespace-pre-wrap">{text}</CollapsibleContent>
          <CollapsibleTrigger asChild>
            <Button type="button" variant="link" size="xs" className="px-0">
              <span className="group-data-[state=open]:hidden">展开更新说明</span>
              <span className="hidden group-data-[state=open]:inline">收起更新说明</span>
            </Button>
          </CollapsibleTrigger>
        </Collapsible>
      )}
      {url === officialUrl && /^\d+\.\d+\.\d+$/.test(version) && (
        <Button type="button" variant="link" size="xs" className="px-0"
          onClick={() => void openUrl(officialUrl).catch(() => toast.error("无法打开发布页面"))}>
          <ExternalLink />
          在 GitHub 查看完整说明
        </Button>
      )}
    </div>
  );
}

function UpdateControls({ snapshot: s }: { snapshot: AppUpdateSnapshot }) {
  const { request, pending } = useAppUpdateStore();
  const restarting = s.phase === "preparing" || s.phase === "installing";
  const downloading = s.phase === "downloading";
  const target = s.targetVersion;
  const result = s.lastResult;
  const checked = s.lastCheckedAt && new Date(s.lastCheckedAt).toLocaleString("zh-CN");

  return (
    <>
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex min-w-0 flex-col gap-1">
          <div role="status" className="flex items-center gap-2 text-sm font-medium">
            <StatusDot
              tone={!s.supported ? "muted" : s.phase === "failed" ? "danger" : target ? "accent" : "muted"}
              pulse={s.phase === "checking" || downloading || restarting}
            />
            {statusLabel(s)}
          </div>
          <p className="text-xs text-muted">
            {s.currentVersion ? `当前版本 ${s.currentVersion}` : "当前版本未知"}
            {checked && ` · 上次检查 ${checked}`}
          </p>
        </div>
        {s.supported && (
          <Button type="button" size="sm" variant="outline"
            loading={pending === "check" || s.phase === "checking"}
            disabled={!!pending || downloading || restarting || s.manualPending}
            onClick={() => void request({ action: "check" })}>
            检查更新
          </Button>
        )}
      </div>
      {s.reason && (
        <p className={s.phase === "failed" ? "text-sm text-danger" : "text-sm text-muted"}>
          {updateReason(s.reason, s.phase === "waiting" ? "等待适合更新的时机。" : undefined)}
        </p>
      )}
      {s.supported && target && (
        <div key={target} className="flex min-w-0 flex-col gap-3 rounded-md bg-bg p-4">
          <p className="text-sm font-medium">
            版本 {target}{!!s.size && !downloading && ` · ${sizeLabel(s.size)}`}
          </p>
          <ReleaseNotes version={target} notes={s.notes} url={s.url} />
          <div className="flex flex-wrap items-center justify-between gap-3">
            <p className="text-xs leading-relaxed text-muted">
              {s.manualPending && !restarting ? "已请求更新。" : ""}
              安装时 AF 会重启，QQ 会短暂断开。
            </p>
            {canInstall(s) && (
              <Button type="button" size="sm" disabled={!!pending} loading={pending === "install"}
                onClick={() => void request({ action: "install", version: target })}>
                {s.phase === "failed" ? "重试更新并重启" : downloading ? "下载后更新并重启" : "立即更新并重启"}
              </Button>
            )}
          </div>
        </div>
      )}
      {result && (
        <Collapsible key={result.version}>
          <CollapsibleTrigger asChild>
            <Button type="button" size="sm" variant="ghost" className="group w-full justify-between">
              {result.kind === "installed"
                ? `上次更新 · ${result.fromVersion ? result.fromVersion + " → " : ""}${result.version}`
                : `上次更新未完成 · ${result.version}`}
              <ChevronDown className="group-data-[state=open]:rotate-180" />
            </Button>
          </CollapsibleTrigger>
          <CollapsibleContent className="px-3 pt-2">
            {result.kind === "installed"
              ? <ReleaseNotes version={result.version} notes={result.notes} url={result.url} />
              : <p className="text-sm text-muted">{updateReason(result.reason)}</p>}
          </CollapsibleContent>
        </Collapsible>
      )}
      {s.supported && (
        <>
          <SettingsRow label="自动更新" tooltip="后台下载新版。电脑接通电源、锁屏满 5 分钟且 AF 空闲时，或下次启动时，自动安装并重启。">
            <Switch checked={s.autoUpdate} disabled={!!pending || s.phase === "installing"} aria-label="自动更新"
              onCheckedChange={(enabled) => void request({ action: "set_auto_update", enabled })} />
          </SettingsRow>
          <SettingsRow label="主动告知更新" tooltip="让 AF 主动告诉你新版和更新结果。关闭后仍可自动更新，也可以随时询问。">
            <Switch checked={s.notify} disabled={!!pending || s.phase === "installing"} aria-label="主动告知更新"
              onCheckedChange={(enabled) => void request({ action: "set_notify", enabled })} />
          </SettingsRow>
        </>
      )}
    </>
  );
}

export function AppUpdateSetting() {
  const { snapshot, error, refresh } = useAppUpdateStore();
  const desktop = isTauri();
  useEffect(() => {
    if (desktop) return startAppUpdateSync();
  }, [desktop]);
  if (!desktop) return null;

  return (
    <SettingsGroup title="应用更新">
      {snapshot && <UpdateControls snapshot={snapshot} />}
      {!snapshot && !error && <p role="status" className="text-sm text-muted">正在读取版本信息…</p>}
      {error && (
        <div role="alert" className="flex items-center justify-between gap-3">
          <p className="text-sm text-danger">{error}</p>
          <Button type="button" size="sm" variant="outline" onClick={() => void refresh()}>
            刷新状态
          </Button>
        </div>
      )}
    </SettingsGroup>
  );
}
