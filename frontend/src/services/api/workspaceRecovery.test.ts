import { beforeEach, expect, it, vi } from "vitest";
import { workspaceMaintenanceApi } from "./workspaceRecovery";

const { get, post } = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("../http", () => ({ http: { get, post } }));

beforeEach(() => { vi.resetAllMocks(); });

it("rechecks only resource occupancy and uses the original host case for cleanup", async () => {
  const base = "/v1/workspace-maintenance";
  const { signal } = new AbortController();
  await workspaceMaintenanceApi.list(signal);
  await workspaceMaintenanceApi.recheck();
  await workspaceMaintenanceApi.resolveCleanup("case/ref", "retain");
  await workspaceMaintenanceApi.resolveCleanup("second/ref", "retry_cleanup");
  expect(get).toHaveBeenCalledExactlyOnceWith(base, { signal });
  expect(post.mock.calls).toEqual([
    [`${base}/recheck`, {}],
    [`${base}/cleanups/case%2Fref`, { action: "retain" }],
    [`${base}/cleanups/second%2Fref`, { action: "retry_cleanup" }],
  ]);
});
