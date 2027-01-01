import * as PIXI7 from "pixi7";
import { BaseTexture } from "@pixi/core";
import type { Container } from "@pixi/display";
import { Spine as Spine38, TextureAtlas } from "pixi-spine";
import { AtlasAttachmentLoader, SkeletonBinary } from "@pixi-spine/runtime-3.8";
import type { SpineAvatarModelEntry } from "@/avatar-models";

interface Spine38Resource {
  spineData: Promise<ConstructorParameters<typeof Spine38>[0]>;
  textures: BaseTexture[];
  users: number;
}

interface Spine38TextureQualityTarget {
  baseTexture: object;
}

// Count pending loads as well as mounted instances. Only live aliases may retain pages.
const spine38ResourceCache = new Map<string, Spine38Resource>();

export function getSpine38AssetAlias(entry: SpineAvatarModelEntry): string {
  return `spine38:v6:${entry.id}@${entry.contentRevision ?? "builtin"}`;
}

export function applySpine38TextureQuality(texture: Spine38TextureQualityTarget): void {
  const baseTexture = texture.baseTexture as BaseTexture;
  baseTexture.setStyle(
    PIXI7.SCALE_MODES.LINEAR as Parameters<BaseTexture["setStyle"]>[0],
    PIXI7.MIPMAP_MODES.ON as Parameters<BaseTexture["setStyle"]>[1],
  );
}

function readAtlasTexturePages(atlasText: string): string[] {
  const pages: string[] = [];
  let expectsPageTexture = true;
  for (const line of atlasText.split(/\r?\n/)) {
    const trimmed = line.trim();
    if (trimmed === "") {
      expectsPageTexture = true;
      continue;
    }
    if (expectsPageTexture) {
      pages.push(trimmed);
      expectsPageTexture = false;
      continue;
    }
    expectsPageTexture = false;
  }
  return pages;
}

async function loadSpine38TextureAtlas(entry: SpineAvatarModelEntry, owned: BaseTexture[]) {
  if (!entry.resources.textures?.length) {
    throw new Error(`Missing Spine atlas textures: ${entry.id}`);
  }

  const response = await fetch(entry.resources.atlas);
  if (!response.ok) {
    throw new Error(`Failed to load Spine atlas: ${response.status}`);
  }
  const atlasText = await response.text();
  const pages = readAtlasTexturePages(atlasText);
  const textures = new Map<string, BaseTexture>();
  // Do not release a failed atlas while another page is still decoding.
  const results = await Promise.allSettled(
    pages.map(async (page: string, index: number) => {
      const texturePath = entry.resources.textures?.[index];
      if (!texturePath) return;
      const textureResponse = await fetch(texturePath);
      if (!textureResponse.ok) {
        throw new Error(`Failed to load Spine texture: ${textureResponse.status}`);
      }
      const bitmap = await createImageBitmap(await textureResponse.blob());
      // BaseTexture.from adds the bitmap to Pixi's global cache. We own this
      // decode exclusively, including closing its ImageBitmap on destruction.
      let baseTexture: BaseTexture;
      try {
        baseTexture = new BaseTexture(bitmap, { resourceOptions: { ownsImageBitmap: true } });
      } catch (error) {
        bitmap.close();
        throw error;
      }
      owned.push(baseTexture);
      applySpine38TextureQuality({ baseTexture });
      textures.set(page, baseTexture);
    }),
  );
  const failure = results.find((result) => result.status === "rejected");
  if (failure) throw failure.reason;

  return await new Promise<TextureAtlas>((resolve, reject) => {
    let atlas: TextureAtlas | null = null;
    atlas = new TextureAtlas(
      atlasText,
      (page: string, callback: (baseTexture: unknown) => void) => {
        const texture = textures.get(page) ?? owned[0];
        if (!texture) {
          reject(new Error(`Missing Spine atlas texture: ${page}`));
          return;
        }
        callback(texture);
      },
      (loadedAtlas?: TextureAtlas) => {
        const resolvedAtlas = loadedAtlas ?? atlas;
        if (!resolvedAtlas) {
          reject(new Error("Failed to construct Spine texture atlas"));
          return;
        }
        resolve(resolvedAtlas);
      },
    );
  });
}

async function loadSpine38Data(entry: SpineAvatarModelEntry, textures: BaseTexture[]) {
  const spineAtlas = await loadSpine38TextureAtlas(entry, textures);
  const response = await fetch(entry.resources.skeleton);
  if (!response.ok) {
    throw new Error(`Failed to load Spine skeleton: ${response.status}`);
  }
  const skeleton = new Uint8Array(await response.arrayBuffer());
  const parser = new SkeletonBinary(new AtlasAttachmentLoader(spineAtlas));
  parser.scale = entry.spine.fit?.readerScale ?? 1;
  return parser.readSkeletonData(skeleton);
}

export async function loadSpine38Model(entry: SpineAvatarModelEntry): Promise<Spine38> {
  const alias = getSpine38AssetAlias(entry);
  let resource = spine38ResourceCache.get(alias);
  if (!resource) {
    const textures: BaseTexture[] = [];
    resource = { spineData: loadSpine38Data(entry, textures), textures, users: 0 };
    spine38ResourceCache.set(alias, resource);
  }
  resource.users++;
  const release = () => {
    if (--resource.users !== 0) return;
    spine38ResourceCache.delete(alias);
    for (const texture of resource.textures) texture.destroy();
  };
  try {
    const spine = new Spine38(await resource.spineData) as Spine38 & Pick<Container, "once">;
    // Includes both cancelled loads and the normal recursive stage teardown.
    spine.once("destroyed", release);
    return spine;
  } catch (error) {
    release();
    throw error;
  }
}
