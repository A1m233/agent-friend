import type { RunStreamInput } from "../stream";
import { buildRunAgentInput } from "../stream";
import { http } from "../http";

export interface InputReceipt {
  sessionId: string;
  messageId: string;
  ownerRunId: string;
  accepted: true;
  previousEventId: string | null;
  sessionCreatedAt?: string;
}

/** The original startup shape stays text-only. Older servers reject an unknown purpose. */
export type InputTarget = ({ kind: "existing"; createdAt: string } | { kind: "new" }) & {
  purpose?: "ordinary";
};
export type ChatInput = RunStreamInput & {
  messageId: string;
  inputTarget?: InputTarget;
  applyModelConfig?: boolean;
};
export type TargetedChatInput = ChatInput & { inputTarget: InputTarget };

function inputBody(input: ChatInput) {
  const body = buildRunAgentInput(input);
  return input.inputTarget ? {
    ...body,
    forwardedProps: {
      ...body.forwardedProps, inputTarget: input.inputTarget,
      ...(input.applyModelConfig ? { applyModelConfig: true } : {}),
    },
  } : body;
}

function checkReceipt(receipt: InputReceipt, sessionId: string, messageId: string, target?: InputTarget): InputReceipt {
  if (receipt?.accepted !== true || receipt.sessionId !== sessionId || receipt.messageId !== messageId
      || !receipt.ownerRunId || (receipt.previousEventId !== null && typeof receipt.previousEventId !== "string")) {
    throw { code: "invalid_response", friendly: "消息接收结果尚未确认。" };
  }
  if (target && (typeof receipt.sessionCreatedAt !== "string" || !receipt.sessionCreatedAt ||
      (target.kind === "existing" && receipt.sessionCreatedAt !== target.createdAt))) {
    throw { code: "invalid_response", friendly: "原会话的收件结果尚未确认。" };
  }
  return receipt;
}

export const chatInputsApi = {
  async submit(input: ChatInput): Promise<InputReceipt> {
    const path = input.inputTarget ? "/ag-ui/input/targeted" : "/ag-ui/input";
    const result = await http.post<unknown, InputReceipt>(path, inputBody(input));
    return checkReceipt(result, input.threadId, input.messageId, input.inputTarget);
  },
  async targetedReceipt(input: ChatInput): Promise<InputReceipt> {
    const result = await http.post<unknown, InputReceipt>("/ag-ui/input/targeted/receipt", inputBody(input));
    return checkReceipt(result, input.threadId, input.messageId, input.inputTarget);
  },
  async get(sessionId: string, messageId: string): Promise<InputReceipt> {
    const result = await http.get<unknown, InputReceipt>(
      `/v1/sessions/${encodeURIComponent(sessionId)}/inputs/${encodeURIComponent(messageId)}`,
    );
    return checkReceipt(result, sessionId, messageId);
  },
};
