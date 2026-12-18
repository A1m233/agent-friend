// @vitest-environment jsdom
import { act, createElement } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import { retryLocalService, type LocalServiceSnapshot } from "@/services/runtime";
import { useConnectionStore } from "@/stores/connection";
import { ServiceRecoveryNotice } from "./ServiceRecoveryNotice";

vi.mock("@/services/runtime", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/services/runtime")>()),
  retryLocalService: vi.fn(async () => {}),
}));

const failure: LocalServiceSnapshot = {
  service: "bridge", hostId: "owner", generation: 2, revision: 5, instanceId: null,
  phase: "failed", desired: true, recovering: false, operationId: "failed", lastError: null,
  error: { code: "service_recovery_exhausted", message: "internal detail", retryable: true },
};

it("offers recovery only after automatic attempts stop, bound to the visible service", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  const previous = useConnectionStore.getState();
  const rootNode = document.createElement("div");
  const root = createRoot(rootNode);
  const voice = { ...failure, service: "voice" as const, revision: 8 };
  let resolveOld!: () => void;
  vi.mocked(retryLocalService).mockReturnValueOnce(new Promise((resolve) => { resolveOld = resolve; }));
  try {
    useConnectionStore.setState({ bridge: { ...failure, recovering: true } });
    await act(async () => root.render(createElement(ServiceRecoveryNotice)));
    expect(rootNode.textContent).toBe("");
    await act(async () => useConnectionStore.setState({ bridge: failure, voice }));
    expect(rootNode.textContent).toContain("对话服务连续启动失败");
    expect(rootNode.textContent).toContain("语音服务连续启动失败");
    expect(rootNode.querySelectorAll("button")).toHaveLength(2);
    expect(rootNode.textContent).not.toContain("internal detail");
    await act(async () => rootNode.querySelector("button")!.click());
    expect(retryLocalService).toHaveBeenCalledWith(failure);
    expect(rootNode.querySelector("button")!.disabled).toBe(true);
    await act(async () => useConnectionStore.setState({ bridge: { ...failure, revision: 6 } }));
    expect(rootNode.querySelector("button")!.disabled).toBe(false);
    await act(async () => resolveOld());
    await act(async () => useConnectionStore.setState({ bridge: { ...failure, phase: "starting" } }));
    expect(rootNode.querySelectorAll("button")).toHaveLength(1);
    expect(rootNode.textContent).toContain("语音服务连续启动失败");
    await act(async () => rootNode.querySelector("button")!.click());
    expect(retryLocalService).toHaveBeenLastCalledWith(voice);
  } finally {
    await act(async () => root.unmount());
    useConnectionStore.setState(previous, true);
    vi.unstubAllGlobals();
  }
});
