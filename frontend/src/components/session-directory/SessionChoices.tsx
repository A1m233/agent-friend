import type { ReactNode } from "react";
import { Button, Input } from "@/components/ui";
import type { SessionSummary } from "@/types/meta";
import { SessionWindow } from "./SessionWindow";
import type { useSessionChoices } from "./useSessionChoices";

export function SessionChoices({
  choices, label, empty = "暂无最近会话", renderRow, estimateSize = 40, className = "h-56",
}: {
  choices: ReturnType<typeof useSessionChoices>;
  label: string;
  empty?: string;
  renderRow: (session: SessionSummary) => ReactNode;
  estimateSize?: number;
  className?: string;
}) {
  const { filter, setFilter, query, directory } = choices;
  const message = directory.loading && !directory.loaded
    ? "正在加载会话…"
    : query ? "没有匹配的会话" : empty;
  return (
    <div className="flex min-w-0 flex-col gap-2">
      <Input
        type="search"
        aria-label={`搜索${label}`}
        placeholder="搜索会话"
        value={filter}
        onChange={(event) => setFilter(event.target.value)}
      />
      {directory.error && directory.items.length === 0 && (
        <Button variant="outline" size="sm" onClick={() => void directory.refresh()}>
          加载会话失败，点击重试
        </Button>
      )}
      <SessionWindow
        directory={directory}
        items={directory.items}
        queryKey={query}
        aria-label={label}
        className={className}
        estimateSize={estimateSize}
        renderRow={renderRow}
        empty={!directory.error && <p className="p-3 text-sm text-muted">{message}</p>}
      />
    </div>
  );
}
