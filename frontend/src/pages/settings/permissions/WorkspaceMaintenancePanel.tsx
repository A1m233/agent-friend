import { useEffect, useRef, useState } from "react";
import { Button, ConfirmDialog } from "@/components/ui";
import { openSettings } from "@/lib/settings/navigation";
import type { FriendlyError } from "@/services/http";
import {
  workspaceMaintenanceApi, type WorkspaceCleanupCase, type WorkspaceMaintenance, type WorkspaceSession,
} from "@/services/api/workspaceRecovery";
import { SettingsGroup } from "../components/SettingsGroup";

const blockerNames = {
  host: "宿主命令可能仍占用多个工作区", writer: "命令可能仍在写入",
  maintenance: "维护操作尚未结束", cleanup: "目录清理尚未结束",
};

function sessionName(item: WorkspaceSession): string {
  const origin = item.origin_kind === "inner_world" ? "内心活动"
    : item.origin_kind === "scheduled_task" ? "定时任务" : "";
  const title = item.session_title?.trim();
  return [origin, title].filter(Boolean).join(" · ") || "未命名对话";
}

function cleanupMessage(item: WorkspaceCleanupCase) {
  if (item.can_retain) return "上次删除中断，对话仍在。可以保留对话和原文件。若要删除，请回到已归档对话重新确认。";
  if (item.can_retry_cleanup) return "对话已删除，工作区仍有文件待清理。";
  if (item.status === "running") return "正在处理清理请求，请稍后刷新。";
  if (item.error === "workspace_root_changed") return "原工作区身份已变化，已停止清理。请核对目录或导出诊断包。";
  return "尚未确认清理范围或资源状态。请先核对占用，仍有问题时导出诊断包。";
}

type Decision = { item: WorkspaceCleanupCase; action: "retain" | "retry_cleanup" };

function catalogError(error: unknown): string {
  const failure = error as Partial<FriendlyError> | undefined;
  if (failure?.status === 503 && failure.code === "workspace_state_unavailable"
    && typeof failure.friendly === "string" && failure.friendly.trim()) {
    return failure.friendly;
  }
  return "暂时无法读取工作区记录，请刷新。若仍失败，请重启应用或导出诊断包。";
}

function actionError(error: unknown, cleanup: boolean) {
  const status = error && typeof error === "object" && "status" in error ? error.status : undefined;
  if (status === 404 || status === 409) return "记录已变化或工作区仍在使用，请对照刷新后的状态再决定。";
  if (status === 503) return "工作区服务暂时不可用，请检查执行环境或导出诊断包。";
  return cleanup ? "尚未确认处理结果。请核对最新清理记录，避免重复操作。" : "检查未完成，请稍后重新核对。";
}

export function WorkspaceMaintenancePanel() {
  const [catalog, setCatalog] = useState<WorkspaceMaintenance>();
  const [loadError, setLoadError] = useState("");
  const [loading, setLoading] = useState(true);
  const [feedback, setFeedback] = useState("");
  const [decision, setDecision] = useState<Decision>();
  const [busy, setBusy] = useState(false);
  const pending = useRef(false);
  const request = useRef<AbortController | null>(null);

  async function load() {
    request.current?.abort();
    const controller = new AbortController();
    request.current = controller;
    setLoading(true);
    try {
      const next = await workspaceMaintenanceApi.list(controller.signal);
      if (controller.signal.aborted) return;
      setCatalog(next);
      setLoadError("");
    } catch (error) {
      if (!controller.signal.aborted) setLoadError(catalogError(error));
    } finally {
      if (!controller.signal.aborted) setLoading(false);
    }
  }

  useEffect(() => {
    void load();
    return () => { request.current?.abort(); request.current = null; };
  }, []);

  const sessions = catalog?.sessions ?? [];
  const disabled = busy || loading;
  const retaining = decision?.action === "retain";

  async function run(action: () => Promise<string>, cleanup = false) {
    if (pending.current) return;
    pending.current = true;
    setBusy(true);
    setFeedback("");
    try {
      setFeedback(await action());
    } catch (error) {
      setFeedback(actionError(error, cleanup));
    } finally {
      setDecision(undefined);
      if (request.current) await load();
      pending.current = false;
      setBusy(false);
    }
  }

  async function resolve({ item, action }: Decision) {
    const result = await workspaceMaintenanceApi.resolveCleanup(item.case_id, action);
    if (action === "retain" && result.status === "retained") return "已保留原对话和工作区文件，取消了上次删除。";
    if (action === "retry_cleanup" && ["complete", "absent"].includes(result.status)) return "已确认原工作区清理完成。";
    return "处理后仍有待核对的清理记录，请查看最新状态。";
  }

  return (
    <SettingsGroup title="会话工作区" description="核对命令与维护操作对工作区的占用，处理删除对话后未完成的清理。">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <Button variant="outline" size="sm" disabled={disabled} onClick={() => void load()}>
          {loading ? "正在读取工作区记录" : "刷新工作区记录"}
        </Button>
        {catalog && !loadError && <Button variant="outline" size="sm" disabled={disabled}
          onClick={() => void run(async () => {
            const { blockers } = await workspaceMaintenanceApi.recheck();
            return blockers.length ? "仍有占用需要核对，请查看下方提示。" : "当前没有待核对的工作区占用。";
          })}>核对工作区占用</Button>}
      </div>
      {feedback && <p role="status" className="text-sm text-fg">{feedback}</p>}
      {loadError ? (
        <p role="alert" className="text-sm text-danger">{loadError}</p>
      ) : catalog && <>
        {catalog.blockers.length > 0 && <div className="space-y-2 text-sm">
          <h4 className="font-medium">待核对的占用</h4>
          {catalog.blockers.map((item, index) => {
            const owner = sessions.find((session) => session.session_id === item.session_id);
            return <p key={`${item.operation_id}-${index}`} className="break-words text-muted">
              {owner && `${sessionName(owner)} · `}{blockerNames[item.kind]}。
              {item.action === "restart_system"
                ? "请保存工作，在 Windows 电源菜单选择“重新启动”，再打开 AF 核对工作区占用。"
                : "请等待相关任务结束后再核对占用。"}
            </p>;
          })}
        </div>}
        {catalog.cleanups.length > 0 && <div className="space-y-3 text-sm">
          <h4 className="font-medium">待处理的清理记录</h4>
          {catalog.cleanups.map((item, index) => <div key={item.case_id} className="space-y-2">
            <p className="break-words">{item.session_title || `工作区清理记录 ${index + 1}`}</p>
            <p className="text-muted">{cleanupMessage(item)}</p>
            {item.session_id && item.can_retain && !item.can_retry_cleanup && <div className="flex flex-wrap gap-2">
              <Button size="sm" variant="outline" disabled={disabled}
                onClick={() => setDecision({ item, action: "retain" })}>保留对话</Button>
              <Button size="sm" variant="ghost" disabled={disabled}
                onClick={() => void openSettings({ target: "archived" })}>查看已归档对话</Button>
            </div>}
            {item.session_id && item.can_retry_cleanup && !item.can_retain && (
              <Button size="sm" variant="outline" disabled={disabled}
                onClick={() => setDecision({ item, action: "retry_cleanup" })}>继续清理剩余文件</Button>
            )}
          </div>)}
        </div>}
        {!catalog.blockers.length && !catalog.cleanups.length && (
          <p role="status" className="text-sm text-muted">暂无待处理的工作区记录。</p>
        )}
      </>}
      {decision && <ConfirmDialog open title={retaining ? "保留对话和工作区文件？" : "永久清理剩余工作区文件？"}
        description={retaining
          ? "取消上次中断的删除。保留原会话和工作区文件，不会重新执行任务。"
          : "此对话已删除。将永久删除它的工作区中剩余的文件，无法撤销。"}
        variant={retaining ? "default" : "destructive"} confirmLabel={retaining ? "确认保留" : "确认永久清理"}
        loading={busy} onCancel={() => { if (!pending.current) setDecision(undefined); }}
        onConfirm={() => void run(() => resolve(decision), true)}>
        <p className="break-all text-sm text-muted">{decision.item.session_title || "原会话编号"} · {decision.item.session_id}</p>
      </ConfirmDialog>}
    </SettingsGroup>
  );
}
