import { describe, expect, it } from "vitest";
import type { Application } from "pixi7";
import type { Spine } from "pixi-spine";
import { planSpineCanvas, SpineCanvas } from "./spine38Canvas";

const desktop = { width: 4096, height: 1280 };
const pose = { x: 1983.25, y: 511.125, w: 142, h: 198 };

describe("Spine viewport in physical pixels", () => {
  it("contains all on-screen edges through motion, inverse scales, DPI and topology changes", () => {
    let frame = planSpineCanvas(desktop, 1, null);
    let seed = 213;
    function random() {
      seed = (1664525 * seed + 1013904223) >>> 0;
      return seed / 2 ** 32;
    }
    for (const scale of [1, 1.25, 1.5, 1.75, 2, 1.3333333]) {
      for (const screen of [desktop, { width: 1235, height: 717 }]) {
        for (let i = 0; i < 2000; i++) {
          const rect = {
            x: random() * (screen.width + 512) - 256,
            y: random() * (screen.height + 512) - 256,
            w: random() * 1050 + 0.01,
            h: random() * 1010 + 0.01,
          };
          frame = planSpineCanvas(screen, scale, rect, frame);
          const endX = frame.x + frame.width;
          const endY = frame.y + frame.height;
          const width = Math.round(screen.width * scale);
          const height = Math.round(screen.height * scale);
          const valid = frame.x >= 0 && frame.y >= 0 && endX <= width && endY <= height &&
            [frame.x, frame.y, frame.width, frame.height].every(Number.isInteger) &&
            frame.x <= Math.max(0, Math.floor(rect.x * scale)) &&
            frame.y <= Math.max(0, Math.floor(rect.y * scale)) &&
            endX >= Math.min(width, Math.ceil((rect.x + rect.w) * scale)) &&
            endY >= Math.min(height, Math.ceil((rect.y + rect.h) * scale));
          if (!valid) throw new Error(JSON.stringify({ scale, screen, rect, frame, i }));
        }
      }
    }
  });

  it("reuses contained frames, grows before an outstretched limb, restores full on uncertainty", () => {
    const first = planSpineCanvas(desktop, 1.25, pose);
    expect(first.width * first.height).toBeLessThan(5120 * 1600 / 10);
    expect(planSpineCanvas(desktop, 1.25, { ...pose, x: pose.x + 3 }, first)).toBe(first);
    const large = planSpineCanvas(desktop, 1.25, { ...pose, w: 1320 }, first);
    expect(large.width).toBeGreaterThanOrEqual(1650);
    for (const rect of [null, { ...pose, w: 0 }, { ...pose, x: NaN }, { ...pose, h: Infinity }]) {
      expect(planSpineCanvas(desktop, 1.25, rect, large)).toEqual({
        x: 0, y: 0, width: 5120, height: 1600, resolution: 1.25,
      });
    }
  });

  it("does not accumulate translation or change pointer coordinates during drag and fallback", () => {
    const stage = { x: 0, y: 0, position: { set(x: number, y: number) { stage.x = x; stage.y = y; } } };
    const view = { width: 0, height: 0, style: {} };
    const renderer = { resolution: 1, resize(w: number, h: number) {
      view.width = Math.round(w * renderer.resolution);
      view.height = Math.round(h * renderer.resolution);
    } };
    const surface = new SpineCanvas({ stage, view, renderer } as unknown as Application);
    const simple = { getBounds: () => ({ x: 500, y: 150, width: 200, height: 220 }) };
    const filtered = { ...simple, filters: [{}] } as unknown as Spine;
    expect(surface.prepare(desktop, 1, filtered).width).toBe(desktop.width);
    for (const dpr of [1.25, 1.75, 1, 2]) {
      for (const x of [1, 2021, 2050, 3700, 2040, 100, -92]) {
        const current = { x, y: 70.5 };
        const model = { getBounds: () => ({ ...surface.toLocal(current), width: 140, height: 300 }) };
        const frame = surface.prepare(desktop, dpr, model as unknown as Spine);
        const at = surface.toLocal(current);
        expect(at.x * dpr + frame.x).toBeCloseTo(current.x * dpr);
        expect(surface.toViewport(at).x).toBeCloseTo(x);
        expect(frame.x).toBeLessThanOrEqual(Math.max(x * dpr, 0));
        expect(frame.x + view.width).toBeGreaterThanOrEqual((x + 140) * dpr);
      }
      surface.prepare(desktop, dpr, null);
      expect(surface.toLocal(pose)).toEqual({ x: pose.x, y: pose.y });
    }
    expect(surface.prepare(desktop, 1, simple as unknown as Spine).width).toBeLessThan(desktop.width);
    const unsupported = { getBounds() { throw new Error("no bounds"); } } as unknown as Spine;
    expect(surface.prepare(desktop, 1, unsupported).width).toBe(desktop.width);
    expect(surface.prepare(desktop, 1, simple as unknown as Spine).width).toBe(desktop.width);
  });
});
