import { listen } from "@tauri-apps/api/event";
import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";

import { Button, ConfirmDialog, Spinner } from "@/components/ui";
import {
  formatMigrationSize,
  getMigrationRecoveryStatus,
  restoreConfirmedMigrationBackup,
  retryMigrationRecovery,
  type MigrationRecoveryStatus,
} from "@/lib/dataMigration";
import { isTauri } from "@/utils/tauri";
import { SettingsGroup } from "../components/SettingsGroup";
import { SettingsPageLayout } from "../components/SettingsPageLayout";

type RecoveryState = MigrationRecoveryStatus | "unavailable" | "restarting" | null;

function reasonText(reason: string | null): string {
  switch (reason) {
    case "migration_legacy_unconfirmed":
      return "旧版记录无法确认是否已回滚。当前数据中可能有备份之后的新消息。";
    case "migration_backup_mismatch":
      return "找不到与本次迁移匹配的备份，无法安全回滚。";
    case "migration_recovery_ambiguous":
      return "无法确定上次迁移的状态。请保留本机数据和备份。";
    case "migration_journal_unsupported":
      return "此版本无法识别迁移记录。请使用与记录兼容的应用版本。";
    case "migration_journal_read_failed":
      return "无法读取迁移记录。请检查本机文件是否可访问。";
    case "migration_state_changed":
      return "上次检查后本机数据或备份有变化，请重新核对。";
    case "settings_unavailable":
      return "无法读取本机设置。请检查设置文件是否完整并且可以访问，再重新核对。";
    case "data_busy":
      return "本机数据暂时不可用。请关闭可能正在使用这些数据的其他程序，再重新核对。";
    default:
      return "暂时无法确认本机数据是否完整。请保留当前数据和备份，再重新核对。";
  }
}

/** Keep the emergency path usable before the ordinary Bridge is allowed to start. */
export function MigrationRecoveryBoundary({ children }: { children: ReactNode }) {
  const [status, setStatus] = useState<RecoveryState>(null);
  const [confirmToken, setConfirmToken] = useState<string | null>(null);
  const [busy, setBusy] = useState<"retry" | "restore" | null>(null);
  const request = useRef(0);
  const acting = useRef(false);

  const read = useCallback(async () => {
    if (acting.current) return;
    const ticket = ++request.current;
    setConfirmToken(null);
    // Don't offer the previous decision again while the owner is checking a
    // changed destination. A healthy startup notification must not unmount chat.
    setStatus((previous) => typeof previous === "object" && previous?.blocked
      ? { ...previous, checking: true, restoreToken: null } : previous);
    try {
      const next = await getMigrationRecoveryStatus();
      if (ticket === request.current) setStatus(next);
    } catch {
      if (ticket === request.current) setStatus("unavailable");
    }
  }, []);

  useEffect(() => {
    if (!isTauri()) return;
    let disposed = false;
    const refresh = () => { if (!disposed) void read(); };
    const subscriptions = Promise.allSettled([
      listen("migration://recovery-required", refresh),
      listen("migration://recovery-changed", refresh),
    ]);
    void subscriptions.then(refresh);
    return () => {
      disposed = true;
      ++request.current;
      void subscriptions.then((items) => {
        for (const item of items) if (item.status === "fulfilled") item.value();
      });
    };
  }, [read]);

  // A lost response to a restore cannot authorize a second replacement. Ask the
  // native owner for a fresh decision before showing another confirmation.
  async function actOnStatus(token?: string) {
    if (acting.current) return;
    const ticket = ++request.current;
    acting.current = true;
    setBusy(token ? "restore" : "retry");
    setConfirmToken(null);
    let restarting = false;
    try {
      const next = token ? await restoreConfirmedMigrationBackup(token) : await retryMigrationRecovery();
      if (ticket !== request.current) return;
      if (!next.blocked && !next.checking) {
        restarting = true;
        setStatus("restarting");
        return;
      }
      setStatus(next);
    } catch {
      if (ticket === request.current) setStatus("unavailable");
    } finally {
      if (ticket === request.current && !restarting) {
        acting.current = false;
        setBusy(null);
      }
    }
  }

  if (!isTauri() || (typeof status === "object" && status?.blocked === false)) return children;
  if (status === null) return null;
  if (status === "restarting") {
    return (
      <SettingsPageLayout title="本机数据已核对">
        <p className="text-sm text-muted" role="status">应用即将重启。</p>
      </SettingsPageLayout>
    );
  }
  if (status === "unavailable" || status.checking) {
    return (
      <SettingsPageLayout title="本机数据恢复">
        <div className="flex items-center gap-2 text-sm text-fg" role="status">
          {status === "unavailable" ? "暂时无法核对迁移状态。请重新读取本机记录。" : (
            <><Spinner />正在核对上次迁移，请勿退出应用。</>
          )}
        </div>
        <div>
          <Button variant="outline" onClick={() => void read()}>刷新状态</Button>
        </div>
      </SettingsPageLayout>
    );
  }

  const { backup, operationId, restoreToken } = status;
  return (
    <SettingsPageLayout title="本机数据恢复">
      <SettingsGroup title="对话和自动任务已暂停">
        <p role="alert" className="text-sm text-fg">{reasonText(status.reason)}</p>
        <p className="text-sm text-muted">
          若确认有中断的迁移，系统会继续恢复。核对通过后应用将重启。
        </p>
        {operationId && <p className="break-all text-xs text-muted">迁移记录 {operationId}</p>}
        <div>
          <Button onClick={() => void actOnStatus()} loading={busy === "retry"} disabled={!!busy}>
            重新核对
          </Button>
        </div>
      </SettingsGroup>
      {backup && (
        <SettingsGroup title="本机回滚备份">
          <p className="text-sm text-fg">
            {new Date(backup.createdAt).toLocaleString()} · {formatMigrationSize(backup.size)}
          </p>
          {restoreToken ? (
            <>
              <p className="text-sm text-muted">使用此备份会撤销上次备份之后的更改。</p>
              <div>
                <Button variant="outline" disabled={!!busy} onClick={() => setConfirmToken(restoreToken)}>
                  从此备份恢复
                </Button>
              </div>
              <ConfirmDialog
                open={confirmToken === restoreToken}
                title="用这份备份替换当前数据？"
                description="系统将先另存并验证当前数据，再整体替换会话、记忆、人格、附件、设置、提示音、凭据、QQ 绑定和用户模型。"
                confirmLabel="确认替换并重启"
                confirmDelaySeconds={5}
                variant="destructive"
                onConfirm={() => void actOnStatus(restoreToken)}
                onCancel={() => setConfirmToken(null)}
              >
                <p className="text-sm text-fg">将恢复到 {new Date(backup.createdAt).toLocaleString()}</p>
              </ConfirmDialog>
            </>
          ) : (
            <p className="text-sm text-muted">尚不能安全使用这份备份，请保留当前数据和备份。</p>
          )}
        </SettingsGroup>
      )}
      {busy && (
        <p className="text-sm text-muted" role="status">
          {busy === "restore" ? "正在恢复备份，请勿退出应用。" : "正在核对并尝试恢复，请勿退出应用。"}
        </p>
      )}
    </SettingsPageLayout>
  );
}
