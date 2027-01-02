import { useEffect, useState } from "react";
import { useSessionDirectory } from "@/stores/sessionDirectory";

/** Search belongs to this picker, independently of the sidebar and other pickers. */
export function useSessionChoices(scope: "active" | "all", enabled = true) {
  const [filter, setFilter] = useState("");
  const [query, setQuery] = useState("");
  useEffect(() => {
    if (!filter.trim()) {
      setQuery("");
      return;
    }
    const timer = window.setTimeout(() => setQuery(filter.trim()), 150);
    return () => window.clearTimeout(timer);
  }, [filter]);
  const directory = useSessionDirectory({ scope, enabled, q: query || undefined, include_config: false });
  return { filter, setFilter, query, directory };
}
