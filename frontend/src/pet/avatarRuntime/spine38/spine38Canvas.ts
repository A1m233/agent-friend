import type { Application } from "pixi7";
import type { Spine } from "pixi-spine";
import type { PixelRegion } from "@/pet/petAlphaHitTest";
import { findAdaptiveVisibleRegionFromApp } from "../framebuffer";
import { boundsToRegion } from "./spine38Fit";

type Size = { width: number; height: number };
type Point = { x: number; y: number };

/** Coordinates and extents are integers in the physical desktop framebuffer. */
export interface CanvasFrame extends Point, Size {
  resolution: number;
}

// Keep a guard around rasterized edges and absorb small changes without reallocating.
const GUARD = 4;
const SLACK = 32;
const TILE = 128;

function axis(start: number, end: number, limit: number, oldSize: number) {
  const requested = Math.ceil((end - start + 2 * SLACK) / TILE) * TILE;
  // Recenter without shrinking on every turn or breathing animation.
  const reuse = oldSize >= end - start && oldSize <= requested * 2;
  const size = Math.min(limit, reuse ? oldSize : requested);
  return {
    offset: Math.max(0, Math.min(limit - size, Math.floor((start + end - size) / 2))),
    size,
  };
}

/** The input is the actual current pose in viewport CSS coordinates, never the idle fit. */
export function planSpineCanvas(
  viewport: Size,
  resolution: number,
  pose: PixelRegion | null,
  previous?: CanvasFrame,
): CanvasFrame {
  const width = Math.max(1, Math.round(viewport.width * resolution));
  const height = Math.max(1, Math.round(viewport.height * resolution));
  const full = { x: 0, y: 0, width, height, resolution };
  if (!pose || !(pose.w > 0 && pose.h > 0)) return full;

  const left = Math.max(0, Math.floor(pose.x * resolution) - GUARD);
  const top = Math.max(0, Math.floor(pose.y * resolution) - GUARD);
  const right = Math.min(width, Math.ceil((pose.x + pose.w) * resolution) + GUARD);
  const bottom = Math.min(height, Math.ceil((pose.y + pose.h) * resolution) + GUARD);
  if (!(left < right && top < bottom) ||
      ![pose.x, pose.y, pose.w, pose.h].every(Number.isFinite)) return full;

  const old = previous?.resolution === resolution ? previous : undefined;
  const x = axis(left, right, width, old?.width ?? 0);
  const y = axis(top, bottom, height, old?.height ?? 0);
  // Retain an already-contained tile when that does not waste a large viewport.
  if (old && old.width === x.size && old.height === y.size &&
      old.x + old.width <= width && old.y + old.height <= height &&
      old.x <= left && old.y <= top &&
      old.x + old.width >= right && old.y + old.height >= bottom) return old;
  return { x: x.offset, y: y.offset, width: x.size, height: y.size, resolution };
}

type Renderer = {
  resolution: number;
  resize(width: number, height: number): void;
  events: { setTargetElement(canvas: HTMLCanvasElement | null): void };
};

export class SpineCanvas {
  private frame?: CanvasFrame;
  private readonly renderer: Renderer;
  private useFullViewport = false;

  constructor(private readonly app: Application<HTMLCanvasElement>) {
    this.renderer = app.renderer as Renderer;
    app.view.style.position = "absolute";
  }

  setInteractive(interactive: boolean): void {
    this.renderer.events.setTargetElement(interactive ? this.app.view : null);
  }

  /** Pixi's federated events and readPixels are both relative to the canvas. */
  toViewport(local: Point): Point {
    return { x: local.x - this.app.stage.x, y: local.y - this.app.stage.y };
  }

  toLocal(viewport: Point): Point {
    return { x: viewport.x + this.app.stage.x, y: viewport.y + this.app.stage.y };
  }

  /** Read the last presented pose in its own tile, returning viewport coordinates.
   * Keep the scan's incomplete flag when a real screen edge clips the model. */
  scan(region: PixelRegion) {
    const result = findAdaptiveVisibleRegionFromApp(this.app, {
      ...region,
      ...this.toLocal(region),
    });
    if (!result) return null;
    return {
      complete: result.complete,
      bounds: { ...result.bounds, ...this.toViewport(result.bounds) },
      centroid: this.toViewport(result.centroid),
    };
  }

  /** Run after pose/placement updates and immediately before Pixi renders the stage. */
  prepare(viewport: Size, resolution: number, spine: Spine | null): CanvasFrame {
    let pose = null;
    if (spine && !this.useFullViewport && !spine.filters && !spine.filterArea) {
      // Auto-update is disabled. getBounds updates the actual Pixi display tree
      // (including meshes), not the sampled skeleton AABB used for layout.
      try {
        const local = boundsToRegion(spine.getBounds());
        if (local) pose = { ...local, ...this.toViewport(local) };
      } catch {
        // A custom rig that cannot be measured must remain usable without tiling.
        this.useFullViewport = true;
      }
    }
    const next = planSpineCanvas(viewport, resolution, pose, this.frame);
    const { view, stage } = this.app;
    if (this.renderer.resolution !== resolution ||
        view.width !== next.width || view.height !== next.height) {
      this.renderer.resolution = resolution;
      this.renderer.resize(next.width / resolution, next.height / resolution);
    }
    if (next.x !== this.frame?.x || next.y !== this.frame?.y ||
        resolution !== this.frame?.resolution) {
      const x = next.x / resolution;
      const y = next.y / resolution;
      stage.position.set(-x, -y);
      view.style.left = x + "px";
      view.style.top = y + "px";
    }
    this.frame = next;
    return next;
  }
}
