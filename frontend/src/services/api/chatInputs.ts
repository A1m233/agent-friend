import type { RunStreamInput } from "../stream";
import { buildRunAgentInput } from "../stream";
import { http } from "../http";

export interface InputReceipt {
  sessionId: string;
  messageId: string;
  ownerRunId: string;
  accepted: true;
  previousEventId: string | null;
}

export type ChatInput = RunStreamInput & { messageId: string };

function checkReceipt(receipt: InputReceipt, sessionId: string, messageId: string): InputReceipt {
  if (receipt?.accepted !== true || receipt.sessionId !== sessionId || receipt.messageId !== messageId
      || !receipt.ownerRunId || (receipt.previousEventId !== null && typeof receipt.previousEventId !== "string")) {
    throw { code: "invalid_response", friendly: "消息接收结果尚未确认。" };
  }
  return receipt;
}

export const chatInputsApi = {
  async submit(input: ChatInput): Promise<InputReceipt> {
    const result = await http.post<unknown, InputReceipt>("/ag-ui/input", buildRunAgentInput(input));
    return checkReceipt(result, input.threadId, input.messageId);
  },
  async get(sessionId: string, messageId: string): Promise<InputReceipt> {
    const result = await http.get<unknown, InputReceipt>(
      `/v1/sessions/${encodeURIComponent(sessionId)}/inputs/${encodeURIComponent(messageId)}`,
    );
    return checkReceipt(result, sessionId, messageId);
  },
};
