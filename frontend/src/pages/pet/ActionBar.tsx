import { InnerActivityIcon } from "@/components/app/InnerActivityIcon";
import { openInnerActivity } from "@/lib/open-inner-activity";
import {
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  type ComponentProps,
  type CSSProperties,
  type MouseEventHandler,
  type ReactNode,
} from "react";
import {
  Bell,
  BookOpen,
  Brain,
  ChevronDown,
  ChevronLeft,
  ChevronRight,
  ChevronUp,
  Clock3,
  Lock,
  ListTodo,
  Maximize2,
  MessageSquare,
  MessageSquareDashed,
  Minimize2,
  Phone,
  Plug,
  ScrollText,
  Settings,
  SlidersHorizontal,
  Trash2,
  Unlock,
} from "lucide-react";

import { FeedbackIcon } from "@/components/app/FeedbackIcon";
import {
  Button,
  TooltipButton,
  TooltipProvider,
} from "@/components/ui";

import { derivePageState } from "./actionBarPaging";
import { useActionBarPaging } from "./useActionBarPaging";
import { useActionBarTooltip } from "./useActionBarTooltip";
import { isFiniteRect, isFiniteViewport } from "./petGeometry";
import type { AccessoryLayout } from "@/pet/accessoryLayout/geometry";
import { actionBarPageCapacity, readAccessorySpacing } from "@/pet/accessoryLayout/actionBarMetrics";
import { publishAnchorDiagnostics } from "@/pet/anchorDiagnostics";
import type { PetAvatarSize } from "@/lib/settings";
import type { PetRect, PetViewport } from "./petDisplayProfile";
import type { NotificationDebugScenario } from "@/types/notification";

/**
 * 019 · 桌宠操作栏 sprite-relative DOM 浮动（design §2.4 / R-4.x）。
 *
 * 17a 接缝点（design §3.6）100% 不动：
 * - 浮动定位：消费 pet 页统一计算的 accessory layout，与气泡共同选择横/竖布局
 * - 显隐机制：由 PetApp 条件渲染（PIXI sprite hover bridge + DOM 自身 onMouseEnter/Leave 双触发）
 * - 命中机制：容器 + 每颗按钮标 `data-hit`（usePetPassthrough DOM hit-test 优先承担）
 *
 * 019 重做点：
 * - 容器：垂直 flex → 横向 chip（背景 + 圆角 + 边框 + shadow，颜色全 token）
 * - 按钮：文字 button → icon-only TooltipButton（lucide icon + tooltip）
 * - 分页：按钮总数 > PAGE_SIZE 时启用可连续滚动的图标带和前后箭头；
 *   箭头按钮常驻，首末页只切 disabled，避免翻页时滚动视口跳动。
 * - dev 注入按钮：位于 carousel 末尾，仍 `import.meta.env.DEV` gate
 *
 * 分页判定逻辑抽到 [`actionBarPaging.ts`](./actionBarPaging.ts) 纯函数 `derivePageState`（独立单测）。
 */

interface Props {
  accessoryLayout: AccessoryLayout | null;
  actionBarAnchor: { x: number; y: number; w: number; h: number };
  viewport: PetViewport;
  onMouseEnter: MouseEventHandler<HTMLDivElement>;
  onMouseLeave: MouseEventHandler<HTMLDivElement>;
  onOpenChat: () => void;
  onOpenOnboarding: () => void;
  onOpenScheduledTasks: () => void;
  onOpenTodos: () => void;
  petAvatarSize: PetAvatarSize;
  onCollapseToEdge: () => void;
  onRestoreNormal: () => void;
  /** 019 新：调 open_settings invoke 弹设置窗口 */
  onOpenSettings: () => void;
  onOpenFeedback: () => void;
  /** 022 新：打开 IM 接入窗口 */
  onOpenIMConnect: () => void;
  onStartVoiceCall: () => void;
  voiceCallActive: boolean;
  passthroughDisabled: boolean;
  onTogglePassthrough: () => void;
  memoryInspectorEnabled: boolean;
  onOpenMemoryInspector: () => void;
  onOpenLive2DDebugger: () => void;
  onInjectShort: () => void;
  onInjectLong: () => void;
  onInjectReminder: () => void;
  onClearDebugNotifications: () => void;
}

interface BtnDef {
  icon: ReactNode;
  tooltip: string;
  onClick: () => void;
  debugAction?: NotificationDebugScenario | "clear";
}

/** Radix couples flip and shift; this page keeps its side and shifts only across it. */
function OutwardTooltipButton({
  boundary,
  scale = 1,
  icon,
  tooltip,
  tooltipSide = "top",
  tooltipDelayMs,
  tooltipRootProps,
  tooltipContentProps,
  size = "icon-sm",
  variant = "ghost",
  ...props
}: ComponentProps<typeof TooltipButton> & { boundary: PetRect | null; scale?: number }) {
  const [trigger, setTrigger] = useState<HTMLButtonElement | null>(null);
  const [content, setContent] = useState<HTMLDivElement | null>(null);
  const [position, setPosition] = useState({ alignOffset: 0, sideOffset: 0, scroll: false });
  const spacing = readAccessorySpacing() * scale;
  const horizontal = tooltipSide === "top" || tooltipSide === "bottom";
  const maxWidth = boundary ? Math.min(boundary.w, 64 * spacing) : undefined;
  const maxHeight = boundary?.h;

  useLayoutEffect(() => {
    if (!boundary || !trigger || !content) return;
    const update = () => {
      const rect = trigger.getBoundingClientRect();
      // Layout dimensions exclude the shared tooltip's entrance scale animation.
      const extent = horizontal ? content.offsetWidth : content.offsetHeight;
      const start = horizontal ? rect.left : rect.top;
      const triggerExtent = horizontal ? rect.width : rect.height;
      const lower = horizontal ? boundary.x : boundary.y;
      const upper = lower + (horizontal ? boundary.w : boundary.h) - extent;
      const centered = start + (triggerExtent - extent) / 2;
      const alignOffset = Math.max(lower, Math.min(upper, centered)) - start;
      const mainGap = tooltipSide === "top" ? rect.top - boundary.y - boundary.h
        : tooltipSide === "bottom" ? boundary.y - rect.bottom
          : tooltipSide === "left" ? rect.left - boundary.x - boundary.w
            : boundary.x - rect.right;
      // TooltipContent's shared Arrow is size-2.5; Radix adds its height itself.
      const sideOffset = mainGap - 2.5 * spacing;
      const scroll = content.scrollHeight > boundary.h;
      setPosition((previous) => previous.alignOffset === alignOffset &&
        previous.sideOffset === sideOffset && previous.scroll === scroll
        ? previous : { alignOffset, sideOffset, scroll });
    };
    update();
    const observer = new ResizeObserver(update);
    observer.observe(trigger);
    observer.observe(content);
    window.addEventListener("resize", update);
    return () => {
      observer.disconnect();
      window.removeEventListener("resize", update);
    };
  }, [boundary, content, horizontal, maxHeight, spacing, tooltipSide, trigger]);

  if (!boundary) {
    return (
      <Button {...props} size={size} variant={variant} aria-label={props["aria-label"] ?? tooltip}>
        {icon}
      </Button>
    );
  }

  return (
    <TooltipButton
      {...props}
      icon={icon}
      tooltip={tooltip}
      tooltipDelayMs={tooltipDelayMs}
      tooltipRootProps={tooltipRootProps}
      size={size}
      variant={variant}
      ref={setTrigger}
      tooltipSide={tooltipSide}
      tooltipContentProps={{
        ...tooltipContentProps,
        ref: setContent,
        avoidCollisions: false,
        align: "start",
        alignOffset: position.alignOffset,
        sideOffset: position.sideOffset,
        style: {
          // Portals do not inherit the menu's transform. Scale their tokens in
          // overlay CSS space, leaving Radix positioning/animation untouched.
          "--spacing": `${spacing}px`,
          fontSize: `calc(var(--font-size-xs) * ${scale})`,
          borderRadius: `calc(var(--radius-md) * ${scale})`,
          maxWidth,
          maxHeight,
          // Keep the arrow visible normally; exceptionally small areas scroll text.
          overflowY: position.scroll ? "auto" : undefined,
        } as CSSProperties,
      }}
    />
  );
}

export function ActionBar({
  accessoryLayout,
  actionBarAnchor,
  viewport,
  onMouseEnter,
  onMouseLeave,
  onOpenChat,
  onOpenOnboarding,
  onOpenScheduledTasks,
  onOpenTodos,
  petAvatarSize,
  onCollapseToEdge,
  onRestoreNormal,
  onOpenSettings,
  onOpenFeedback,
  onOpenIMConnect,
  onStartVoiceCall,
  voiceCallActive,
  passthroughDisabled,
  onTogglePassthrough,
  memoryInspectorEnabled,
  onOpenMemoryInspector,
  onOpenLive2DDebugger,
  onInjectShort,
  onInjectLong,
  onInjectReminder,
  onClearDebugNotifications,
}: Props) {
  const rootRef = useRef<HTMLDivElement | null>(null);
  const buttons: BtnDef[] = [
    { icon: <MessageSquare />, tooltip: "打开对话", onClick: onOpenChat },
    { icon: <InnerActivityIcon />, tooltip: "内心活动", onClick: () => void openInnerActivity() },
    { icon: <ListTodo />, tooltip: "待办", onClick: onOpenTodos },
    { icon: <Clock3 />, tooltip: "定时任务", onClick: onOpenScheduledTasks },
    petAvatarSize === "mini"
      ? { icon: <Maximize2 />, tooltip: "恢复桌宠大小", onClick: onRestoreNormal }
      : { icon: <Minimize2 />, tooltip: "缩小桌宠并移动到边上", onClick: onCollapseToEdge },
    { icon: <Plug />, tooltip: "接入 IM", onClick: onOpenIMConnect },
    { icon: <FeedbackIcon />, tooltip: "反馈与诊断", onClick: onOpenFeedback },
    { icon: <Settings />, tooltip: "打开设置", onClick: onOpenSettings },
    {
      icon: <Phone />,
      tooltip: voiceCallActive ? "查看通话（功能已陈旧）" : "语音通话（功能已陈旧）",
      onClick: onStartVoiceCall,
    },
  ];
  if (import.meta.env.DEV) {
    buttons.push({
      icon: passthroughDisabled ? <Unlock /> : <Lock />,
      tooltip: passthroughDisabled ? "穿透 OFF · 点开" : "穿透 ON · 点关",
      onClick: onTogglePassthrough,
    });
  }
  if (memoryInspectorEnabled) {
    buttons.push({ icon: <Brain />, tooltip: "记忆面板", onClick: onOpenMemoryInspector });
  }
  if (import.meta.env.DEV) {
    buttons.push(
      { icon: <MessageSquareDashed />, tooltip: "调试短通知（不调用模型）", onClick: onInjectShort, debugAction: "short" },
      { icon: <ScrollText />, tooltip: "调试长通知（不调用模型）", onClick: onInjectLong, debugAction: "long" },
      { icon: <Bell />, tooltip: "调试通知队列（不调用模型）", onClick: onInjectReminder, debugAction: "stack" },
      { icon: <Trash2 />, tooltip: "清空调试通知（不影响真实通知）", onClick: onClearDebugNotifications, debugAction: "clear" },
      { icon: <SlidersHorizontal />, tooltip: "Live2D 调试器", onClick: onOpenLive2DDebugger },
      { icon: <BookOpen />, tooltip: "新手引导", onClick: onOpenOnboarding },
    );
  }

  const [strip, setStrip] = useState<HTMLDivElement | null>(null);
  const tooltipFor = useActionBarTooltip(strip);
  const layout = accessoryLayout?.actionBar ?? null;
  const scale = layout?.scale ?? 1;
  const isVertical = layout?.orientation === "vertical";
  const pageSize = actionBarPageCapacity(
    buttons.length,
    (isVertical ? layout?.height : layout?.width) ?? 0,
    isVertical,
    readAccessorySpacing() * scale,
  );
  const { currentPage, canScrollPrev, canScrollNext, scrollByPage } = useActionBarPaging(
    strip, isVertical, pageSize, buttons.length, rootRef,
  );
  const pageState = derivePageState({
    buttonCount: buttons.length,
    pageSize,
    currentPage,
  });
  const { needsCarousel } = pageState;

  const hasValidGeometry =
    isFiniteRect(actionBarAnchor) && isFiniteViewport(viewport);
  const left = layout?.left ?? 0;
  const top = layout?.top ?? 0;
  const layoutWidth = layout?.width ?? 0;
  const layoutHeight = layout?.height ?? 0;
  const actionBarCenterX = left + layoutWidth / 2;
  const anchorCenterX = hasValidGeometry
    ? actionBarAnchor.x + actionBarAnchor.w / 2
    : 0;
  const tooltipSide = accessoryLayout?.side ?? "top";
  const tooltipBoundary = accessoryLayout?.tooltipBoundary ?? null;
  const showPrev = needsCarousel && canScrollPrev;
  const showNext = needsCarousel && canScrollNext;
  const style: CSSProperties = {
    position: "fixed",
    left,
    top,
    width: layoutWidth / scale,
    height: layoutHeight / scale,
    transform: `scale(${scale})`,
    transformOrigin: "top left",
  };
  const computedCenterX = actionBarCenterX;
  const tooltipContentProps = {
    "data-hit": "actionbar-tooltip",
    onMouseEnter,
    onMouseLeave,
  };

  useEffect(() => {
    if (!import.meta.env.DEV) return;
    if (!hasValidGeometry || !layout) return;
    const rect = rootRef.current?.getBoundingClientRect();
    publishAnchorDiagnostics({
      actionBarAnchor,
      actionBarComputed: { x: left, y: top, w: layout.width, h: layout.height },
      actionBarRect: rect
        ? { x: rect.x, y: rect.y, w: rect.width, h: rect.height }
        : null,
    });
    return () => {
      publishAnchorDiagnostics({
        actionBarComputed: null,
        actionBarRect: null,
      });
    };
  }, [actionBarAnchor, hasValidGeometry, layout, left, top]);

  const renderActionButton = (button: BtnDef, key: string | number) => (
    <OutwardTooltipButton
      key={key}
      tooltipRootProps={tooltipFor(button.tooltip)}
      icon={button.icon}
      tooltip={button.tooltip}
      tooltipSide={tooltipSide}
      boundary={tooltipBoundary}
      scale={scale}
      tooltipContentProps={tooltipContentProps}
      onClick={button.onClick}
      aria-label={button.tooltip}
      data-pet-action={button.tooltip}
      data-notification-debug={button.debugAction}
      data-hit
    />
  );

  const renderPageArrow = (
    direction: "prev" | "next",
    onClick: () => void,
    disabled: boolean,
  ) => {
    const isPrev = direction === "prev";
    const icon = isPrev ? (
      isVertical ? (
        <ChevronUp />
      ) : (
        <ChevronLeft />
      )
    ) : isVertical ? (
      <ChevronDown />
    ) : (
      <ChevronRight />
    );

    return (
      <div className="flex size-8 shrink-0 items-center justify-center">
        <OutwardTooltipButton
          icon={icon}
          tooltip={isPrev ? "上一页" : "下一页"}
          aria-label={isPrev ? "上一页" : "下一页"}
          tooltipSide={tooltipSide}
          boundary={tooltipBoundary}
          scale={scale}
          tooltipDelayMs={500}
          tooltipContentProps={tooltipContentProps}
          className="rounded-full"
          disabled={disabled}
          onClick={onClick}
          data-hit
        />
      </div>
    );
  };

  const actions = buttons.map((button) => renderActionButton(button, button.tooltip));

  if (!hasValidGeometry || !layout) return null;

  return (
    <TooltipProvider delayDuration={0}>
      <div
        ref={rootRef}
        data-hit
        data-actionbar-page={currentPage}
        data-anchor-diagnostics={import.meta.env.DEV ? "actionbar" : undefined}
        data-anchor-actionbar-anchor-center-x={
          import.meta.env.DEV && hasValidGeometry ? anchorCenterX : undefined
        }
        data-anchor-actionbar-center-x={
          import.meta.env.DEV && hasValidGeometry ? computedCenterX : undefined
        }
        data-anchor-delta-anchor-x={
          import.meta.env.DEV && hasValidGeometry
            ? computedCenterX - anchorCenterX
            : undefined
        }
        style={style}
        className={`flex ${
          isVertical ? "flex-col items-center" : "items-center"
        } gap-1 rounded-2xl bg-bg/95 border border-border shadow-lg px-2 py-1.5`}
        onMouseEnter={onMouseEnter}
        onMouseLeave={onMouseLeave}
      >
        {needsCarousel ? (
          <>
            {renderPageArrow("prev", () => scrollByPage(-1), !showPrev)}
            <div
              ref={setStrip}
              data-actionbar-strip
              className={`flex flex-1 items-center gap-1 overscroll-contain [scrollbar-width:none] [&>*]:shrink-0 ${isVertical
                ? "min-h-0 flex-col overflow-y-auto overflow-x-hidden"
                : "min-w-0 overflow-x-auto overflow-y-hidden"}`}
            >
              {actions}
            </div>
            {renderPageArrow("next", () => scrollByPage(1), !showNext)}
          </>
        ) : actions}
      </div>
    </TooltipProvider>
  );
}
