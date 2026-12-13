import {
  type ComponentProps,
  type ReactNode,
  forwardRef,
  useEffect,
  useImperativeHandle,
  useLayoutEffect,
  useRef,
} from "react";
import { ChatSender } from "@tdesign-react/chat";
import { cn } from "@/utils/cn";
import { readStringEventValue } from "@/utils/webComponentEvents";
import { extractClipboardFiles } from "./attachmentInput";
import { findSenderTextarea, type ChatSenderEditorState } from "./chatSenderEditor";

type ChatSenderProps = ComponentProps<typeof ChatSender>;

interface ChatSenderBoxProps extends ChatSenderProps {
  placement: "bottom";
  children?: ReactNode;
  className?: string;
  onNativeValueChange?: (value: string) => void;
  onNativePasteFiles?: (files: File[]) => void;
  shouldIgnoreNativeValueChange?: () => boolean;
  sendBlocked?: boolean;
  /** Session-scoped send or execution-scoped stop intent for the shared native action. */
  actionKey?: string;
  blockedSendReason?: string;
  onBlockedSend?: () => void;
  onNativeEditorChange?: (state: ChatSenderEditorState) => void;
  voiceSelection?: { text: string; caret: number } | null;
}

export const ChatSenderBox = forwardRef<HTMLElement, ChatSenderBoxProps>(
  (
    {
      placement,
      className,
      onNativeValueChange,
      onNativePasteFiles,
      shouldIgnoreNativeValueChange,
      sendBlocked = false,
      actionKey,
      blockedSendReason,
      onBlockedSend,
      onNativeEditorChange,
      voiceSelection,
      children,
      ...props
    },
    forwardedRef,
  ) => {
    const senderRef = useRef<HTMLElement | null>(null);
    const composingRef = useRef(false);
    const pressedAction = useRef<string | null>(null);
    const restoringSelectionRef = useRef(false);

    // TDesign's React wrapper binds events through ref.current, so ChatSender must receive an object ref.
    useImperativeHandle(forwardedRef, () => senderRef.current!, []);

    useEffect(() => {
      // Keep the sender's own button, icon and disabled styles. A native title
      // explains the disabled action without replacing it through the actions slot.
      const action = senderRef.current?.shadowRoot?.querySelector<HTMLElement>(".t-chat__input__button");
      if (!action) return;
      const button = action.shadowRoot?.querySelector("button");
      const reason = !props.loading && blockedSendReason;
      if (reason) action.title = reason;
      if (button) {
        const label = props.loading ? (props.sendBtnLoading ? "正在停止" : "停止当前回复") : "发送";
        button.setAttribute("aria-label", label);
        button.title = reason || label;
      }
      return () => {
        if (reason) action.removeAttribute("title");
        button?.removeAttribute("aria-label");
        button?.removeAttribute("title");
      };
    }, [blockedSendReason, props.loading, props.sendBtnLoading]);

    useLayoutEffect(() => {
      const sender = senderRef.current;
      if (!sender || !actionKey) return;
      const onAction = (event: Event) => event.composedPath().some(
        node => node instanceof HTMLElement && node.classList.contains("t-chat__input__button"),
      );
      const press = (event: Event) => { pressedAction.current = onAction(event) ? actionKey : null; };
      const key = (event: KeyboardEvent) => {
        if (event.key !== "Enter" && event.key !== " ") return;
        if (event.repeat && onAction(event)) event.preventDefault();
        else press(event);
      };
      const click = (event: MouseEvent) => {
        const pressed = pressedAction.current;
        pressedAction.current = null;
        if (!onAction(event)) return;
        // The same native button survives a send, a session change and a run handoff.
        // Do not reinterpret the second click of a double-click as a stop.
        if ((pressed && pressed !== actionKey) || (props.loading && event.detail > 1)) {
          event.preventDefault();
          event.stopImmediatePropagation();
        }
      };
      sender.addEventListener("pointerdown", press, true);
      sender.addEventListener("keydown", key, true);
      sender.addEventListener("click", click, true);
      return () => {
        sender.removeEventListener("pointerdown", press, true);
        sender.removeEventListener("keydown", key, true);
        sender.removeEventListener("click", click, true);
      };
    }, [actionKey, props.loading]);

    useEffect(() => {
      if (!voiceSelection || !senderRef.current) return;
      let active = true;
      restoringSelectionRef.current = true;
      // The React wrapper forwards value to its Web Component after React's
      // layout phase. Restore after that update, without stealing focus.
      queueMicrotask(() => {
        if (!active) return;
        const textarea = senderRef.current ? findSenderTextarea(senderRef.current) : null;
        if (textarea?.value === voiceSelection.text && !composingRef.current) {
          textarea.setSelectionRange(voiceSelection.caret, voiceSelection.caret);
        }
        restoringSelectionRef.current = false;
      });
      return () => { active = false; restoringSelectionRef.current = false; };
    }, [voiceSelection, props.value]);

    useEffect(() => {
      const el = senderRef.current;
      if (!el) return;
      // TDesign chat-sender 的内部 keydown 未完整处理 IME composition。
      // 在 host 上用 capture listener 截住 composition Enter，让 IME 自己确认候选词。
      const reportEditor = (event: Event) => {
        if (restoringSelectionRef.current || shouldIgnoreNativeValueChange?.()) return;
        const textarea = event.composedPath().find((target) => target instanceof HTMLTextAreaElement);
        if (!(textarea instanceof HTMLTextAreaElement)) return;
        onNativeEditorChange?.({
          text: textarea.value, caret: textarea.selectionEnd, composing: composingRef.current,
        });
      };
      const onCompStart = (event: Event) => {
        composingRef.current = true;
        reportEditor(event);
      };
      const onCompEnd = (event: Event) => {
        composingRef.current = false;
        reportEditor(event);
      };
      const onKey = (e: KeyboardEvent) => {
        const inIme = composingRef.current || e.isComposing || e.keyCode === 229 || e.key === "Process";
        if ((e.key === "Enter" || e.key === "Process") && inIme) {
          e.stopPropagation();
          e.stopImmediatePropagation();
          return;
        }
        if (
          e.key === "Enter" && (sendBlocked || props.loading)
          && e.composedPath().some((target) => target instanceof HTMLTextAreaElement)
        ) {
          if (!e.shiftKey && !props.loading && onBlockedSend) {
            e.preventDefault();
            if (!e.repeat) onBlockedSend();
          }
          // Let Shift+Enter and busy-state draft editing keep their native newline.
          e.stopPropagation();
          e.stopImmediatePropagation();
        }
      };
      const onNativeChange = (e: Event) => {
        if (shouldIgnoreNativeValueChange?.()) return;
        const value = readStringEventValue(e);
        if (value === null) return;
        onNativeValueChange?.(value);
      };
      const onPaste = (event: ClipboardEvent) => {
        if (!onNativePasteFiles) return;
        const files = extractClipboardFiles(event.clipboardData);
        if (files.length === 0) return;
        event.preventDefault();
        onNativePasteFiles(files);
      };
      el.addEventListener("compositionstart", onCompStart, true);
      el.addEventListener("compositionend", onCompEnd, true);
      for (const name of ["input", "select", "keyup", "mouseup"]) el.addEventListener(name, reportEditor, true);
      el.addEventListener("keydown", onKey, true);
      el.addEventListener("paste", onPaste, true);
      el.addEventListener("change", onNativeChange);
      el.addEventListener("input", onNativeChange);
      return () => {
        el.removeEventListener("compositionstart", onCompStart, true);
        el.removeEventListener("compositionend", onCompEnd, true);
        for (const name of ["input", "select", "keyup", "mouseup"]) el.removeEventListener(name, reportEditor, true);
        el.removeEventListener("keydown", onKey, true);
        el.removeEventListener("paste", onPaste, true);
        el.removeEventListener("change", onNativeChange);
        el.removeEventListener("input", onNativeChange);
      };
    }, [onNativeEditorChange, onNativePasteFiles, onNativeValueChange, shouldIgnoreNativeValueChange, props.loading, sendBlocked, onBlockedSend]);

    return (
      <div
        data-placement={placement}
        className={cn("rounded-2xl shadow-lg", className)}
      >
        <ChatSender ref={senderRef} {...props}>
          {children}
        </ChatSender>
      </div>
    );
  },
);

ChatSenderBox.displayName = "ChatSenderBox";
