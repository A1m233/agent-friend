import { afterEach, describe, expect, it, vi } from "vitest";
import {
  findAdaptiveVisibleRegionFromApp,
  findVisibleBoundsFromApp,
  findVisibleRegionFromApp,
  getPixiCanvas,
  getPixiResolution,
} from "./framebuffer";

describe("avatar runtime framebuffer helpers", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("finds canvas from Pixi8 and Pixi7 shaped apps", () => {
    class TestCanvas {}
    vi.stubGlobal("HTMLCanvasElement", TestCanvas);
    const pixi8Canvas = new TestCanvas();
    const pixi7Canvas = new TestCanvas();

    expect(getPixiCanvas({ canvas: pixi8Canvas })).toBe(pixi8Canvas);
    expect(getPixiCanvas({ view: pixi7Canvas })).toBe(pixi7Canvas);
    expect(getPixiCanvas({ renderer: { canvas: pixi8Canvas } })).toBe(pixi8Canvas);
    expect(getPixiCanvas({ renderer: { view: pixi7Canvas } })).toBe(pixi7Canvas);
    expect(getPixiCanvas({})).toBeNull();
  });

  it("normalizes renderer resolution", () => {
    expect(getPixiResolution({ renderer: { resolution: 2 } })).toBe(2);
    expect(getPixiResolution({ renderer: { resolution: 0 } })).toBe(1);
    expect(getPixiResolution({ renderer: { resolution: Number.NaN } })).toBe(1);
    expect(getPixiResolution({})).toBe(1);
  });

  it("returns visible bounds and weighted centroid from framebuffer alpha", () => {
    class TestCanvas {
      width = 4;
      height = 3;

      getContext(kind: string) {
        if (kind !== "webgl2") return null;
        return {
          RGBA: 0x1908,
          UNSIGNED_BYTE: 0x1401,
          readPixels: (
            _x: number,
            _y: number,
            w: number,
            h: number,
            _format: number,
            _type: number,
            buffer: Uint8Array,
          ) => {
            const writeAlpha = (cssX: number, cssY: number, alpha: number) => {
              const row = h - 1 - cssY;
              buffer[(row * w + cssX) * 4 + 3] = alpha;
            };
            writeAlpha(0, 1, 60);
            writeAlpha(3, 1, 180);
          },
        };
      }
    }
    vi.stubGlobal("HTMLCanvasElement", TestCanvas);

    const app = { canvas: new TestCanvas(), renderer: { resolution: 1 } };
    const sample = findVisibleRegionFromApp(app, { x: 0, y: 0, w: 4, h: 3 });

    expect(sample?.bounds).toEqual({ x: 0, y: 1, w: 4, h: 1 });
    expect(sample?.centroid.x).toBeCloseTo(2.75);
    expect(sample?.centroid.y).toBeCloseTo(1.5);
    expect(findVisibleBoundsFromApp(app, { x: 0, y: 0, w: 4, h: 3 })).toEqual({
      x: 0,
      y: 1,
      w: 4,
      h: 1,
    });
  });

  it("expands beyond geometry bounds to include detached rendered pixels", () => {
    class TestCanvas {
      width = 12;
      height = 12;

      getContext(kind: string) {
        if (kind !== "webgl2") return null;
        return {
          RGBA: 0x1908,
          UNSIGNED_BYTE: 0x1401,
          readPixels: (
            readX: number,
            readY: number,
            w: number,
            h: number,
            _format: number,
            _type: number,
            buffer: Uint8Array,
          ) => {
            for (let cssY = 2; cssY <= 9; cssY += 1) {
              const cssX = 5;
              const glY = this.height - 1 - cssY;
              if (
                cssX < readX ||
                cssX >= readX + w ||
                glY < readY ||
                glY >= readY + h
              ) {
                continue;
              }
              const col = cssX - readX;
              const row = glY - readY;
              buffer[(row * w + col) * 4 + 3] = 255;
            }
          },
        };
      }
    }
    vi.stubGlobal("HTMLCanvasElement", TestCanvas);

    const app = { canvas: new TestCanvas(), renderer: { resolution: 1 } };
    const sample = findAdaptiveVisibleRegionFromApp(
      app,
      { x: 4, y: 5, w: 3, h: 4 },
      { paddingRatio: 1, minPaddingPx: 0 },
    );

    expect(sample?.bounds).toEqual({ x: 5, y: 2, w: 1, h: 8 });
    expect(sample?.complete).toBe(true);
  });

  it.each([1, 1.25, 1.5, 2])("marks canvas-edge samples incomplete at DPR %s", (dpr) => {
    class TestCanvas {
      width = 200 * dpr;
      height = 200 * dpr;
      content = { x: 50, y: 50, w: 100, h: 100 };
      getContext() {
        return {
          RGBA: 0x1908, UNSIGNED_BYTE: 0x1401,
          readPixels: (x: number, y: number, w: number, h: number,
            _format: number, _type: number, buffer: Uint8Array) => {
            for (let row = 0; row < h; row++) {
              for (let col = 0; col < w; col++) {
                const cssX = (x + col + 0.5) / dpr;
                const cssY = (this.height - y - row - 0.5) / dpr;
                if (cssX >= this.content.x && cssX < this.content.x + this.content.w
                  && cssY >= this.content.y && cssY < this.content.y + this.content.h) {
                  buffer[(row * w + col) * 4 + 3] = 255;
                }
              }
            }
          },
        };
      }
    }
    vi.stubGlobal("HTMLCanvasElement", TestCanvas);
    const canvas = new TestCanvas();
    const app = { view: canvas, renderer: { resolution: dpr } };
    const full = findAdaptiveVisibleRegionFromApp(app, canvas.content);
    expect(full?.complete).toBe(true);
    expect(full?.bounds.h).toBeCloseTo(100, 0);

    for (const position of [{ x: -50, y: 50 }, { x: 150, y: 50 },
      { x: 50, y: -50 }, { x: 50, y: 150 }]) {
      canvas.content = { ...position, w: 100, h: 100 };
      for (let repeat = 0; repeat < 3; repeat++) {
        const sample = findAdaptiveVisibleRegionFromApp(app, canvas.content);
        expect(sample).not.toBeNull();
        expect(sample?.complete).toBe(false);
      }
    }

    canvas.content = { x: 50, y: 50, w: 100, h: 100 };
    expect(findAdaptiveVisibleRegionFromApp(app, canvas.content)?.complete).toBe(true);
    const limited = findAdaptiveVisibleRegionFromApp(app, { x: 80, y: 80, w: 10, h: 10 }, {
      paddingRatio: 0, minPaddingPx: 1, maxPasses: 1,
    });
    expect(limited?.complete).toBe(false);
    expect(limited?.bounds.h).toBeLessThan(100);
  });
});
