// @vitest-environment jsdom
import { act, createElement } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, expect, it, vi } from "vitest";
import { resolvePetDisplayProfile, type PetRect } from "./petDisplayProfile";
import { slotBoundsHit } from "./slotBoundsHit";
import { usePixiAvatarSlot } from "./usePixiAvatarSlot";

type Pointer = { button: number; global: { x: number; y: number } };
const frame = vi.hoisted(() => ({
  tick: vi.fn<() => void>(),
  events: new Map<string, (event: Pointer) => void>(),
  pixels: null as PetRect | null,
  readPixels: vi.fn(),
}));
vi.mock("pixi.js", () => ({
  Application: class {
    canvas = document.createElement("canvas");
    screen = { width: 800, height: 600 };
    stage = { addChild: vi.fn() };
    ticker = { add: (callback: () => void) => frame.tick.mockImplementation(callback) };
    init() {
      Object.assign(this.canvas, this.screen, { getContext: () => ({ readPixels: frame.readPixels }) });
    }
    destroy = vi.fn();
  },
  Container: class {
    x = 0;
    y = 0;
    scale = { x: 1, y: 1, set: (s: number) => { this.scale.x = this.scale.y = s; } };
    on(event: string, handler: (e: Pointer) => void) {
      frame.events.set(event, handler);
    }
    getBounds() {
      const size = 200 * this.scale.x;
      return { minX: this.x - size / 2, minY: this.y - size / 2, width: size, height: size };
    }
  },
  Rectangle: class {
    constructor(public x: number, public y: number, public width: number, public height: number) {}
  },
}));

afterEach(() => {
  frame.events.clear();
  frame.pixels = null;
  frame.readPixels.mockReset();
  vi.unstubAllGlobals();
});

async function mountAvatar(referenceScale: number, overlayDpr: number, initialX = 400) {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  // Only the previous render is readable. Let the real framebuffer code clip the read to the canvas.
  frame.readPixels.mockImplementation((
    x: number, y: number, w: number, h: number, _format: number, _type: number, buffer: Uint8Array,
  ) => {
    const rect = frame.pixels;
    if (!rect) return;
    for (let row = 0; row < h; row++) {
      const cy = 599 - y - row;
      if (cy < rect.y || cy >= rect.y + rect.h) continue;
      for (let col = Math.max(0, rect.x - x); col < Math.min(w, rect.x + rect.w - x); col++) {
        buffer[(row * w + col) * 4 + 3] = 255;
      }
    }
  });
  const root = createRoot(document.createElement("div"));
  const stage = { current: document.createElement("div") };
  const publish = vi.fn();
  const dragging = vi.fn();
  const displayProfile = resolvePetDisplayProfile({
    avatarSize: "normal", rect: null, overlayDpr,
    viewport: { x: 0, y: 0, w: 800, h: 600 }, referenceScale,
  });
  let handles!: ReturnType<typeof usePixiAvatarSlot>;
  function Avatar() {
    handles = usePixiAvatarSlot(stage, publish, dragging, {
      displayProfile, initialAnchorPoint: { x: initialX, y: 300 },
    });
    return null;
  }
  await act(async () => { root.render(createElement(Avatar)); });
  return { publish, handles, unmount: () => act(() => root.unmount()) };
}

it("keeps Live2D hit bounds in sync when the first alpha scan coincides with DPI correction", async () => {
  const avatar = await mountAvatar(1.5, 1.25);
  try {
    frame.pixels = { x: 360, y: 250, w: 80, h: 100 };
    await act(() => { frame.tick(); });
    expect(avatar.publish).toHaveBeenLastCalledWith({ x: 352, y: 240, w: 96, h: 120 });
  } finally {
    await avatar.unmount();
  }
});

it("recovers the whole Live2D hit area after dragging a DPI-enlarged, clipped avatar inward", async () => {
  const { publish, handles, unmount } = await mountAvatar(2, 1, 60);
  try {
    frame.tick(); // Blank first frame, then the 80px avatar renders at 2x.
    frame.pixels = { x: -20, y: 200, w: 160, h: 200 };
    for (let i = 0; i < 40; i++) frame.tick();
    expect(handles.alphaScanGivenUpRef.current).toBe(false);
    expect(frame.readPixels).toHaveBeenCalledTimes(2);
    expect(publish).toHaveBeenLastCalledWith({ x: 0, y: 200, w: 140, h: 200 });

    const pointer = (x: number) => ({ button: 0, global: { x, y: 300 } });
    frame.events.get("pointerdown")!(pointer(60));
    frame.events.get("globalpointermove")!(pointer(360));
    frame.tick(); // The framebuffer still contains the clipped frame.
    const full = { x: 280, y: 200, w: 160, h: 200 };
    frame.pixels = full;
    frame.tick();
    expect(frame.readPixels).toHaveBeenCalledTimes(2);
    frame.events.get("pointerup")!(pointer(360));
    frame.tick();
    expect(publish).toHaveBeenLastCalledWith(full);
    expect(slotBoundsHit({ x: 284, y: 300 }, publish.mock.lastCall![0])).toBe(true);
    expect(handles.slotRef.current?.hitArea).toMatchObject({ x: -40, width: 80 });
    frame.tick();
    expect(frame.readPixels).toHaveBeenCalledTimes(3);
  } finally {
    await unmount();
  }
});

it("retries a clipped sample after the canvas grows without a drag", async () => {
  const { publish, handles, unmount } = await mountAvatar(2, 1, 740);
  try {
    frame.tick();
    const full = { x: 660, y: 200, w: 160, h: 200 };
    frame.pixels = full;
    frame.tick();
    handles.app!.canvas.width = 960;
    frame.tick();
    frame.tick();
    expect(publish).toHaveBeenLastCalledWith(full);
    expect(frame.readPixels).toHaveBeenCalledTimes(3);
  } finally {
    await unmount();
  }
});

it("still falls back after 30 empty scans and retries when the model becomes ready", async () => {
  const { handles, publish, unmount } = await mountAvatar(1, 1);
  try {
    for (let i = 0; i < 30; i++) frame.tick();
    expect(handles.alphaScanGivenUpRef.current).toBe(true);
    handles.invalidateAnchor();
    frame.tick();
    expect(handles.alphaScanGivenUpRef.current).toBe(false);
    frame.pixels = { x: 360, y: 250, w: 80, h: 100 };
    frame.tick();
    expect(publish).toHaveBeenLastCalledWith(frame.pixels);
  } finally {
    await unmount();
  }
});
