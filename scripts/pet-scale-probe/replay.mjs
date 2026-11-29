// Deterministic mechanism replay; synthetic framebuffer, not a Windows/GPU reproduction.
import assert from "node:assert/strict";
import { findAdaptiveVisibleRegionFromApp } from "../../frontend/src/pet/avatarRuntime/framebuffer.ts";
import {
  createSpineVisibleBoundsStabilityState,
  discardPendingSpineVisibleBoundsSample,
  observeSpineVisibleBoundsSample,
  resetPendingSpineVisibleBoundsForDisplayChange,
} from "../../frontend/src/pet/avatarRuntime/spine38/spine38VisibleBoundsStability.ts";
import { resolveSpine38NormalizationScale } from "../../frontend/src/pet/avatarRuntime/spine38/spine38Fit.ts";

class SyntheticCanvas {
  width = 400;
  height = 200;
  constructor(avatarY) { this.avatarY = avatarY; }
  getContext() {
    return {
      RGBA: 0x1908, UNSIGNED_BYTE: 0x1401,
      readPixels: (x, y, width, height, _format, _type, buffer) => {
        for (let row = 0; row < height; row++) {
          for (let col = 0; col < width; col++) {
            const screenY = this.height - 1 - (y + row);
            const visible = x + col >= 100 && x + col < 200 &&
              screenY >= this.avatarY && screenY < this.avatarY + 100;
            buffer[(row * width + col) * 4 + 3] = visible ? 255 : 0;
          }
        }
      },
    };
  }
}
globalThis.HTMLCanvasElement = SyntheticCanvas;
const fit = { fitWidthPx: 320, fitHeightPx: 320, fitWidthRatio: 1.35, fitHeightRatio: 0.3 };
const viewport = { x: 0, y: 0, w: 1000, h: 1000 };
const fullBounds = { x: 0, y: 0, w: 100, h: 100 };
const normalScale = resolveSpine38NormalizationScale(fullBounds, viewport, fit);
function scenario(avatarY) {
  const app = { view: new SyntheticCanvas(avatarY), renderer: { resolution: 1 } };
  const sample = findAdaptiveVisibleRegionFromApp(app, { x: 100, y: avatarY, w: 100, h: 100 });
  assert.ok(sample);
  const local = { ...sample.bounds, x: sample.bounds.x - 100, y: sample.bounds.y - avatarY };
  let state = createSpineVisibleBoundsStabilityState(0);
  for (const time of [1500, 1750, 2000]) state = sample.complete
    ? observeSpineVisibleBoundsSample(state, local, time)
    : discardPendingSpineVisibleBoundsSample(state);
  const next = resetPendingSpineVisibleBoundsForDisplayChange(state, 5000);
  const scale = state.accepted ? resolveSpine38NormalizationScale(state.accepted, viewport, fit) : normalScale;
  return { scannedBounds: sample.bounds, complete: sample.complete, acceptedLocalBounds: state.accepted,
    preservedAfterDisplayChange: next === state, enlargementFactor: scale / normalScale };
}
const control = scenario(50);
const clipped = scenario(150);
assert.equal(control.enlargementFactor, 1);
assert.equal(clipped.enlargementFactor, 1);
assert.equal(clipped.acceptedLocalBounds, null);
assert.equal(control.preservedAfterDisplayChange, true);
console.log(JSON.stringify({ evidenceLevel: "synthetic framebuffer through current production functions",
  limitation: "Proves an incomplete-bounds calibration defect, not the initiating Windows lock/unlock event.",
  control, clipped, regressionPassed: true }, null, 2));
