import { describe, expect, it, vi, afterEach } from "vitest";
import { AudioRmsMouthDriver, TextCadenceMouthDriver } from "./MouthDriver";
import type { Live2DSprite } from "easy-live2d";

function makeMockSprite() {
  return { setParameterValueById: vi.fn(), destroyed: false };
}

describe("TextCadenceMouthDriver", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  function setup() {
    let now = 0;
    vi.spyOn(performance, "now").mockImplementation(() => now);
    const raf = vi.fn();
    vi.stubGlobal("requestAnimationFrame", raf);
    const driver = new TextCadenceMouthDriver();
    const sprite = makeMockSprite();
    const model = sprite as unknown as Live2DSprite;
    function render(t: number) {
      now = t;
      driver.apply(model);
      return sprite.setParameterValueById.mock.lastCall?.[1];
    }
    return { driver, sprite, model, render, raf };
  }

  it("ignores text before attach and empty deltas without scheduling frames", () => {
    const { driver, model, render, raf } = setup();
    driver.onTextDelta("hello");
    expect(render(0)).toBeUndefined();
    driver.attach(model);
    driver.onTextDelta("");
    expect(render(50)).toBe(0);
    expect(raf).not.toHaveBeenCalled();
  });

  it("samples a 400 ms envelope directly at render time, including the last frame", () => {
    const { driver, model, render, raf } = setup();
    driver.attach(model);
    driver.onTextDelta("hello");
    expect(render(0)).toBe(0);
    expect(render(200)).toBeCloseTo(0.8);
    expect(render(400)).toBe(0);
    expect(raf).not.toHaveBeenCalled();
  });

  it("keeps deltas serial and skips expired ones at a low frame rate", () => {
    const { driver, model, render } = setup();
    driver.attach(model);
    driver.onTextDelta("a"); // 100 ms
    driver.onTextDelta("bc"); // 160 ms
    driver.onTextDelta("hello"); // 400 ms
    expect(render(50)).toBeCloseTo(0.8);
    expect(render(460)).toBeCloseTo(0.8);
    expect(render(1000)).toBe(0);
    driver.onTextDelta("hi");
    expect(render(1080)).toBeCloseTo(0.8);
  });

  it("clears queued syllables and ignores stale inputs while detached", () => {
    const { driver, sprite, model, render } = setup();
    driver.attach(model);
    driver.onTextDelta("hello");
    expect(render(200)).toBeCloseTo(0.8);
    driver.detach();
    expect(sprite.setParameterValueById).toHaveBeenLastCalledWith("ParamMouthOpenY", 0);
    driver.onTextDelta("hidden");
    render(220);
    expect(sprite.setParameterValueById).toHaveBeenCalledTimes(2);
    driver.attach(model);
    expect(render(250)).toBe(0);
    driver.onTextDelta("hi");
    expect(render(330)).toBeCloseTo(0.8);
  });

  it("never drives an unrelated or destroyed model on cleanup", () => {
    const { driver, sprite, model } = setup();
    driver.attach(model);
    const other = makeMockSprite();
    driver.apply(other as unknown as Live2DSprite);
    sprite.destroyed = true;
    driver.detach();
    expect(other.setParameterValueById).not.toHaveBeenCalled();
    expect(sprite.setParameterValueById).not.toHaveBeenCalled();
  });
});

describe("AudioRmsMouthDriver (stub)", () => {
  it("stub 实现可实例化 + 接口三个方法可调（17c 占位）", () => {
    const driver = new AudioRmsMouthDriver();
    const sprite = makeMockSprite();
    driver.attach(sprite as never);
    driver.onAudioFrame?.(new Float32Array([0, 0.1, 0.2]), 16000);
    driver.detach();
    expect(sprite.setParameterValueById).not.toHaveBeenCalled();
  });
});
