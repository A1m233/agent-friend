import { createContext, useContext, useLayoutEffect, useState, type Dispatch, type ReactNode, type SetStateAction } from "react";
import { ChevronRight } from "lucide-react";
import { Button, Separator } from "@/components/ui";
import { cn } from "@/utils/cn";

type Choice = { open: boolean; dismissedTarget?: string };
type Choices = Map<string, Choice>;
const DisclosureState = createContext<[Choices, Dispatch<SetStateAction<Choices>>] | null>(null);

export function ExecutionDisclosureStateProvider({ children }: { children: ReactNode }) {
  const state = useState<Choices>(() => new Map());
  return <DisclosureState.Provider value={state}>{children}</DisclosureState.Provider>;
}

export function ExecutionDisclosure({ children, label, enabled, collapse, revealTarget, onDisclosureChange, disclosureId = "local", showHeader = true, interactive = true }: {
  children: (open: boolean) => ReactNode;
  label: ReactNode;
  showHeader?: boolean;
  enabled: boolean;
  interactive?: boolean;
  collapse: boolean;
  revealTarget?: string;
  onDisclosureChange?: () => void;
  disclosureId?: string;
}) {
  const shared = useContext(DisclosureState);
  const local = useState<Choices>(() => new Map());
  const [choices, setChoices] = shared ?? local;
  const choice = choices.get(disclosureId);
  const searchOpen = !!revealTarget && revealTarget !== choice?.dismissedTarget;
  const open = !enabled || !interactive || searchOpen || (choice?.open ?? !collapse);
  useLayoutEffect(() => {
    if (choice && (!interactive || (choice.dismissedTarget && choice.dismissedTarget !== revealTarget))) {
      setChoices((previous) => {
        if (previous.get(disclosureId) !== choice) return previous;
        const next = new Map(previous);
        if (!interactive) next.delete(disclosureId);
        else next.set(disclosureId, { open: choice.open });
        return next;
      });
    }
  }, [choice, disclosureId, interactive, revealTarget, setChoices]);
  return (
    <>
      {showHeader && <>{enabled && interactive ? <Button variant="ghost" size="sm" aria-expanded={open}
        aria-label={open ? "收起执行过程" : "展开执行过程"}
        className="h-auto justify-start gap-1 self-start whitespace-normal px-0.5 text-sm leading-normal font-normal text-muted hover:bg-transparent hover:text-muted has-[>svg]:px-0.5"
        onClick={() => {
          onDisclosureChange?.();
          setChoices((previous) => new Map(previous).set(disclosureId, { open: !open, dismissedTarget: revealTarget }));
        }}>
        {label}
        <ChevronRight aria-hidden className={cn("size-3.5 shrink-0 transition-transform", open && "rotate-90")} />
      </Button> : <div className="px-0.5 text-sm leading-normal font-normal text-muted" data-run-status-line>{label}</div>}
      <Separator style={{ height: "var(--size-chat-run-divider)" }} data-run-separator />
      </>}
      {children(open)}
    </>
  );
}
