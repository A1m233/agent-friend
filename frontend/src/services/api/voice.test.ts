import { beforeEach, expect, it, vi } from "vitest";
import { voiceApi } from "./voice";

const post = vi.hoisted(() => vi.fn());
vi.mock("@/services/http", () => ({ createHttp: () => ({ post }) }));

const creation = "2026-12-17T12:00:00+00:00";

beforeEach(() => {
  post.mockReset().mockResolvedValue({ call_id: "a", session_id: "s", session_created_at: creation });
});

it("sends the creation identity of an existing voice target and preserves the receipt", async () => {
  const response = await voiceApi.startCall({
    sessionId: "s", expectedSessionCreatedAt: creation, traceId: "t", expectedVoiceInstanceId: "v",
  });
  expect(response).toMatchObject({ callId: "a", sessionId: "s", sessionCreatedAt: creation });
  expect(post).toHaveBeenCalledWith("/voice/calls/targeted", expect.objectContaining({
    session_id: "s", expected_session_created_at: creation, trace_id: "t", defer_start: true,
    expected_voice_instance_id: "v",
  }));
});

it("never downgrades to an old unguarded call route on missing support", async () => {
  post.mockRejectedValueOnce({ status: 404 });
  await expect(voiceApi.startCall({ newSession: true })).rejects.toMatchObject({ status: 404 });
  expect(post).toHaveBeenCalledTimes(1);
  expect(post.mock.calls[0][0]).toBe("/voice/calls/targeted");
  expect(JSON.parse(JSON.stringify(post.mock.calls[0][1]))).toEqual({ defer_start: true });
});
