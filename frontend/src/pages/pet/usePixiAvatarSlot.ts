import { observePetRenderer, type PetRendererObserver } from "@/pet/renderEvidence/observe";
import { drivePetTicker, notifyPetDrag, subscribePetDrawable } from "@/pet/renderClock";
import { useCallback, useEffect, useRef, useState, type RefObject } from "react";
import * as PIXI from "pixi.js";
import type { PetInteractionCallbacks } from "./usePetInteractions";
import { findVisibleRegion } from "@/pet/petAlphaHitTest";
import type { PetDisplayProfile, PetRect } from "./petDisplayProfile";
import type { PetWebviewDisplayContext } from "./petWebviewDisplayContext";
import { syncPixiRendererDpr } from "@/pet/avatarRuntime/pixiRendererDpr";
import { isPrimaryPointerButton } from "@/pet/pointerInput";

/**
 * 17a · PIXI canvas + avatar-slot Container 生命周期 hook（design §5.1 ~ §5.3）。
 *
 * 职责：
 * - 在 stageRef 内挂 PIXI v8 Application（按容器尺寸 + autoDensity + DPR；
 *   StrictMode 双 mount cleanup pattern：cancelled flag + destroy 顺序沿
 *   macOS spike §5.5.7 / Win spike §6.4.4.7 同款）
 * - 建 avatar-slot `PIXI.Container`；正常加载阶段保持透明，真模型 ready 后才出现，
 *   避免启动时先闪一下占位形象
 * - drag handler（pointerdown / globalpointermove / pointerup / pointerupoutside）
 * - sprite world position 上报：mount 完成同步 + drag 期间**每帧都发**（无节流，
 *   交给 pet 页统一计算 ActionBar 与 bubble 的位置，不叠加原生跟随轮询）
 *
 * 17b 接缝（design §7）：5 个接缝点中 #2 / #3 / #4 / #5 全部挂在外层 slot Container
 * 上；17b 替 slot 内 children 为 Live2DSprite 时不重接。hook 返回 `{ slotRef, appRef }`
 * 暴露给 18 `usePetLive2D` 接力（18 design §6.1 / §6.2）。
 *
 * **AC-6 hover 不在本 hook 内承载**：PIXI pointerover/out 在原生鼠标切回穿透后
 * true（cursor 离开 sprite 之后）后不再触发，会导致 hover state stuck；改由
 * `usePetPassthrough` 用可见期间的 Rust cursor 数据驱动 `setCursorOnSprite`。
 */

export interface UsePixiAvatarSlotHandles {
  /** avatar-slot Container ref；mount 完成后 .current = slot，cleanup 时回 null。 */
  slotRef: RefObject<PIXI.Container | null>;
  /**
   * PIXI Application 实例。**用 useState 而不是 ref**：PIXI 异步 init 完成时下游 hook
   * （`usePetLive2D`）才能收到信号重新跑 useEffect 加载 Live2DSprite——ref.current 赋值不
   * 触发 React render，下游 useEffect 永远错过 ready 窗口。
   */
  app: PIXI.Application | null;
  modelReady?: PetRendererObserver["modelReady"];
  /**
   * 让下游 hook（如 `usePetLive2D` 在 Live2DSprite ready 后）触发重新 alpha-scan 锁定 visible bounds。
   *
   * 为什么需要：alpha-scan 是 one-shot 锁定（防抖动）。Live2DSprite ready / fallback
   * placeholder 注入后调此方法，清掉 cachedOffset 让 ticker 下一帧重新扫定到当前真实
   * visible bounds。
   */
  invalidateAnchor: () => void;
  /**
   * 18b Win mixed DPR mitigation（issue 012）：alpha-scan readPixels 在 Win 多屏不同 DPR
   * 配置下取错位像素 / 全空白时整体降级到 17a 矩形行为。
   *
   * `usePetPassthrough` 读此 ref，true 时跳过 `alphaHitTest` 改用矩形命中（= 17a）。
   * `invalidateAnchor` 时此 ref 一并重置（空 slot / fallback → Hiyori 切换可能扫到真像素，重试一次）。
   *
   * mac / Win 单屏 / Win 多屏同 DPR：alpha-scan 正常工作，此 ref 恒 false。
   */
  alphaScanGivenUpRef: RefObject<boolean>;
}

const DRAG_MOVE_THRESHOLD_PX = 5;
const CLICK_MAX_DURATION_MS = 300;
const DRAG_VELOCITY_NORM_PX_PER_SECOND = 1200;
const DRAG_MIN_DT_SECONDS = 1 / 120;

export interface UsePixiAvatarSlotOptions {
  /** 024 · 用 ref 延迟绑定 callbacks，避免 App.tsx hooks 调用顺序循环。 */
  interactionsRef?: RefObject<PetInteractionCallbacks | null>;
  initialAnchorPoint?: { x: number; y: number } | null;
  displayProfile?: PetDisplayProfile;
  displayContext?: PetWebviewDisplayContext;
}

export function usePixiAvatarSlot(
  stageRef: RefObject<HTMLDivElement | null>,
  setSpriteScreen: (s: { x: number; y: number; w: number; h: number } | null) => void,
  setIsDragging: (v: boolean) => void,
  options: UsePixiAvatarSlotOptions = {},
): UsePixiAvatarSlotHandles {
  const slotRef = useRef<PIXI.Container | null>(null);
  const [surface, setSurface] = useState<{
    app: PIXI.Application;
    modelReady: PetRendererObserver["modelReady"];
  } | null>(null);
  const app = surface?.app ?? null;
  // ref 而非 useEffect 局部变量：让 invalidateAnchor 能从 hook 顶部清掉
  const cachedOffsetRef = useRef<
    {
      dx: number;
      dy: number;
      w: number;
      h: number;
      centroidDx: number;
      centroidDy: number;
    } | null
  >(null);
  // 18b Win mixed DPR mitigation（issue 012）：alpha-scan 在 readPixels 不可用时整体降级
  // 到 17a 矩形行为。useRef 暴露给 usePetPassthrough 同步读，避免再起一条 React state 链路。
  const alphaScanGivenUpRef = useRef(false);
  const resetScanRef = useRef<(() => void) | null>(null);
  const interactionsRef = options.interactionsRef;
  const displayProfileRef = useRef<PetDisplayProfile | null>(
    options.displayProfile ?? null,
  );
  const displayContextRef = useRef<PetWebviewDisplayContext | null>(
    options.displayContext ?? null,
  );
  const lastAppliedPlacementKeyRef = useRef<string | null>(null);
  const displayContextDpr = options.displayContext?.dpr ?? null;

  displayProfileRef.current = options.displayProfile ?? null;
  displayContextRef.current = options.displayContext ?? null;

  const invalidateAnchor = useCallback(() => {
    cachedOffsetRef.current = null;
    // 空 slot / fallback → Hiyori 切换：Hiyori 像素更多，可能扫到（mac 第一次切换就是这场景）
    // Win mixed DPR 下重试还是会再次触发降级，无副作用
    alphaScanGivenUpRef.current = false;
    resetScanRef.current?.();
  }, []);

  useEffect(() => {
    const stage = stageRef.current;
    if (!stage) return;

    let cancelled = false;
    let appInstance: PIXI.Application | null = null;
    let stopEvidence = () => {};
    let stopRendering = () => {};
    const initialAnchorPoint = options.initialAnchorPoint ?? null;

    void (async () => {
      const pixi = new PIXI.Application();
      await pixi.init({
        backgroundAlpha: 0,
        autoStart: false,
        sharedTicker: false,
        // Pixi ResizePlugin also calls render() on resize, outside the pet clock.
        width: stage.clientWidth || window.innerWidth,
        height: stage.clientHeight || window.innerHeight,
        antialias: true,
        autoDensity: true,
        resolution: (displayContextRef.current?.dpr ?? window.devicePixelRatio) || 1,
        // 18 · 让 alpha hit-test 能 readPixels 取上一帧 framebuffer alpha
        // （Live2D 形象不透明像素轮廓判定，让 cursor 在透明区精确穿透）
        preserveDrawingBuffer: true,
      });

      // StrictMode 双 mount 防泄漏：cancelled flag 在 cleanup 设 true，
      // 异步 init 完成后若已取消则直接 destroy，不挂 canvas
      if (cancelled) {
        pixi.destroy(true, { children: true, texture: true });
        return;
      }
      appInstance = pixi;
      // Static slots get real pointer events. Only remove this canvas's synthetic
      // move listener, leaving Ticker.system and unrelated consumers intact.
      if (PIXI.EventsTicker.domElement === pixi.canvas) {
        PIXI.EventsTicker.removeTickerListener();
      }
      const evidence = observePetRenderer(pixi.renderer, pixi.ticker, pixi.canvas, "pixi8");
      stopEvidence = evidence.dispose;
      stage.appendChild(pixi.canvas);

      // —— avatar slot Container：启动阶段不绘制可见占位，避免真模型 ready 前闪一下 ——
      const slot = new PIXI.Container();
      slot.label = "avatar-slot";
      slot.eventMode = "static";
      slot.cursor = "grab";
      // hitArea 由 ticker 内每帧从 slot.getBounds() 推出（跟随 17b Live2DSprite 加载 / 改尺寸时
      // 自动同步），让 PIXI 事件系统总是用与视觉一致的命中区。初始空 slot 不接收拖拽，
      // 等真模型 / 失败 fallback 有 bounds 后再同步。
      slot.hitArea = new PIXI.Rectangle(-1, -1, 2, 2);

      // 初始位置 = 屏幕中心
      slot.x = pixi.screen.width / 2;
      slot.y = pixi.screen.height / 2;
      pixi.stage.addChild(slot);
      slotRef.current = slot;
      // PIXI app + slot 都已就绪 → 触发 React render，让 usePetLive2D 收到 app 非 null 信号
      setSurface({ app: pixi, modelReady: evidence.modelReady });

      // —— sprite world position 上报 ——
      //
      // 18 · alpha-scan 一次锁定 visible bounds 在 cachedOffsetRef 内（hook 顶部 useRef，
      // 让 invalidateAnchor 从外部清掉触发重扫）。drag 时只更新 slot.x/y，spriteScreen 跟随。
      let initialAnchorAligned = initialAnchorPoint === null;
      let nullScanCount = 0;
      const captureFrame = (bounds: PetRect | null) => ({
        x: slot.x,
        y: slot.y,
        scale: slot.scale.x,
        width: pixi.canvas.width,
        height: pixi.canvas.height,
        bounds,
      });
      const matchesFrame = (frame: ReturnType<typeof captureFrame>) =>
        frame.x === slot.x && frame.y === slot.y && frame.scale === slot.scale.x &&
        frame.width === pixi.canvas.width && frame.height === pixi.canvas.height;
      let clippedFrame: ReturnType<typeof captureFrame> | null = null;

      resetScanRef.current = () => {
        clippedFrame = null;
        nullScanCount = 0;
        if (initialAnchorPoint) {
          initialAnchorAligned = false;
        }
      };

      // 拖动可能发生在两帧之间。先丢弃旧画面的裁边样本，
      // 等新位置实际渲染后才重扫，避免把旧像素绑定到新位置。
      const canScan = () => {
        if (cachedOffsetRef.current || alphaScanGivenUpRef.current) return false;
        if (!clippedFrame) return true;
        if (!matchesFrame(clippedFrame)) {
          clippedFrame = captureFrame(null);
          return false;
        }
        return !clippedFrame.bounds && !dragArmed;
      };

      // 有裁边样本时可按几何中心定位，不能一直等待完整轮廓而把拖动吸回初始锚点。
      const canPlace = () =>
        cachedOffsetRef.current !== null || clippedFrame !== null || alphaScanGivenUpRef.current;

      const computeBounds = () => {
        const cached = cachedOffsetRef.current;
        if (cached) {
          const scaleX = slot.scale.x || 1;
          const scaleY = slot.scale.y || 1;
          return {
            x: slot.x + cached.dx * scaleX,
            y: slot.y + cached.dy * scaleY,
            w: cached.w * scaleX,
            h: cached.h * scaleY,
          };
        }
        // alpha-scan 还没成功锁定 → 用 slot.getBounds() fallback
        const b = slot.getBounds();
        if (b.width <= 0 || b.height <= 0) return null;
        return { x: b.minX, y: b.minY, w: b.width, h: b.height };
      };

      const computePlacementAnchorPoint = () => {
        const cached = cachedOffsetRef.current;
        if (!cached) return null;
        const scaleX = slot.scale.x || 1;
        const scaleY = slot.scale.y || 1;
        return {
          x: slot.x + cached.centroidDx * scaleX,
          y: slot.y + cached.centroidDy * scaleY,
        };
      };

      const readAlignedBounds = () => {
        let bounds = computeBounds();
        if (!bounds) return null;
        if (initialAnchorAligned || !initialAnchorPoint) return bounds;

        const dx = initialAnchorPoint.x - (bounds.x + bounds.w / 2);
        const dy = initialAnchorPoint.y - (bounds.y + bounds.h / 2);
        if (canPlace()) {
          initialAnchorAligned = true;
        }

        if (
          !Number.isFinite(dx) ||
          !Number.isFinite(dy) ||
          (Math.abs(dx) < 0.5 && Math.abs(dy) < 0.5)
        ) {
          return bounds;
        }

        slot.x += dx;
        slot.y += dy;
        bounds = computeBounds();
        return bounds;
      };

      const readScreenBounds = () => {
        const bounds = readAlignedBounds();
        // 裁边轮廓只用于当前画面的命中与操作栏定位，不能作为模型的完整局部边界。
        return clippedFrame?.bounds && matchesFrame(clippedFrame) ? clippedFrame.bounds : bounds;
      };

      const emitSpritePos = () => {
        const bounds = readScreenBounds();
        if (!bounds) return;
        const { x, y, w, h } = bounds;
        // React state 用 CSS px（驱动 ActionBar 定位）
        setSpriteScreen({ x, y, w, h });
      };

      const applyDisplayProfile = () => {
        const profile = displayProfileRef.current;
        if (!profile) return;
        const previousScaleX = slot.scale.x || 1;
        const previousScaleY = slot.scale.y || 1;
        const boundsBefore = computeBounds();
        if (!boundsBefore) return;

        slot.scale.set(profile.renderScale);

        const boundsAfterScale = computeBounds();
        if (!boundsAfterScale) return;
        const dx =
          boundsBefore.x + boundsBefore.w / 2 - (boundsAfterScale.x + boundsAfterScale.w / 2);
        const dy =
          boundsBefore.y + boundsBefore.h / 2 - (boundsAfterScale.y + boundsAfterScale.h / 2);
        if (
          previousScaleX !== slot.scale.x ||
          previousScaleY !== slot.scale.y
        ) {
          slot.x += dx;
          slot.y += dy;
        }

        const shouldApplyPlacement =
          lastAppliedPlacementKeyRef.current !== profile.placementKey;
        if (shouldApplyPlacement && profile.placementPoint) {
          if (profile.edge && !canPlace()) {
            return;
          }
          const boundsAfterCenteringScale = computeBounds();
          if (!boundsAfterCenteringScale) return;
          const placementAnchor =
            profile.edge && cachedOffsetRef.current
              ? computePlacementAnchorPoint()
              : {
                  x: boundsAfterCenteringScale.x + boundsAfterCenteringScale.w / 2,
                  y: boundsAfterCenteringScale.y + boundsAfterCenteringScale.h / 2,
                };
          if (!placementAnchor) return;
          slot.x += profile.placementPoint.x - placementAnchor.x;
          slot.y += profile.placementPoint.y - placementAnchor.y;
        }
        lastAppliedPlacementKeyRef.current = profile.placementKey;
      };

      // —— ticker 持续同步 + alpha-scan 推 visible bounds 一次锁定 ——
      //
      // 仅完整轮廓可以锁定为模型局部边界，裁边时等待位置、比例或画布变化。
      // - 第一次扫成功后锁定 visible 区域相对 slot.position 的 offset，spriteScreen 紧贴
      //   Hiyori 像素轮廓，gap 自动适配
      // - 之后 drag 时只更新 slot.x/y，spriteScreen 跟随
      // - **不重扫** → 没有 motion 引起的 visible bounds 抖动 → ActionBar / bubble 不抖
      // - **空 slot / fallback → Hiyori 切换**：`usePetLive2D` await sprite.ready 后调 `invalidateAnchor()`
      //   清掉锁，下一帧 ticker 重扫到真 Hiyori visible bounds
      //
      // 启动早期 sprite 还没渲染 / 全透明时 scanned 返 null，下一帧 ticker 再试，直到锁定。
      //
      // **Win mixed DPR 兜底**（issue 012）：Win 多屏不同 DPR 配置下 `gl.readPixels` 读到的
      // 像素位置跟 cursor logical px 坐标系不对齐。用户实测分支：`findVisibleBounds` 返
      // **null**（区域内一个 alpha > threshold 像素都没扫到，DPR 错位读到的全是空白）。
      //
      // 连续 ALPHA_SCAN_NULL_FRAMES 帧都返 null → 视为 readPixels 在 Win mixed DPR 下完全
      // 不可用，设 `alphaScanGivenUpRef.current = true`。下游 `usePetPassthrough` 跳过
      // `alphaHitTest` 改用矩形命中（= 17a 行为）。`computeBounds()` 也自然 fallback 到
      // `slot.getBounds()`（cachedOffset 没设）。整套等价 17a。
      //
      // **不能用 width ratio 判别**：mac 上 Hiyori 头+身体像素轮廓 width 占 slot 矩形
      // ~0.29（跟 issue 012 README 实测 Win 错位 width 91/320=0.28 几乎一样），用 ratio
      // 判别会误伤 mac 正常 alpha-scan。所以只用"持续返 null"这一信号。
      let lastBounds = { x: NaN, y: NaN, w: NaN, h: NaN };
      const ALPHA_SCAN_NULL_FRAMES = 30; // 0.5s @ 60Hz

      const syncBoundsIfChanged = () => {
        // readPixels sees the previous render. Cache its local bounds before
        // changing the slot transform for the next frame (including DPI changes).
        if (canScan()) {
          const slotBounds = slot.getBounds();
          if (slotBounds.width > 0 && slotBounds.height > 0) {
            const scanned = findVisibleRegion(pixi, {
              x: slotBounds.minX,
              y: slotBounds.minY,
              w: slotBounds.width,
              h: slotBounds.height,
            });
            if (scanned && !scanned.complete) {
              nullScanCount = 0;
              clippedFrame = captureFrame(scanned.bounds);
            } else if (scanned) {
              nullScanCount = 0;
              clippedFrame = null;
              const { bounds, centroid } = scanned;
              cachedOffsetRef.current = {
                dx: (bounds.x - slot.x) / (slot.scale.x || 1),
                dy: (bounds.y - slot.y) / (slot.scale.y || 1),
                w: bounds.w / (slot.scale.x || 1),
                h: bounds.h / (slot.scale.y || 1),
                centroidDx: (centroid.x - slot.x) / (slot.scale.x || 1),
                centroidDy: (centroid.y - slot.y) / (slot.scale.y || 1),
              };
            } else {
              // 区域内无 alpha > threshold 像素 —— 启动早期 sprite 没渲染好正常会出，
              // 但持续出说明 readPixels 在 Win mixed DPR 下取错位读全空白（issue 012 用户实测分支）
              nullScanCount += 1;
              if (nullScanCount >= ALPHA_SCAN_NULL_FRAMES) {
                alphaScanGivenUpRef.current = true;
                if (import.meta.env.DEV) {
                  console.warn(
                    `[anchor] alpha-scan 连续 ${ALPHA_SCAN_NULL_FRAMES} 帧 readPixels 全空白` +
                      `（Win 多屏 mixed DPR 特征），体系降级到 17a 矩形行为 · 见 issue 012`,
                  );
                }
              }
            }
          }
        }

        applyDisplayProfile();
        const bounds = readScreenBounds();
        if (!bounds) return;
        const { x, y, w, h } = bounds;
        if (
          Math.abs(x - lastBounds.x) < 0.5 &&
          Math.abs(y - lastBounds.y) < 0.5 &&
          Math.abs(w - lastBounds.w) < 0.5 &&
          Math.abs(h - lastBounds.h) < 0.5
        ) {
          return;
        }
        lastBounds = { x, y, w, h };
        setSpriteScreen({ x, y, w, h });
        slot.hitArea = new PIXI.Rectangle(
          (x - slot.x) / (slot.scale.x || 1),
          (y - slot.y) / (slot.scale.y || 1),
          w / (slot.scale.x || 1),
          h / (slot.scale.y || 1),
        );
      };
      pixi.ticker.add(syncBoundsIfChanged);

      // —— pointer handler：click vs drag 区分（024） ——
      let pointerStart: { x: number; y: number } | null = null;
      let slotStart: { x: number; y: number } | null = null;
      let lastPointer: { x: number; y: number } | null = null;
      let lastPointerTs = 0;
      let downTimestamp = 0;
      let dragArmed = false;

      function clampDragNorm(v: number): number {
        return Math.max(-1, Math.min(1, v));
      }

      slot.on("pointerdown", (e) => {
        if (!isPrimaryPointerButton(e)) return;
        pointerStart = { x: e.global.x, y: e.global.y };
        lastPointer = { x: e.global.x, y: e.global.y };
        lastPointerTs = performance.now();
        slotStart = { x: slot.x, y: slot.y };
        downTimestamp = performance.now();
        dragArmed = false;
        // 不立即 setIsDragging；等 globalpointermove 超阈值再进 drag
      });

      slot.on("globalpointermove", (e) => {
        if (!pointerStart || !slotStart || !lastPointer) return;
        const now = performance.now();
        const dx = e.global.x - pointerStart.x;
        const dy = e.global.y - pointerStart.y;

        if (!dragArmed) {
          if (Math.hypot(dx, dy) > DRAG_MOVE_THRESHOLD_PX) {
            dragArmed = true;
            setIsDragging(true);
            slot.cursor = "grabbing";
          } else {
            lastPointer = { x: e.global.x, y: e.global.y };
            lastPointerTs = now;
            return;
          }
        }

        const nextX = slotStart.x + dx;
        const nextY = slotStart.y + dy;
        if (nextX !== slot.x || nextY !== slot.y) notifyPetDrag(pixi.ticker, "move");
        slot.x = nextX;
        slot.y = nextY;

        const onSlotDragMove = interactionsRef?.current?.onSlotDragMove;
        if (onSlotDragMove) {
          // 024b：传按时间归一化的瞬时速度，避免 pointermove 频率变化导致晃动强弱漂移。
          const dt = Math.max((now - lastPointerTs) / 1000, DRAG_MIN_DT_SECONDS);
          const vx = (e.global.x - lastPointer.x) / dt;
          const vy = (e.global.y - lastPointer.y) / dt;
          onSlotDragMove(
            clampDragNorm(vx / DRAG_VELOCITY_NORM_PX_PER_SECOND),
            clampDragNorm(vy / DRAG_VELOCITY_NORM_PX_PER_SECOND),
          );
        }
        lastPointer = { x: e.global.x, y: e.global.y };
        lastPointerTs = now;

        // 每帧更新统一布局锚点，不叠加前端节流或原生位置轮询。
        emitSpritePos();
      });

      const finishPointer = () => {
        pointerStart = slotStart = lastPointer = null;
        if (!dragArmed) return;
        dragArmed = false;
        notifyPetDrag(pixi.ticker, "end");
        setIsDragging(false);
        slot.cursor = "grab";
        emitSpritePos();
      };
      const endPointer = (e: PIXI.FederatedPointerEvent) => {
        if (!pointerStart || !slotStart) return;
        if (!isPrimaryPointerButton(e)) return;
        const duration = performance.now() - downTimestamp;
        const dx = e.global.x - pointerStart.x;
        const dy = e.global.y - pointerStart.y;
        const dist = Math.hypot(dx, dy);
        const wasClick = !dragArmed && duration < CLICK_MAX_DURATION_MS && dist < DRAG_MOVE_THRESHOLD_PX;

        finishPointer();

        if (wasClick) {
          interactionsRef?.current?.onSlotClick?.(e);
        }
      };
      slot.on("pointerup", endPointer);
      slot.on("pointerupoutside", endPointer);
      const cancelPointer = (e: PointerEvent) => {
        if (e.isPrimary && pointerStart) finishPointer();
      };
      pixi.canvas.addEventListener("pointercancel", cancelPointer);

      let resizePending = true;
      const markResize = () => { resizePending = true; };
      window.addEventListener("resize", markResize);
      const stopVisibility = subscribePetDrawable((visible) => {
        if (visible) {
          markResize();
        } else {
          // A hidden window can miss pointerup. Do not resume an old drag.
          finishPointer();
        }
      });
      const stopClock = drivePetTicker(pixi.ticker, () => {
        if (!resizePending) return;
        resizePending = false;
        const { clientWidth: w, clientHeight: h } = stage;
        if (w > 0 && h > 0 && (w !== pixi.screen.width || h !== pixi.screen.height)) {
          pixi.renderer.resize(w, h);
        }
      });
      stopRendering = () => {
        stopClock();
        stopVisibility();
        pixi.canvas.removeEventListener("pointercancel", cancelPointer);
        window.removeEventListener("resize", markResize);
      };

      // AC-6 修复：原 PIXI slot.on("pointerover/out") → setHoverActionBar
      //   在 cursor 离开 sprite 后原生鼠标切回穿透，webview 不再
      //   收 pointer 事件，PIXI pointerout 不再触发 → hover state stuck 在 true。
      //   改由 usePetPassthrough 用 Rust 60Hz cursor channel 驱动 cursorOnSprite。

      // mount 完成同步发一次（填 Rust cache + React state，避免 follow loop 早起 tick 读到 None）
      emitSpritePos();
    })();

    return () => {
      cancelled = true;
      stopRendering();
      stopEvidence();
      if (appInstance) {
        try {
          if (stage.contains(appInstance.canvas)) stage.removeChild(appInstance.canvas);
        } catch {
          // ignore: dom 可能已 detached
        }
        appInstance.destroy(true, { children: true, texture: true });
        appInstance = null;
      }
      slotRef.current = null;
      resetScanRef.current = null;
      setSurface(null);
      // cleanup 时清空 React state（避免残留旧 sprite 位置驱动 ActionBar）
      setSpriteScreen(null);
      setIsDragging(false);
    };
  }, [stageRef, setSpriteScreen, setIsDragging]);

  useEffect(() => {
    if (!app) return;
    const dpr = (displayContextRef.current?.dpr ?? window.devicePixelRatio) || 1;
    if (!syncPixiRendererDpr(app, dpr)) return;

    cachedOffsetRef.current = null;
    alphaScanGivenUpRef.current = false;
    resetScanRef.current?.();
  }, [app, displayContextDpr]);

  return { slotRef, app, modelReady: surface?.modelReady, invalidateAnchor, alphaScanGivenUpRef };
}
