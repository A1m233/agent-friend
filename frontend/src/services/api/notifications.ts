import { http } from "../http";
import type {
  AgentNotification, NotificationDebugScenario, NotificationPresentationReceipt, PreparedNotification,
} from "@/types/notification";

const path = (id: string) => `/v1/notifications/${encodeURIComponent(id)}`;

function requireDebugBuild(): void {
  if (!import.meta.env.DEV) throw new Error("通知调试仅在开发模式可用");
}

function deliveryApi(expectedRuntimeInstanceId?: string) {
  const target = expectedRuntimeInstanceId ? { expectedRuntimeInstanceId } : {};
  return {
    snapshot: (since?: string) => {
      const query = new URLSearchParams();
      if (since) query.set("since", since);
      if (expectedRuntimeInstanceId) query.set("expectedRuntimeInstanceId", expectedRuntimeInstanceId);
      return http.get<unknown, { notifications: AgentNotification[]; cursor?: string }>(
        query.size ? `/v1/notifications?${query}` : "/v1/notifications",
      );
    },
    prepare: (id: string, version: number, windowId: string) =>
      http.post<unknown, PreparedNotification>(`${path(id)}/prepare`, { version, windowId, ...target }),
    presented: (id: string, attempt: number, text: string, truncated: boolean) =>
      http.post<unknown, NotificationPresentationReceipt>(
        `${path(id)}/presented`, { attempt, text, truncated, ...target },
      ),
    dismiss: (id: string, version: number) =>
      http.post<unknown, { notification: AgentNotification }>(`${path(id)}/dismiss`, { version, ...target }),
  };
}

export const notificationsApi = {
  ...deliveryApi(),
  forRuntime: (instanceId: string) => deliveryApi(instanceId),
  /** Host-generated provided text follows the real queue, presentation receipt and sound path. */
  debug: async (scenario: NotificationDebugScenario): Promise<{ notifications: AgentNotification[] }> => {
    requireDebugBuild();
    return http.post<unknown, { notifications: AgentNotification[] }>("/v1/notifications/debug", { scenario });
  },
  clearDebug: async (): Promise<{ notifications: AgentNotification[] }> => {
    requireDebugBuild();
    return http.delete<unknown, { notifications: AgentNotification[] }>("/v1/notifications/debug");
  },
};
