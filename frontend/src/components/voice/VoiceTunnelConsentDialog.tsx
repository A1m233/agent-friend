import { ConfirmDialog } from "@/components/ui";

interface VoiceTunnelConsentDialogProps {
  open: boolean;
  onConfirm: () => void;
  onCancel: () => void;
}

export function VoiceTunnelConsentDialog({
  open,
  onConfirm,
  onCancel,
}: VoiceTunnelConsentDialogProps) {
  return (
    <ConfirmDialog
      open={open}
      title="确认语音通话前提"
      description="确认后，应用会启动 Cloudflare Quick Tunnel，让火山云能通过临时公网地址连接这台电脑的语音服务。"
      confirmLabel="我已确认，继续拨号"
      cancelLabel="取消"
      confirmDelaySeconds={3}
      layout="stacked"
      align="center"
      showCloseButton={false}
      overlayClassName="bg-transparent"
      contentClassName="w-[min(420px,calc(100vw-2rem))] max-w-none rounded-2xl bg-bg/95 shadow-2xl"
      onConfirm={onConfirm}
      onCancel={onCancel}
    >
      <div className="space-y-2 text-sm text-muted">
        <p>应用会记住本次确认。以后拨号时会自动准备隧道，挂断后会尝试关闭它。</p>
        <p>如果无法建立隧道，本次通话将无法接通。</p>
      </div>
    </ConfirmDialog>
  );
}
