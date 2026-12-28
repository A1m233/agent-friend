// @vitest-environment jsdom
import { act, createElement } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import { resolvePetDisplayProfile } from "./petDisplayProfile";
import { usePixiAvatarSlot } from "./usePixiAvatarSlot";

const frame = vi.hoisted(() => ({ tick: vi.fn<() => void>() }));
vi.mock("pixi.js", () => ({
  Application: class {
    canvas = document.createElement("canvas");
    screen = { width: 800, height: 600 };
    stage = { addChild: vi.fn() };
    ticker = { add: (callback: () => void) => frame.tick.mockImplementation(callback) };
    init = vi.fn();
    destroy = vi.fn();
  },
  Container: class {
    x = 0;
    y = 0;
    scale = { x: 1, y: 1, set: (s: number) => { this.scale.x = this.scale.y = s; } };
    on = vi.fn();
    getBounds() {
      const size = 200 * this.scale.x;
      return { minX: this.x - size / 2, minY: this.y - size / 2, width: size, height: size };
    }
  },
  Rectangle: class {},
}));
vi.mock("@/pet/petAlphaHitTest", () => ({
  // The framebuffer still holds the last render at scale 1 when the ticker runs.
  findVisibleRegion: () => ({
    bounds: { x: 360, y: 250, w: 80, h: 100 },
    centroid: { x: 400, y: 300 },
  }),
}));

it("keeps Live2D hit bounds in sync when the first alpha scan coincides with DPI correction", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  const root = createRoot(document.createElement("div"));
  const stage = { current: document.createElement("div") };
  const publish = vi.fn();
  const dragging = vi.fn();
  const displayProfile = resolvePetDisplayProfile({
    avatarSize: "normal", rect: null, overlayDpr: 1.25,
    viewport: { x: 0, y: 0, w: 800, h: 600 }, referenceScale: 1.5,
  });
  function Avatar() {
    usePixiAvatarSlot(stage, publish, dragging, { displayProfile });
    return null;
  }
  try {
    await act(async () => { root.render(createElement(Avatar)); });
    await act(() => { frame.tick(); });
    expect(publish).toHaveBeenLastCalledWith({ x: 352, y: 240, w: 96, h: 120 });
  } finally {
    await act(() => root.unmount());
    vi.unstubAllGlobals();
  }
});
