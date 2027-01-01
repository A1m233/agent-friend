import { useState } from "react";
import { ChevronDown } from "lucide-react";
import { toast } from "sonner";
import {
  Button,
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuTrigger,
  Input,
} from "@/components/ui";
import { DEFAULT_SETTINGS, isPetFrameRateLimit, useSetting } from "@/lib/settings";
import { SettingsRow } from "./SettingsRow";

const PRESETS = [15, 30, 60, 120, 0];

export function PetFrameRateSetting() {
  const [limit, setLimit] = useSetting("petFrameRateLimit");
  const [draft, setDraft] = useState<string | null>(null);

  const commitDraft = () => {
    if (draft === null) return;
    setDraft(null);
    const text = draft.trim();
    const value = Number(text);
    // Only the menu can opt into unlimited rendering. In particular, Number("") is zero.
    if (!/^\d+$/.test(text) || !isPetFrameRateLimit(value) || value === 0) {
      toast.error("请输入有效的正整数，或在菜单中选择“不限制”");
      return;
    }
    if (value !== limit) void setLimit(value);
  };

  return (
    <SettingsRow
      label="帧率上限"
      tooltip="可输入帧率或选择预设，所有桌宠模型共用。降低帧率可减少资源占用。拖动时临时不限制，停下后恢复。实际帧率受设备和系统影响。"
    >
      <div className="flex w-48 items-center rounded-md border border-border shadow-xs" data-update-blocked={draft !== null}>
        <Input
          aria-label="帧率上限"
          className="h-8 flex-1 border-0 text-right tabular-nums shadow-none"
          inputMode="numeric"
          value={draft ?? (limit === 0 ? "不限制" : String(limit))}
          onFocus={(event) => event.currentTarget.select()}
          onChange={(event) => setDraft(event.target.value)}
          onBlur={commitDraft}
          onKeyDown={(event) => {
            if (event.nativeEvent.isComposing) return;
            if (event.key === "Enter") {
              event.preventDefault();
              event.currentTarget.blur();
            } else if (event.key === "Escape") {
              event.preventDefault();
              event.stopPropagation();
              setDraft(null);
            }
          }}
        />
        {(draft !== null || limit !== 0) && <span className="text-sm text-muted">FPS</span>}
        <DropdownMenu onOpenChange={(open) => { if (open) setDraft(null); }}>
          <DropdownMenuTrigger asChild>
            <Button type="button" variant="ghost" size="icon-sm" aria-label="选择帧率上限">
              <ChevronDown />
            </Button>
          </DropdownMenuTrigger>
          <DropdownMenuContent align="end" className="w-48">
            <DropdownMenuRadioGroup
              value={String(limit)}
              onValueChange={(value) => {
                if (Number(value) !== limit) void setLimit(Number(value));
              }}
            >
              {PRESETS.map((value) => (
                <DropdownMenuRadioItem key={value} value={String(value)}>
                  {value === 0 ? "不限制" : `${value} FPS`}
                  {value === DEFAULT_SETTINGS.petFrameRateLimit && <span className="text-muted">默认</span>}
                </DropdownMenuRadioItem>
              ))}
            </DropdownMenuRadioGroup>
          </DropdownMenuContent>
        </DropdownMenu>
      </div>
    </SettingsRow>
  );
}
