import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../http", () => ({
  http: {
    get: vi.fn(),
    post: vi.fn(),
    delete: vi.fn(),
  },
}));

import { http } from "../http";
import { sessionsApi } from "./sessions";

it("passes opaque directory cursors in the page body and escapes change watermarks", () => {
  const params = { scope: "archived", q: "读", limit: 50, cursor: "a+/=" } as const;
  sessionsApi.directory(params);
  sessionsApi.directoryChanges("generation:2+/=");
  expect(http.post).toHaveBeenCalledWith("/v1/session-directory/page", params);
  expect(http.get).toHaveBeenCalledWith("/v1/session-directory/changes?after=generation%3A2%2B%2F%3D");
});

it("binds deletes to an optional operation ID and queries original receipts using GET", () => {
  sessionsApi.delete("im:g/a");
  sessionsApi.delete("im:g/a", "op");
  sessionsApi.deleteArchived({ q: " a ", operationId: "batch" });
  sessionsApi.pendingDeletions("single", "im:g/a");
  sessionsApi.deletionResult("batch");
  expect(http.delete).toHaveBeenNthCalledWith(1, "/v1/sessions/im%3Ag%2Fa");
  expect(http.delete).toHaveBeenNthCalledWith(2, "/v1/sessions/im%3Ag%2Fa?operation_id=op");
  expect(http.delete).toHaveBeenNthCalledWith(3, "/v1/sessions/archived?q=a&operation_id=batch");
  expect(http.get).toHaveBeenCalledWith("/v1/session-deletions?kind=single&selection=im%3Ag%2Fa");
  expect(http.get).toHaveBeenCalledWith("/v1/session-deletions/batch");
});

it("scopes prepare and cancellation to the same window's edit without renewing on GET", () => {
  sessionsApi.prepare("im:g/a", undefined, "draft+1");
  sessionsApi.cancelPreparation("im:g/a", "draft+1");
  sessionsApi.preparation("im:g/a");
  const path = "/v1/sessions/im%3Ag%2Fa/prepare";
  expect(http.post).toHaveBeenCalledWith(`${path}?owner_id=draft%2B1`, {}, { signal: undefined });
  expect(http.delete).toHaveBeenCalledWith(`${path}?owner_id=draft%2B1`);
  expect(http.get).toHaveBeenCalledWith(path, { signal: undefined });
});

describe("sessionsApi.get", () => {
  beforeEach(() => {
    vi.mocked(http.get).mockReset();
  });

  it("requests only active events and encodes the session id", () => {
    sessionsApi.get("im:qq/group 1");

    expect(http.get).toHaveBeenCalledWith(
      "/v1/sessions/im%3Aqq%2Fgroup%201/history?turn_limit=10",
    );
  });

  it("requests the preceding complete-turn page with its original epoch", () => {
    sessionsApi.getOlder("im:qq/group 1", "turn:31/user", "epoch 1");

    expect(http.get).toHaveBeenCalledWith(
      "/v1/sessions/im%3Aqq%2Fgroup%201/history?turn_limit=30&before=turn%3A31%2Fuser&history_epoch=epoch+1",
    );
  });

  it("retries a latest-page history conflict once with the same encoded identity", async () => {
    const detail = { session_id: "im:qq/group 1", active_events: [] };
    vi.mocked(http.get).mockRejectedValueOnce({ code: "history_changed" })
      .mockResolvedValueOnce(detail);
    await expect(sessionsApi.get("im:qq/group 1")).resolves.toBe(detail);
    expect(http.get).toHaveBeenCalledTimes(2);
    expect(vi.mocked(http.get).mock.calls[1]).toEqual(vi.mocked(http.get).mock.calls[0]);
  });

  it("stops after a second conflict and permits a later explicit retry", async () => {
    const error = { code: "history_changed" };
    vi.mocked(http.get).mockRejectedValue(error);
    await expect(sessionsApi.get("sid")).rejects.toBe(error);
    expect(http.get).toHaveBeenCalledTimes(2);
    const detail = { session_id: "sid", active_events: [] };
    vi.mocked(http.get).mockResolvedValueOnce(detail);
    await expect(sessionsApi.get("sid")).resolves.toBe(detail);
    expect(http.get).toHaveBeenCalledTimes(3);
  });

  it.each(["network", "http_error", "session_busy"])("does not retry %s errors", async (code) => {
    const error = { code };
    vi.mocked(http.get).mockRejectedValue(error);
    await expect(sessionsApi.get("sid")).rejects.toBe(error);
    expect(http.get).toHaveBeenCalledTimes(1);
  });

  it("leaves an older-page epoch conflict to its navigation owner", async () => {
    const error = { code: "history_changed" };
    vi.mocked(http.get).mockRejectedValue(error);
    await expect(sessionsApi.getOlder("sid", "cursor", "epoch")).rejects.toBe(error);
    expect(http.get).toHaveBeenCalledTimes(1);
  });
});

describe("sessionsApi.search", () => {
  beforeEach(() => {
    vi.mocked(http.get).mockReset();
  });

  it("encodes the query and bounded result limits", () => {
    sessionsApi.search("  中文 & Needle  ", { messageLimit: 12, titleLimit: 4 });

    expect(http.get).toHaveBeenCalledWith(
      "/v1/sessions/search?q=%E4%B8%AD%E6%96%87+%26+Needle&message_limit=12&title_limit=4",
    );
  });
});
