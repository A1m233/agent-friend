import { describe, expect, it } from "vitest";

import {
  canStartVoiceCall,
  isSameVoiceSession,
  isVoiceCallBlockingText,
  isVoiceCallLive,
  voiceActivityLabel,
  voiceFailureStageLabel,
  voicePhaseLabel,
} from "./voiceStateMachine";

describe("voiceStateMachine", () => {
  it("只阻止本次通话绑定的会话，不能影响同名重建", () => {
    const voice = { sessionId: "same", sessionCreatedAt: "2026-12-01T00:00:00Z" };
    expect(isSameVoiceSession(voice, "same", voice.sessionCreatedAt)).toBe(true);
    expect(isSameVoiceSession(voice, "same", "2026-12-02T00:00:00Z")).toBe(false);
    expect(isSameVoiceSession(voice, "other", voice.sessionCreatedAt)).toBe(false);
    expect(isSameVoiceSession(voice, "same")).toBe(true);
  });
  it("只在空闲、结束、错误态允许开始新通话", () => {
    expect(canStartVoiceCall("idle")).toBe(true);
    expect(canStartVoiceCall("ended")).toBe(true);
    expect(canStartVoiceCall("error")).toBe(true);
    expect(canStartVoiceCall("dialing")).toBe(false);
    expect(canStartVoiceCall("preparing_runtime")).toBe(false);
    expect(canStartVoiceCall("preflighting")).toBe(false);
    expect(canStartVoiceCall("preparing_microphone")).toBe(false);
    expect(canStartVoiceCall("connecting_agent")).toBe(false);
    expect(canStartVoiceCall("active")).toBe(false);
    expect(canStartVoiceCall("stopping")).toBe(false);
  });

  it("通话链路占用当前文字输入", () => {
    expect(isVoiceCallBlockingText("dialing")).toBe(true);
    expect(isVoiceCallBlockingText("preparing_runtime")).toBe(true);
    expect(isVoiceCallBlockingText("preflighting")).toBe(true);
    expect(isVoiceCallBlockingText("joining_room")).toBe(true);
    expect(isVoiceCallBlockingText("preparing_microphone")).toBe(true);
    expect(isVoiceCallBlockingText("connecting_agent")).toBe(true);
    expect(isVoiceCallBlockingText("starting_agent")).toBe(true);
    expect(isVoiceCallBlockingText("active")).toBe(true);
    expect(isVoiceCallBlockingText("stopping")).toBe(true);
    expect(isVoiceCallBlockingText("confirming_tunnel")).toBe(false);
    expect(isVoiceCallBlockingText("ended")).toBe(false);
  });

  it("live 态不包含 stopping", () => {
    expect(isVoiceCallLive("active")).toBe(true);
    expect(isVoiceCallLive("stopping")).toBe(false);
  });

  it("提供用户可见状态文案", () => {
    expect(voicePhaseLabel("active")).toBe("正在听...");
    expect(voicePhaseLabel("preparing_runtime")).toBe("正在准备语音服务...");
    expect(voicePhaseLabel("error")).toBe("没有接通");
    expect(voiceActivityLabel("thinking")).toBe("正在理解你的话");
    expect(voiceActivityLabel("speaking")).toBe("正在播放回答");
    expect(voiceActivityLabel("listening", true)).toBe("麦克风已静音");
  });

  it("提供失败阶段诊断文案", () => {
    expect(voiceFailureStageLabel("runtime_prepare")).toBe("准备语音服务");
    expect(voiceFailureStageLabel("preflight")).toBe("检查麦克风");
    expect(voiceFailureStageLabel("start_call")).toBe("创建通话");
    expect(voiceFailureStageLabel("rtc_publish")).toBe("发布麦克风");
    expect(voiceFailureStageLabel("rtc_join_publish")).toBe("RTC 入房/发布");
    expect(voiceFailureStageLabel("start_agent")).toBe("启动语音 agent");
  });
});
