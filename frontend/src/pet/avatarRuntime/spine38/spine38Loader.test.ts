import { readFileSync } from "node:fs";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import * as PIXI7 from "pixi7";
import { Container } from "@pixi/display";
import { ARK_AMIYA_SPINE_FIXTURE_MODEL as model } from "@/avatar-models/catalog";

import { applySpine38TextureQuality, loadSpine38Model } from "./spine38Loader";

describe("spine38Loader", () => {
  it("applies linear filtering and mipmaps to atlas textures", () => {
    const setStyle = vi.fn();
    const texture = {
      baseTexture: {
        setStyle,
      },
    } as unknown as PIXI7.Texture;

    applySpine38TextureQuality(texture);

    expect(setStyle).toHaveBeenCalledWith(
      PIXI7.SCALE_MODES.LINEAR,
      PIXI7.MIPMAP_MODES.ON,
    );
  });
});

// Parse a real atlas and skeleton. Stub image decoding and the shader capability probe.
class Bitmap {
  width = 516;
  height = 516;
  close = vi.fn();
}

describe("Spine atlas ownership", () => {
  const bitmaps: Bitmap[] = [];
  const loadAsset = async (path: string) => {
    if (path.endsWith(".png")) return new Response("bitmap");
    return new Response(Uint8Array.from(readFileSync(`public${path}`)));
  };
  beforeEach(() => {
    vi.stubGlobal("document", { createElement: () => ({ getContext: () => null }) });
    vi.stubGlobal("ImageBitmap", Bitmap);
    vi.stubGlobal("createImageBitmap", async () => {
      const bitmap = new Bitmap();
      bitmaps.push(bitmap);
      return bitmap;
    });
    vi.stubGlobal("fetch", loadAsset);
  });
  afterEach(() => {
    bitmaps.length = 0;
    vi.unstubAllGlobals();
  });

  it("shares concurrent loads, then frees the bitmap only after the final stage teardown", async () => {
    const [cancelled, active] = await Promise.all([loadSpine38Model(model), loadSpine38Model(model)]);
    expect(cancelled !== active).toBe(true);
    expect(bitmaps).toHaveLength(1);
    cancelled.destroy({ children: true });
    expect(bitmaps[0].close).not.toHaveBeenCalled();
    active.update(1 / 60);
    const stage = new Container();
    stage.addChild(active as unknown as Container);
    stage.destroy({ children: true, texture: false, baseTexture: false });
    expect(bitmaps[0].close).toHaveBeenCalledOnce();
    const reopened = await loadSpine38Model(model);
    expect(bitmaps).toHaveLength(2);
    reopened.destroy({ children: true });
    expect(bitmaps[1].close).toHaveBeenCalledOnce();
  });

  it("releases superseded revisions without affecting a new instance", async () => {
    const older = await loadSpine38Model({ ...model, contentRevision: "old" });
    const newer = await loadSpine38Model({ ...model, contentRevision: "new" });
    older.destroy({ children: true });
    expect(bitmaps[0].close).toHaveBeenCalledOnce();
    expect(bitmaps[1].close).not.toHaveBeenCalled();
    newer.destroy({ children: true });
    expect(bitmaps[1].close).toHaveBeenCalledOnce();
  });

  it("cleans up after shared skeleton failure and allows retry", async () => {
    vi.stubGlobal("fetch", (path: string) => path.endsWith(".skel")
      ? new Response(null, { status: 500 }) : loadAsset(path));
    const results = await Promise.allSettled([loadSpine38Model(model), loadSpine38Model(model)]);
    expect(results.map((result) => result.status)).toEqual(["rejected", "rejected"]);
    expect(bitmaps).toHaveLength(1);
    expect(bitmaps[0].close).toHaveBeenCalledOnce();
    vi.stubGlobal("fetch", loadAsset);
    (await loadSpine38Model(model)).destroy({ children: true });
    expect(bitmaps[1].close).toHaveBeenCalledOnce();
  });

  it("waits for outstanding pages to decode when another texture fails", async () => {
    vi.stubGlobal("fetch", async (path: string) => {
      if (path.endsWith(".atlas")) return new Response("broken.png\n\nlate.png");
      if (path.endsWith("broken.png")) return new Response(null, { status: 404 });
      await new Promise((resolve) => setTimeout(resolve, 1));
      return loadAsset(path);
    });
    await expect(loadSpine38Model({
      ...model, resources: { ...model.resources, textures: ["broken.png", "late.png"] },
    })).rejects.toThrow("Failed to load Spine texture: 404");
    expect(bitmaps[0].close).toHaveBeenCalledOnce();
  });
});
