// Run in an isolated WebGL page only. No capture or readback is added to the product.
import * as PIXI from "pixi7";
import { createElement } from "react";
import { createRoot } from "react-dom/client";
import { Spine38AvatarSurface } from "@/pet/avatarRuntime/spine38/Spine38AvatarSurface";
import { ARK_AMIYA_SPINE_FIXTURE_MODEL, BUILTIN_ARK_SPINE_MODELS as models } from "@/avatar-models/catalog";
import { mergeInstalledAvatarModelResources } from "@/avatar-models/installed";
import { loadSpine38Model } from "@/pet/avatarRuntime/spine38/spine38Loader";
import { SpineCanvas } from "@/pet/avatarRuntime/spine38/spine38Canvas";
import { alphaHitTestFromApp } from "@/pet/avatarRuntime/framebuffer";

function createScene() {
  const app = new PIXI.Application({
    width: 16, height: 16, resolution: 1, autoStart: false, autoDensity: true,
    antialias: true, preserveDrawingBuffer: true, backgroundAlpha: 0,
  });
  const surface = new SpineCanvas(app);
  surface.setInteractive(false);
  const slot = new PIXI.Container();
  app.stage.addChild(slot);
  const gl = app.view.getContext("webgl2");
  if (!gl) throw new Error("WebGL2 required");
  let pixels = new Uint8Array();
  return {
    app, surface, slot,
    draw(viewport, dpr, spine) {
      const frame = surface.prepare(viewport, dpr, spine);
      app.render();
      const { width, height } = app.view;
      if (pixels.length !== width * height * 4) pixels = new Uint8Array(width * height * 4);
      gl.readPixels(0, 0, width, height, gl.RGBA, gl.UNSIGNED_BYTE, pixels);
      if (gl.isContextLost() || gl.getError() !== gl.NO_ERROR) throw new Error("invalid WebGL readback");
      return { frame, pixels };
    },
    dispose() { app.destroy(true, { children: true, texture: false, baseTexture: false }); },
  };
}

function compare(ref, tile) {
  const { width, height } = ref.frame;
  const { x, y, width: w, height: h } = tile.frame;
  const bottom = height - y - h;
  let covered = 0, outside = 0, lost = 0, stale = 0, maxDiff = 0;
  let sample;
  for (let row = 0; row < height; ++row) {
    for (let col = 0; col < width; ++col) {
      const a = ref.pixels[(row * width + col) * 4 + 3];
      const inTile = col >= x && col < x + w && row >= bottom && row < bottom + h;
      const b = inTile ? tile.pixels[((row - bottom) * w + col - x) * 4 + 3] : 0;
      if (a === 0 && b === 0) continue;
      if (a > 0) {
        ++covered;
        if (!inTile) ++outside;
        if (!sample && a >= 192 && b >= 192) sample = { x: col, y: height - row };
      }
      // Projection roundoff can shift a subpixel AA sample. Count substantial
      // changes separately from any nonzero reference pixel outside the tile.
      if (a >= 128 && !b) ++lost;
      if (b >= 128 && !a) ++stale;
      maxDiff = Math.max(maxDiff, Math.abs(a - b));
    }
  }
  return { covered, outside, lost, stale, maxDiff, sample };
}

export async function comparePetCanvases({
  entries = models, viewport = { width: 640, height: 400 }, density = [1, 1.25, 1.5, 2],
  steps = 7, allAnimations = false, sampleFPS = 0,
} = {}) {
  const baseline = createScene(), candidate = createScene();
  const stats = { models: 0, animations: 0, frames: 0, nonempty: 0, cropped: 0, hits: 0,
    outside: 0, lost: 0, stale: 0, maxDiff: 0, referencePixels: 0, tilePixels: 0, failures: [] };
  try {
    for (const entry of entries) {
      const [a, b] = await Promise.all([loadSpine38Model(entry), loadSpine38Model(entry)]);
      a.autoUpdate = b.autoUpdate = false;
      baseline.slot.addChild(a);
      candidate.slot.addChild(b);
      const animations = a.skeleton.data.animations.filter(({ name }) =>
        allAnimations || ["relax", "interact", "move", "sit", "sleep"].includes(name.toLowerCase()));
      if (!animations.length) throw new Error("no animations: " + entry.id);
      a.update(0);
      const fit = a.getBounds();
      if (!(fit.width > 0 && fit.height > 0)) throw new Error("no model bounds: " + entry.id);
      const scale = 145 / Math.max(fit.width, fit.height);
      const before = stats.nonempty;
      for (const { name, duration } of animations) {
        a.state.setAnimation(0, name, true);
        b.state.setAnimation(0, name, true);
        const dpr = density[stats.animations++ % density.length];
        const samples = Math.max(steps, Math.ceil(duration * sampleFPS));
        for (let i = 0; i < samples; ++i) {
          const dt = i === 0 ? 0 : duration / samples;
          const [u, v, zoom, facing] = [
            [0.5, 0.5, 1, 1], [0.48, 0.5, 1, -1], [0.98, 0.5, 0.5, 1],
            [0.05, 0.05, 2, -1], [0.95, 0.93, 1, 1], [0.5, 0.55, 1.5, -0.25],
            [0.5, 0.5, 1.4, 1], [0.02, 0.97, 1, -1], [0.92, 0.04, 1, 1],
          ][i % 9];
          a.update(dt);
          b.update(dt);
          // Aim the visible pose, including animations that change the rig root,
          // at the requested edge. Keep the independently rendered baseline full.
          const bounds = a.getLocalBounds();
          for (const { slot } of [baseline, candidate]) {
            slot.scale.set(scale * zoom * facing, scale * zoom);
            slot.position.set(
              u * viewport.width + 0.25 - (bounds.x + bounds.width / 2) * slot.scale.x,
              v * viewport.height - 0.125 - (bounds.y + bounds.height / 2) * slot.scale.y,
            );
          }
          let ref = baseline.draw(viewport, dpr, null);
          let tile = candidate.draw(viewport, dpr, b);
          let diff = compare(ref, tile);
          if (!diff.covered && !diff.stale) {
            // If a corner falls entirely in transparent space, replay this same
            // pose centered. Never credit a pair of blank frames as a match.
            for (const { slot } of [baseline, candidate]) {
              slot.x += (0.5 - u) * viewport.width;
              slot.y += (0.5 - v) * viewport.height;
            }
            ref = baseline.draw(viewport, dpr, null);
            tile = candidate.draw(viewport, dpr, b);
            diff = compare(ref, tile);
          }
          stats.frames++;
          if (diff.covered) ++stats.nonempty;
          if (tile.pixels.length < ref.pixels.length) ++stats.cropped;
          stats.referencePixels += ref.pixels.length / 4;
          stats.tilePixels += tile.pixels.length / 4;
          for (const key of ["outside", "lost", "stale"]) stats[key] += diff[key];
          stats.maxDiff = Math.max(stats.maxDiff, diff.maxDiff);
          if (diff.sample) {
            const point = { x: diff.sample.x / dpr, y: diff.sample.y / dpr };
            if (!alphaHitTestFromApp(candidate.app, candidate.surface.toLocal(point))) {
              throw new Error("hit mismatch " + JSON.stringify({ id: entry.id, name, i, dpr, point }));
            }
            stats.hits++;
          }
          if ((!diff.covered || diff.outside || diff.lost || diff.stale) && stats.failures.length < 6) {
            stats.failures.push({ id: entry.id, name, i, dpr, frame: tile.frame, ...diff });
          }
        }
        // Keep the page responsive during optional large sweeps.
        await new Promise((resolve) => setTimeout(resolve, 0));
      }
      if (stats.nonempty === before) throw new Error("empty reference model " + entry.id);
      a.destroy({ children: true });
      b.destroy({ children: true });
      stats.models++;
    }
    return stats;
  } finally {
    baseline.dispose();
    candidate.dispose();
  }
}

// Route a repo fixture through the imported-model adapter. No user's asset
// collection, credentials or installed AF profile is needed by this test.
export async function checkImportedSpine() {
  const { resources } = ARK_AMIYA_SPINE_FIXTURE_MODEL;
  const entries = mergeInstalledAvatarModelResources([{
    id: "user:spine38:frame-regression", backend: "spine", available: true,
    name: "local fixture", contentRevision: "1", defaultAnimation: "Relax",
    resources: {
      skeletonPath: resources.skeleton,
      atlasPath: resources.atlas,
      texturePaths: resources.textures,
    },
  }], path => path);
  if (entries.length !== 1 || entries[0].source !== "user") throw new Error("import fixture unavailable");
  return comparePetCanvases({ entries, steps: 9, allAnimations: true });
}

// Exercise the actual React surface as well as the renderer comparison above.
// Move before calibration, then again across tile boundaries after calibration.
export async function checkSpineDrag() {
  const parent = document.createElement("div");
  document.body.appendChild(parent);
  const root = createRoot(parent);
  const point = { x: innerWidth / 2, y: innerHeight / 2 };
  const frame = () => new Promise(resolve => requestAnimationFrame(resolve));
  const waitFor = async (check) => {
    const end = performance.now() + 10000;
    while (!check()) {
      if (performance.now() > end) throw new Error("drag fixture did not settle");
      await frame();
    }
  };
  const dragging = [];
  let box, runtime, anchor;
  const center = () => box.x + box.w / 2;
  try {
    root.render(createElement(Spine38AvatarSurface, {
      entry: models[4], initialAnchorPoint: point, facing: "right",
      displayContext: {
        dpr: devicePixelRatio, topologyGeneration: 1, monitorViewports: [],
        overlayViewport: { x: 0, y: 0, w: innerWidth, h: innerHeight },
      },
      displayProfile: {
        avatarSize: "normal", modelScale: 1, modeScale: 1, renderScale: 1,
        placementKey: "test", placementPoint: point, edge: null,
      },
      setSpriteScreen: v => { box = v; },
      setActionBarAnchor: v => { anchor = v; },
      onRuntimeChange: v => { runtime = v; },
      setIsDragging: v => dragging.push(v), onFacingChange: () => {},
    }));
    const full = Math.round(innerWidth * devicePixelRatio);
    await waitFor(() => runtime?.ready && box && parent.querySelector("canvas")?.width < full);
    const canvas = parent.querySelector("canvas");
    const moves = [];
    for (const path of [[-190], [40, 250, 390, 220]]) {
      const x = center(), y = box.y + box.h / 2;
      const pointer = (type, dx) => canvas.dispatchEvent(new PointerEvent(type, {
        clientX: x + dx, clientY: y, isPrimary: true, pointerType: "mouse", pointerId: 1,
        buttons: type === "pointerup" ? 0 : 1, button: 0, bubbles: true,
      }));
      pointer("pointerdown", 0);
      for (const dx of path) {
        pointer("pointermove", dx);
        await frame();
        await frame();
        moves.push(Math.abs(center() - x - dx));
      }
      pointer("pointerup", path.at(-1));
      await waitFor(() => anchor && !dragging.at(-1));
      // A changing pose can alter the visible center by a few CSS pixels.
      if (Math.abs(center() - x - path.at(-1)) > 20) throw new Error("drag snapped back");
    }
    if (runtime.alphaHitTest({ x: 0, y: 0 })) throw new Error("transparent corner captured");
    return { dragging: [...dragging], maxError: Math.max(...moves), bitmapWidth: canvas.width, full };
  } finally {
    root.unmount();
    parent.remove();
  }
}
