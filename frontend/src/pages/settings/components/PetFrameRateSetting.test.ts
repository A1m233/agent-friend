// @vitest-environment jsdom
import { act, createElement } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui";
import { DEFAULT_SETTINGS, getSettingsSnapshot } from "@/lib/settings";
import { PetFrameRateSetting } from "./PetFrameRateSetting";

const mocks = vi.hoisted(() => ({ invoke: vi.fn(), error: vi.fn() }));
vi.mock("@tauri-apps/api/core", () => ({ invoke: mocks.invoke }));
vi.mock("@tauri-apps/api/event", () => ({ listen: async () => () => {} }));
vi.mock("sonner", () => ({ toast: { error: mocks.error } }));

let root: Root;
let container: HTMLDivElement;
let input: HTMLInputElement;

beforeEach(async () => {
  vi.resetAllMocks();
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  window.__AGENT_FRIEND_SETTINGS__ = { ...DEFAULT_SETTINGS };
  mocks.invoke.mockResolvedValue(null);
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
  await act(async () => root.render(createElement(TooltipProvider, null, createElement(PetFrameRateSetting))));
  input = container.querySelector<HTMLInputElement>('input[aria-label="帧率上限"]')!;
});

afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
  delete window.__AGENT_FRIEND_SETTINGS__;
  vi.unstubAllGlobals();
});

async function typeLimit(value: string) {
  await act(async () => {
    input.focus();
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
}

async function keyDown(target: HTMLElement, key: string) {
  await act(async () => {
    target.dispatchEvent(new KeyboardEvent("keydown", { bubbles: true, cancelable: true, key }));
  });
}

it("commits custom positive integers once on Enter or blur and cancels on Escape", async () => {
  expect(input.value).toBe("60");
  await typeLimit("45");
  expect(mocks.invoke).not.toHaveBeenCalled();
  await keyDown(input, "Enter");
  expect(getSettingsSnapshot().petFrameRateLimit).toBe(45);
  await typeLimit("144");
  await act(async () => input.blur());
  await typeLimit("30");
  await keyDown(input, "Escape");
  await act(async () => input.blur());
  expect(input.value).toBe("144");
  expect(mocks.invoke.mock.calls).toEqual([45, 144].map((value) => [
    "set_setting", { payload: { key: "petFrameRateLimit", value } },
  ]));
});

it("keeps the previous value when custom input is invalid, including typed zero", async () => {
  const invalid = ["", " ", "0", "-2", "1.5", "1e2", "Infinity", "0x20", "4294967296"];
  for (const text of invalid) {
    await typeLimit(text);
    await act(async () => input.blur());
    expect(input.value).toBe("60");
  }
  expect(mocks.error).toHaveBeenCalledTimes(invalid.length);
  expect(mocks.invoke).not.toHaveBeenCalled();
});

it("offers exactly five presets and lets users replace unlimited with a custom limit", async () => {
  const trigger = container.querySelector<HTMLButtonElement>('button[aria-label="选择帧率上限"]')!;
  await keyDown(trigger, "ArrowDown");
  const items = [...document.querySelectorAll<HTMLElement>('[role="menuitemradio"]')];
  expect(items.map((item) => item.textContent)).toEqual(["15 FPS", "30 FPS", "60 FPS默认", "120 FPS", "不限制"]);
  expect(items[2].getAttribute("aria-checked")).toBe("true");
  await act(async () => items[4].click());
  expect(getSettingsSnapshot().petFrameRateLimit).toBe(0);
  expect(input.value).toBe("不限制");
  await typeLimit("1");
  await keyDown(input, "Enter");
  expect(getSettingsSnapshot().petFrameRateLimit).toBe(1);
});

it("does not save unfinished input when opening the preset menu", async () => {
  await typeLimit("42");
  const trigger = container.querySelector<HTMLButtonElement>('button[aria-label="选择帧率上限"]')!;
  await act(async () => {
    trigger.dispatchEvent(new MouseEvent("pointerdown", { bubbles: true, cancelable: true, button: 0 }));
  });
  const items = document.querySelectorAll<HTMLElement>('[role="menuitemradio"]');
  await act(async () => items[3].click());
  expect(mocks.invoke.mock.calls).toEqual([
    ["set_setting", { payload: { key: "petFrameRateLimit", value: 120 } }],
  ]);
  expect(input.value).toBe("120");
});

it("rolls back a rejected write and reports the error", async () => {
  mocks.invoke.mockRejectedValueOnce("write_failed").mockResolvedValueOnce(DEFAULT_SETTINGS);
  await typeLimit("90");
  await keyDown(input, "Enter");
  expect(input.value).toBe("60");
  expect(getSettingsSnapshot().petFrameRateLimit).toBe(60);
  expect(mocks.error).toHaveBeenCalledOnce();
});
