import { useState } from "react";
import { toast } from "sonner";
import { Button } from "@/components/ui";
import { retryLocalService, type LocalServiceSnapshot } from "@/services/runtime";
import { useConnectionStore } from "@/stores/connection";

export function serviceFailureMessage(snapshot?: LocalServiceSnapshot) {
  if (!snapshot || snapshot.recovering || !["blocked", "unavailable", "failed"].includes(snapshot.phase)) return null;
  const name = snapshot.service === "bridge" ? "对话服务" : "语音服务";
  switch (snapshot.error?.code) {
    case "process_status_unconfirmed":
    case "service_control_unconfirmed":
      return `暂时无法确认原${name}的状态`;
    case "port_conflict":
      return `${name}端口被占用`;
    case "service_recovery_exhausted":
      return `${name}连续启动失败，已暂停自动恢复`;
    case "install_integrity_unavailable":
      return `${name}的运行环境校验未通过`;
    default:
      return `${name}暂时无法使用`;
  }
}

export function ServiceRecoveryNotice() {
  const bridge = useConnectionStore((state) => state.bridge);
  const voice = useConnectionStore((state) => state.voice);
  return (
    <>
      {bridge && <RecoveryAction key={`bridge-${bridge.revision}`} target={bridge} />}
      {voice && <RecoveryAction key={`voice-${voice.revision}`} target={voice} />}
    </>
  );
}

function RecoveryAction({ target }: { target: LocalServiceSnapshot }) {
  const [busy, setBusy] = useState(false);
  const message = serviceFailureMessage(target);
  if (!message) return null;
  const retry = async () => {
    setBusy(true);
    try {
      await retryLocalService(target);
    } catch {
      if (useConnectionStore.getState()[target.service]?.revision === target.revision) {
        toast.error("服务尚未恢复，请稍后再试");
      }
    } finally {
      setBusy(false);
    }
  };
  return (
    <div role="status" className="flex min-h-12 items-center gap-2 border-b border-border bg-surface py-2 pl-4 pr-(--chat-corner-clearance) text-sm">
      <span className="text-muted">{message}</span>
      {target.error?.retryable && (
        <Button size="xs" variant="outline" disabled={busy} onClick={() => void retry()}
          aria-label={target.service === "bridge" ? "重试恢复对话服务" : "重试恢复语音服务"}>
          {busy ? "正在核对…" : "重试恢复"}
        </Button>
      )}
    </div>
  );
}
