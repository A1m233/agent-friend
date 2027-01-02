/**
 * IM 接入面板(022 design §3.9)。
 *
 * 面板只承载 IM 状态与交互，不绑定 dialog/window 形态；桌宠 ActionBar 通过
 * `open_im_connect` 打开独立 Tauri 窗口，由窗口负责拖动、关闭即隐藏。
 */

import { PageHeader } from "@/components/app/PageHeader";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Check, MessageSquarePlus, Plug, RefreshCcw, Trash2 } from "lucide-react";
import QRCode from "qrcode";

import {
  Badge,
  Button,
  Spinner,
  Tabs,
  TabsContent,
  TabsList,
  TabsTrigger,
  TextEllipsis,
} from "@/components/ui";
import {
  imApi,
  sessionsApi,
  type IMType,
  type OnboardTaskState,
  type ProviderInfo,
} from "@/services";
import type { SessionSummary } from "@/types/meta";
import { lookupSessions, useSessionLookup } from "@/stores/sessionDirectory";
import { SessionChoices } from "@/components/session-directory/SessionChoices";
import { useSessionChoices } from "@/components/session-directory/useSessionChoices";
import { subscribeActiveChatSession } from "@/lib/active-chat-session";
import { emitSessionsChanged, refreshIMProviders } from "@/stores/sessions";
import { openSettings } from "@/lib/settings/navigation";
import { cn } from "@/utils/cn";

interface Props {
  active?: boolean;
}

const POLL_INTERVAL_PENDING_MS = 250;
const POLL_INTERVAL_QR_READY_MS = 1000;

export function IMConnectPanel({ active = true }: Props) {
  const [providers, setProviders] = useState<ProviderInfo[]>([]);
  const [loadingProviders, setLoadingProviders] = useState(false);
  const [unbindingKey, setUnbindingKey] = useState<string | null>(null);
  const [startingOnboard, setStartingOnboard] = useState(false);
  const [onboardTask, setOnboardTask] = useState<OnboardTaskState | null>(null);
  const [qrDataUrl, setQrDataUrl] = useState<string | null>(null);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [activeChatSessionId, setActiveChatSessionId] = useState<string | null>(null);
  const bound = useSessionLookup(
    providers.flatMap((p) => p.binding_status === "bound" && p.session_id ? [p.session_id] : []),
    { enabled: active, include_config: false },
  );
  const boundSessions = useMemo(() => new Map(bound.items.map((item) => [item.session_id, item])), [bound.items]);
  const [bindingTarget, setBindingTarget] = useState<{
    imType: IMType;
    bindId: string;
  } | null>(null);
  const [bindingSession, setBindingSession] = useState(false);
  const mainRef = useRef<HTMLElement | null>(null);
  const onboardProgressRef = useRef<HTMLDivElement | null>(null);
  const pollTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const qrScrolledTaskRef = useRef<string | null>(null);

  const clearPollTimer = useCallback(() => {
    if (pollTimerRef.current) {
      clearTimeout(pollTimerRef.current);
      pollTimerRef.current = null;
    }
  }, []);

  const resetTransientState = useCallback(() => {
    clearPollTimer();
    qrScrolledTaskRef.current = null;
    setStartingOnboard(false);
    setOnboardTask(null);
    setQrDataUrl(null);
    setErrorMsg(null);
  }, [clearPollTimer]);

  const refreshProviders = useCallback(async () => {
    if (!active) return;
    setLoadingProviders(true);
    try {
      const list = await refreshIMProviders();
      setProviders(list);
    } catch (error) {
      if (error instanceof DOMException && error.name === "AbortError") return;
      setErrorMsg("拉取已绑定列表失败，稍后重试。");
    } finally {
      setLoadingProviders(false);
    }
  }, [active]);

  useEffect(() => {
    if (active) {
      setErrorMsg(null);
      void refreshProviders();
    } else {
      resetTransientState();
    }
    return clearPollTimer;
  }, [active, clearPollTimer, refreshProviders, resetTransientState]);

  useEffect(() => subscribeActiveChatSession(setActiveChatSessionId), []);

  useEffect(() => {
    if (onboardTask?.qr_url) {
      QRCode.toDataURL(onboardTask.qr_url, { margin: 1, width: 240 })
        .then(setQrDataUrl)
        .catch(() => setErrorMsg("二维码渲染失败，请重试。"));
    } else {
      setQrDataUrl(null);
    }
  }, [onboardTask?.qr_url]);

  useEffect(() => {
    if (!active || onboardTask?.status !== "qr_ready" || !qrDataUrl) return;
    if (qrScrolledTaskRef.current === onboardTask.task_id) return;

    const frame = window.requestAnimationFrame(() => {
      const scrollContainer = mainRef.current;
      const target = onboardProgressRef.current;
      if (!scrollContainer || !target) return;

      const containerRect = scrollContainer.getBoundingClientRect();
      const targetRect = target.getBoundingClientRect();
      const fullyVisible =
        targetRect.top >= containerRect.top && targetRect.bottom <= containerRect.bottom;
      if (!fullyVisible) {
        const nextScrollTop =
          targetRect.bottom > containerRect.bottom
            ? scrollContainer.scrollTop + targetRect.bottom - containerRect.bottom
            : scrollContainer.scrollTop + targetRect.top - containerRect.top;
        scrollContainer.scrollTo({ top: nextScrollTop, behavior: "smooth" });
      }
      qrScrolledTaskRef.current = onboardTask.task_id;
    });

    return () => window.cancelAnimationFrame(frame);
  }, [active, onboardTask?.status, onboardTask?.task_id, qrDataUrl]);

  useEffect(() => {
    if (!active || !onboardTask) return;
    if (onboardTask.status === "success" || onboardTask.status === "failed") {
      clearPollTimer();
      if (onboardTask.status === "success") {
        void refreshProviders();
        if (onboardTask.bind_id) {
          setBindingTarget({
            imType: onboardTask.im_type,
            bindId: onboardTask.bind_id,
          });
          setOnboardTask(null);
        }
      }
      return;
    }
    const interval =
      onboardTask.status === "qr_ready"
        ? POLL_INTERVAL_QR_READY_MS
        : POLL_INTERVAL_PENDING_MS;
    pollTimerRef.current = setTimeout(async () => {
      try {
        const next = await imApi.getOnboardState(onboardTask.task_id);
        setOnboardTask(next);
      } catch {
        setErrorMsg("拉取扫码状态失败，稍后重试。");
        clearPollTimer();
      }
    }, interval);
    return clearPollTimer;
  }, [active, onboardTask, clearPollTimer, refreshProviders]);

  const startQQOnboard = useCallback(async () => {
    if (!active || startingOnboard) return;
    setErrorMsg(null);
    setStartingOnboard(true);
    try {
      const { task_id } = await imApi.startOnboard("qq");
      setOnboardTask({
        task_id,
        im_type: "qq",
        status: "pending",
        qr_url: null,
        bind_id: null,
        bind_id_masked: null,
        error: null,
      });
    } catch {
      setErrorMsg("启动扫码失败，稍后重试。");
    } finally {
      setStartingOnboard(false);
    }
  }, [active, startingOnboard]);

  const unbind = useCallback(
    async (imType: IMType, bindId: string) => {
      if (!active || unbindingKey) return;
      const key = `${imType}:${bindId}`;
      setUnbindingKey(key);
      try {
        await imApi.unbindProvider(imType, bindId);
        setBindingTarget((current) =>
          current?.imType === imType && current.bindId === bindId ? null : current,
        );
        const updated = await emitSessionsChanged({ action: "im-unbind" });
        if (updated) setProviders(updated);
        else setErrorMsg("已解绑，刷新列表失败，请稍后重试。");
      } catch {
        setErrorMsg("解绑失败，稍后重试。");
      } finally {
        setUnbindingKey(null);
      }
    },
    [active, unbindingKey],
  );

  const confirmBinding = useCallback(async (session: SessionSummary | null) => {
    if (!bindingTarget || bindingSession || !active) return;
    setBindingSession(true);
    setErrorMsg(null);
    try {
      if (session) {
        const [current] = await lookupSessions([session.session_id], { include_config: false });
        if (!current || current.created_at !== session.created_at) {
          setErrorMsg("所选会话已变更，请重新选择。");
          return;
        }
      }
      const sessionId = session ? session.session_id : (await sessionsApi.create()).session_id;
      await imApi.bindSession(bindingTarget.imType, bindingTarget.bindId, sessionId);
      const updated = await emitSessionsChanged({ action: "im-bind", sessionId, created: !session });
      setBindingTarget(null);
      setOnboardTask(null);
      if (updated) setProviders(updated);
      else setErrorMsg("已绑定，刷新列表失败，请稍后重试。");
    } catch {
      setErrorMsg("会话绑定失败，稍后重试。 ");
    } finally {
      setBindingSession(false);
    }
  }, [active, bindingSession, bindingTarget]);

  return (
    <div className="flex h-full flex-col bg-bg text-fg">
      <PageHeader
        className="border-b border-border p-4"
        title="接入 IM"
        description="在 IM 里也能跟我聊。同人格，共享记忆。"
        actions={<Button variant="link" size="sm" onClick={() => void openSettings({ target: "chat" })}>调整回复风格</Button>}
      />

      <main ref={mainRef} className="flex min-h-0 flex-1 flex-col gap-6 overflow-auto p-4">
        <section>
          <header className="mb-2 flex items-center justify-between">
            <span className="text-xs uppercase tracking-wide text-fg/60">
              已绑定
            </span>
            <Button
              variant="ghost"
              size="icon-sm"
              onClick={() => {
                void refreshProviders();
                if (bound.error) void bound.refresh();
              }}
              loading={loadingProviders}
              disabled={loadingProviders}
              aria-label="刷新"
            >
              {!loadingProviders && <RefreshCcw className="size-4" />}
            </Button>
          </header>
          {providers.length === 0 ? (
            <p className="text-sm text-fg/50">
              {loadingProviders ? "加载中..." : "暂无已绑定的 IM。"}
            </p>
          ) : (
            <ul className="flex flex-col gap-2">
              {providers.map((p) => (
                <li
                  key={`${p.im_type}-${p.bind_id}`}
                  className="overflow-hidden rounded-lg border border-border bg-surface"
                >
                  <div className="flex items-center justify-between gap-3 px-3 py-2">
                    <div className="min-w-0 text-sm text-fg">
                      <div>
                        {labelOfIMType(p.im_type)} · {p.bind_id_masked}
                        <span
                          className={cn(
                            "ml-2 text-xs",
                            p.status === "active" && "text-success",
                            p.status === "degraded" && "text-warning",
                            p.status === "error" && "text-danger",
                            p.status === "stopped" && "text-fg/50",
                          )}
                        >
                          {labelOfStatus(p.status)}
                        </span>
                      </div>
                      <TextEllipsis className="mt-0.5 text-xs text-fg/60">
                        {`会话：${bindingLabel(p, boundSessions)}`}
                      </TextEllipsis>
                      {p.controls_capability === "unsupported" && (
                        <p className="mt-1 text-xs text-warning">
                          QQ 仍可正常聊天；会话和模型请在桌面端管理。
                        </p>
                      )}
                    </div>
                    <div className="flex shrink-0 items-center gap-1">
                      <Button
                        variant="ghost"
                        size="sm"
                        className="hover:bg-bg"
                        aria-expanded={isBindingTarget(bindingTarget, p)}
                        onClick={() => {
                          if (isBindingTarget(bindingTarget, p)) {
                            setBindingTarget(null);
                            return;
                          }
                          setBindingTarget({
                            imType: p.im_type,
                            bindId: p.bind_id,
                          });
                        }}
                      >
                        {isBindingTarget(bindingTarget, p)
                          ? "收起"
                          : p.binding_status === "bound"
                            ? "更换会话"
                            : "选择会话"}
                      </Button>
                      <Button
                        variant="ghost"
                        size="icon-sm"
                        className="text-muted hover:bg-danger/10 hover:text-danger"
                        onClick={() => void unbind(p.im_type, p.bind_id)}
                        loading={unbindingKey === `${p.im_type}:${p.bind_id}`}
                        disabled={Boolean(unbindingKey)}
                        aria-label="解绑"
                      >
                        {unbindingKey !== `${p.im_type}:${p.bind_id}` && (
                          <Trash2 className="size-4" />
                        )}
                      </Button>
                    </div>
                  </div>
                  {isBindingTarget(bindingTarget, p) && (
                    <SessionBindingStep
                      active={active}
                      imLabel={labelOfIMType(p.im_type)}
                      boundSession={p.session_id ? boundSessions.get(p.session_id) : undefined}
                      waitingForBinding={p.binding_status === "bound" && !bound.loaded}
                      activeChatSessionId={activeChatSessionId}
                      onConfirm={confirmBinding}
                      onCancel={() => setBindingTarget(null)}
                      loading={bindingSession}
                    />
                  )}
                </li>
              ))}
            </ul>
          )}
        </section>

        <section>
          <header className="mb-2 text-xs uppercase tracking-wide text-fg/60">
            接入新 IM
          </header>
          {onboardTask ? (
            <div ref={onboardProgressRef}>
              <OnboardProgress
                task={onboardTask}
                qrDataUrl={qrDataUrl}
                onCancel={() => setOnboardTask(null)}
              />
            </div>
          ) : (
            <div className="flex flex-wrap gap-2">
              <Button
                size="sm"
                loading={startingOnboard}
                onClick={() => void startQQOnboard()}
              >
                {!startingOnboard && <Plug className="size-4" />}
                QQ
              </Button>
              {/* <Button size="sm" variant="ghost" disabled>
                飞书 (敬请期待)
              </Button>
              <Button size="sm" variant="ghost" disabled>
                Telegram (敬请期待)
              </Button> */}
            </div>
          )}
        </section>

        {errorMsg && (
          <p className="text-sm text-danger" role="alert">
            {errorMsg}
          </p>
        )}
      </main>
    </div>
  );
}

function SessionBindingStep({
  active,
  imLabel,
  boundSession,
  waitingForBinding,
  activeChatSessionId,
  onConfirm,
  onCancel,
  loading,
}: {
  active: boolean;
  imLabel: string;
  boundSession?: SessionSummary;
  waitingForBinding: boolean;
  activeChatSessionId: string | null;
  onConfirm: (session: SessionSummary | null) => void;
  onCancel: () => void;
  loading: boolean;
}) {
  const [mode, setMode] = useState("recent");
  const [selection, setSelection] = useState<SessionSummary>();
  const choices = useSessionChoices("active", active && mode === "recent");
  const lastActive = useSessionLookup(activeChatSessionId ? [activeChatSessionId] : [], {
    include_config: false,
    enabled: active && !waitingForBinding && !boundSession && !selection && mode === "recent",
  });
  useEffect(() => {
    if (!active || selection || mode !== "recent" || waitingForBinding) return;
    const preferred = boundSession ?? lastActive.items[0];
    if (preferred) setSelection(preferred);
    else if ((!activeChatSessionId || lastActive.loaded) && !choices.filter && choices.directory.items[0]) {
      setSelection(choices.directory.items[0]);
    }
  }, [active, activeChatSessionId, boundSession, choices.directory.items, choices.filter, lastActive.items,
    lastActive.loaded, mode, selection, waitingForBinding]);

  return (
    <div className="border-t border-border bg-bg p-3">
      <h2 className="text-sm font-medium text-fg">选择 {imLabel} 要使用的会话</h2>
      <Tabs
        value={mode}
        onValueChange={setMode}
        className="mt-3 gap-0 overflow-hidden rounded-lg border border-border bg-bg"
      >
        <TabsList className="grid h-auto w-full grid-cols-2 rounded-none border-b border-border bg-surface p-1">
          <TabsTrigger value="recent">选择最近会话</TabsTrigger>
          <TabsTrigger value="new">新建独立会话</TabsTrigger>
        </TabsList>
        <TabsContent value="recent" className="m-0 p-2">
          {selection && (
            <p className="mb-2 truncate text-xs text-muted">
              已选择：{selection.title || "未命名会话"}
            </p>
          )}
          <SessionChoices
            choices={choices}
            label="最近会话"
            renderRow={(session) => {
              const selected = session.session_id === selection?.session_id && session.created_at === selection.created_at;
              const current = session.session_id === activeChatSessionId;
              return (
                <Button
                  type="button"
                  variant={selected ? "secondary" : "ghost"}
                  data-selected={selected || undefined}
                  className="h-auto w-full justify-start px-3 py-2 text-left"
                  aria-pressed={selected}
                  onClick={() => setSelection(session)}
                >
                  <span className="flex min-w-0 flex-1 items-center gap-2">
                    <span className="min-w-0 flex-1 truncate">{session.title || "未命名会话"}</span>
                    {current && <Badge variant="secondary">上次活跃会话</Badge>}
                    {selected && <Check className="size-4 shrink-0 text-accent" />}
                  </span>
                </Button>
              );
            }}
          />
        </TabsContent>
        <TabsContent value="new" className="m-0 p-2">
          <div className="rounded-md bg-surface px-3 py-3">
            <p className="flex items-center gap-2 text-sm font-medium text-fg">
              <MessageSquarePlus className="size-4" />
              为 QQ 新建独立会话
            </p>
            <p className="mt-1 text-xs leading-5 text-fg/60">
              QQ 之后的消息会进入这段新会话，不影响你当前正在聊的内容。
            </p>
          </div>
        </TabsContent>
      </Tabs>
      <div className="mt-3 flex justify-end gap-2">
        <Button size="sm" variant="ghost" onClick={onCancel} disabled={loading}>
          取消
        </Button>
        <Button
          size="sm"
          onClick={() => {
            if (mode === "new") onConfirm(null);
            else if (selection) onConfirm(selection);
          }}
          loading={loading}
          disabled={mode === "recent" && !selection}
        >
          {mode === "new" ? "新建并绑定" : "绑定此会话"}
        </Button>
      </div>
    </div>
  );
}

function OnboardProgress({
  task,
  qrDataUrl,
  onCancel,
}: {
  task: OnboardTaskState;
  qrDataUrl: string | null;
  onCancel: () => void;
}) {
  if (task.status === "pending") {
    return (
      <div className="flex flex-col items-center gap-2 py-4">
        <p className="flex items-center gap-2 text-sm text-fg/70">
          <Spinner data-icon="inline-start" />
          正在向腾讯请求扫码链接...
        </p>
        <Button size="sm" variant="ghost" onClick={onCancel}>
          取消
        </Button>
      </div>
    );
  }

  if (task.status === "qr_ready") {
    return (
      <div className="flex flex-col items-center gap-3 py-2">
        {qrDataUrl ? (
          <img
            src={qrDataUrl}
            alt="QQ Bot 绑定二维码"
            className="size-60 rounded-md border border-border bg-bg p-2"
          />
        ) : (
          <div className="size-60 rounded-md border border-border bg-surface" />
        )}
        <p className="text-sm text-fg/70">
          用手机 QQ 扫码，完成创建者专属 Bot 绑定。
        </p>
        <Button size="sm" variant="ghost" onClick={onCancel}>
          取消
        </Button>
      </div>
    );
  }

  if (task.status === "success") {
    return (
      <div className="flex flex-col items-center gap-2 py-3">
        <p className="text-sm text-success">绑定成功 · {task.bind_id_masked}</p>
        <Button size="sm" onClick={onCancel}>
          完成
        </Button>
      </div>
    );
  }

  return (
    <div className="flex flex-col items-center gap-2 py-3">
      <p className="text-sm text-danger">绑定失败 · {task.error ?? "未知错误"}</p>
      <Button size="sm" variant="ghost" onClick={onCancel}>
        重试
      </Button>
    </div>
  );
}

function labelOfIMType(t: IMType): string {
  return { qq: "QQ Bot" }[t] ?? t;
}

function labelOfStatus(s: ProviderInfo["status"]): string {
  return (
    {
      active: "在线",
      degraded: "短暂掉线",
      error: "异常",
      stopped: "已停止",
    } as const
  )[s];
}

function bindingLabel(provider: ProviderInfo, sessions: Map<string, SessionSummary>): string {
  if (provider.binding_status === "unbound") return "尚未选择会话";
  if (provider.binding_status === "invalid") return "原会话已不存在，请重新选择";
  return (
    (provider.session_id ? sessions.get(provider.session_id)?.title : null) ??
    "已选择会话"
  );
}

function isBindingTarget(
  target: { imType: IMType; bindId: string } | null,
  provider: ProviderInfo,
): boolean {
  return target?.imType === provider.im_type && target.bindId === provider.bind_id;
}
