import { useConnectionStore } from "../connection";

/** Only compare the launch generation. Stopping and restoring admission can
 * advance the supervisor's operation generation without replacing the process. */
export function currentBridgeOwner(instanceId?: string | null, bootGeneration?: number): boolean {
  const { bridge } = useConnectionStore.getState();
  if (!bridge) return true;
  return bridge.phase === "ready"
    && (!instanceId || bridge.instanceId === instanceId)
    && (bootGeneration === undefined || bridge.bootGeneration === undefined || bootGeneration === bridge.bootGeneration);
}
