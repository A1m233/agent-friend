// @vitest-environment jsdom
import { act, createElement } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, expect, it, vi } from "vitest";
import type { Application, Container } from "pixi.js";
import type { Live2DAvatarModelEntry } from "@/avatar-models";
import { usePetLive2D } from "./usePetLive2D";

const runtime = vi.hoisted(() => ({
  prime: vi.fn(),
  size: vi.fn(),
  destroy: vi.fn(),
  onReady: () => {},
  resolve: () => {},
}));
vi.mock("pixi.js", () => ({}));
vi.mock("easy-live2d", () => ({
  Config: {},
  LogLevel: {},
  Live2DSprite: class {
    _ctx = { timeManager: { update: runtime.prime } };
    ready = new Promise<void>((resolve) => { runtime.resolve = resolve; });
    setSize = runtime.size;
    destroy = runtime.destroy;
    onLive2D(event: string, fn: () => void) {
      if (event === "ready") runtime.onReady = fn;
    }
    getModelCanvasSize() { return { width: 100, height: 170 }; }
  },
}));

afterEach(() => {
  vi.resetAllMocks();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

async function mountAvatar() {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  const visibility = vi.spyOn(document, "visibilityState", "get").mockReturnValue("hidden");
  const root = createRoot(document.createElement("div"));
  const slot = { current: { addChild: vi.fn(), removeChildren: vi.fn() } as unknown as Container };
  const app = { renderer: {}, ticker: {} } as Application;
  const model = {
    resources: { model3: "/test" },
    live2d: { motionGroups: {}, motionNo: {}, spriteWidth: 200 },
  } as unknown as Live2DAvatarModelEntry;
  const invalidate = vi.fn();
  const releaseModel = vi.fn();
  const modelReady = vi.fn(() => releaseModel);
  function Avatar() {
    usePetLive2D(slot, app, model, invalidate, modelReady);
    return null;
  }
  await act(async () => { root.render(createElement(Avatar)); });
  return {
    invalidate,
    modelReady,
    releaseModel,
    show(value: boolean) {
      visibility.mockReturnValue(value ? "visible" : "hidden");
      document.dispatchEvent(new Event("visibilitychange"));
    },
    unmount: () => act(() => root.unmount()),
  };
}

it("keeps hidden startup dormant and rebases the model at ready and after sleep", async () => {
  const avatar = await mountAvatar();
  expect(runtime.prime).not.toHaveBeenCalled();
  avatar.show(true);
  expect(runtime.prime).toHaveBeenCalledTimes(1);
  runtime.onReady();
  expect(avatar.modelReady).not.toHaveBeenCalled();
  await act(async () => runtime.resolve());
  expect(avatar.modelReady).toHaveBeenCalledTimes(1);
  expect(runtime.size).toHaveBeenCalledWith({ width: 200, height: 340 });
  expect(runtime.prime).toHaveBeenCalledTimes(2);
  avatar.show(false);
  expect(runtime.prime).toHaveBeenCalledTimes(2);
  avatar.show(true);
  avatar.show(true);
  expect(runtime.prime).toHaveBeenCalledTimes(3);
  avatar.unmount();
  expect(avatar.releaseModel).toHaveBeenCalledTimes(1);
  avatar.show(false);
  avatar.show(true);
  expect(runtime.prime).toHaveBeenCalledTimes(3);
  expect(runtime.destroy).toHaveBeenCalledTimes(1);
});

it("a late ready event after a model switch never updates or disposes the sprite twice", async () => {
  const avatar = await mountAvatar();
  avatar.unmount();
  runtime.onReady();
  await act(async () => runtime.resolve());
  expect(runtime.destroy).toHaveBeenCalledTimes(1);
  expect(runtime.prime).not.toHaveBeenCalled();
  expect(avatar.invalidate).not.toHaveBeenCalled();
  expect(avatar.modelReady).not.toHaveBeenCalled();
});

it("clock adapter failure leaves native rendering and subsequent visibility events usable", async () => {
  const warning = vi.spyOn(console, "warn").mockImplementation(() => {});
  const avatar = await mountAvatar();
  try {
    runtime.prime.mockImplementation(() => { throw new Error("incompatible clock"); });
    avatar.show(true);
    runtime.onReady();
    await act(async () => runtime.resolve());
    avatar.show(false);
    avatar.show(true);
    expect(avatar.invalidate).toHaveBeenCalledTimes(1);
    expect(runtime.prime).toHaveBeenCalledTimes(1);
    expect(warning).toHaveBeenCalledTimes(1);
  } finally {
    avatar.unmount();
  }
});
