import { useCallback, useEffect, useMemo, useState } from "react";
import { EMPTY, restore, type Layout } from "./tabs";

// Kept per window and project (sessionStorage), never for all windows: two windows may show the same project differently.
const keyOf = (projectId: string) => `bswat-tabs:${projectId}`;

/** The tabs of the middle: each project has its own, and a reload of the window finds them again. */
export function useTabs(projectId: string | null): [Layout, (how: (now: Layout) => Layout) => void] {
  const [all, setAll] = useState<Record<string, Layout>>({});
  const found = useMemo(() => (projectId ? restore(sessionStorage.getItem(keyOf(projectId))) : EMPTY), [projectId]);
  const layout = (projectId && all[projectId]) || found;
  const set = useCallback((how: (now: Layout) => Layout) => {
    if (!projectId) return;
    setAll((now) => { const before = now[projectId] ?? found, next = how(before); return next === before ? now : { ...now, [projectId]: next }; });
  }, [projectId, found]);
  useEffect(() => { if (projectId) sessionStorage.setItem(keyOf(projectId), JSON.stringify(layout)); }, [projectId, layout]);
  return [layout, set];
}
