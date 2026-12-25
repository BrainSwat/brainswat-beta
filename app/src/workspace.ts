import { useCallback, useEffect, useRef, useState } from "react";
import { api, followEvents, q } from "./api";
import { lang } from "./i18n";
import { paced, readings } from "./paced";
import { keep } from "./same";
import { whileSeen } from "./sight";
import { report, stepOf } from "./steps";
import type { Brain, Conversation, InboxItem, MachineNode, Snapshot, StudioState } from "./types";

export interface Workspace {
  snap: Snapshot; inbox: InboxItem[]; brains: Brain[]; nodes: MachineNode[]; state: StudioState;
}

/** The conversation open in each project; null is an empty one. Coming back finds it as it was left. */
export type Opened = Record<string, string | null>;

/** An empty conversation is no place to come back to: `openOn` looks again at what is going on there. Unless something is typed in it. */
export function comeBack(opened: Opened, projectId: string, typed: boolean): Opened {
  if (opened[projectId] !== null || typed) return opened;
  const { [projectId]: _, ...others } = opened;
  return others;
}

/** Without a place kept, a project opens on what is going on there, or else on an empty conversation: that one also when the
 *  operator began to type in it before the conversations were read. */
export function openOn(opened: Opened, projectId: string, conversations: Conversation[], typed: boolean): Opened {
  if (projectId in opened) return opened;
  const going = typed ? undefined : conversations.find((c) => c.project_id === projectId && !c.read_only && (c.state === "active" || c.unread > 0));
  return { ...opened, [projectId]: going?.conversation_id ?? null };
}

const POLL_MS = 10_000; // the event stream is what makes the page live; this covers what sends no event (quota, health)
/** A step of an agent or a planner comes every second while work goes on. It changes neither the canvases nor the computers, which
 *  are half of what a reading asks for: those are read after every other event, in every round and after the operator's own clicks. */
const STEPS = ["task.progress", "brain.steps"];

/** Most of the answers is lists that no part of this page uses: neither held nor compared. */
const without = (part: object | null, unused: string) => part && Reflect.deleteProperty(part, unused);

/** `likely`: the project the window will probably show. It is read before the page knows that it exists, and then not again. */
export function useWorkspace(projectId: string | null, likely: string | null) {
  const [ws, setWs] = useState<Workspace | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [linked, setLinked] = useState(true);
  const [tick, setTick] = useState(0); // grows with every refresh: the chat reads its feed again
  const latest = useRef(0);
  const seq = useRef(0);
  const whole = useRef(readings()).current;
  const first = useRef(likely).current;
  const of = projectId ?? first;
  const wanted = useRef(of);
  wanted.current = of;

  const read = useCallback(async (step: boolean) => {
    if (wanted.current !== of) return; // asked for by something that was begun in the project before: this one's answer must not be replaced
    const turn = ++latest.current;
    const all = whole.begin(step);
    try {
      const [snap, inbox, brains, state, nodes] = await Promise.all([
        api<Snapshot>(`/api/live/snapshot${of ? `?project_id=${q(of)}` : ""}`),
        of ? api<{ items: InboxItem[] }>(`/api/live/inbox?project_id=${q(of)}`).catch(noProject) : { items: [] },
        api<{ brains: Brain[] }>("/api/live/brains"),
        all ? api<StudioState>("/api/state") : null,
        all ? api<{ nodes: MachineNode[] }>("/api/live/nodes") : null,
      ]);
      if (turn !== latest.current) return; // a newer answer is on its way
      if (all) whole.due(false);
      if (!snap.projects.some((p) => p.project_id === of)) snap.project_id = null;
      const tasks = new Map((snap.snapshot?.runs ?? []).flatMap((r) => r.tasks).map((t) => [t.task_id, t]));
      const items = inbox.items.map((i) => ({ ...i, permission: i.permission ?? tasks.get(i.task_id ?? "")?.permission }));
      seq.current = snap.snapshot?.last_event_seq ?? 0;
      without(snap, "worker_nodes"); without(snap.snapshot, "recent_events"); nodes?.nodes.forEach((node) => without(node, "recent_diagnostics"));
      setWs((old) => keep(old, { snap, inbox: items, brains: brains.brains, state: state ?? old!.state, nodes: nodes?.nodes ?? old!.nodes }));
      setError(null);
      setTick((n) => n + 1);
    } catch (err) {
      whole.due(true);
      if (turn === latest.current) setError((err as Error).message);
    } finally {
      whole.end(all);
    }
  }, [of, lang]);
  const refresh = useCallback(() => read(false), [read]);

  useEffect(() => {
    setWs((old) => (old && old.snap.project_id !== of ? null : old));
    whole.due(true);
    void refresh();
    return whileSeen(() => void refresh(), POLL_MS);
  }, [refresh, of]);

  const ready = ws !== null && ws.snap.project_id === projectId;
  useEffect(() => {
    if (!projectId || !ready) return;
    let step = true; // whether only steps were told since the last reading
    const soon = paced(() => { const only = step; step = true; return read(only); });
    const stop = followEvents(projectId, seq.current, (sent, late) => {
      const said = stepOf(sent?.data);
      if (said) report(said, late);
      if (!STEPS.includes(sent?.event ?? "")) step = false;
      if (!document.hidden) soon.ask(); // out of sight nothing is read; coming back reads everything
    }, setLinked);
    return () => { stop(); soon.stop(); };
  }, [projectId, ready, read]);

  return { ws, error, linked, refresh, tick };
}
/** The project that was shown last may be gone. */
const noProject = (err: unknown): { items: InboxItem[] } => { if ((err as { status?: number }).status !== 404) throw err; return { items: [] }; };

export { canvasOf, entityOf } from "./links";

/** Change the saved canvases. The state is read fresh, so an edit made elsewhere meanwhile is kept; one retry on a race. */
export async function editState(change: (state: StudioState) => void): Promise<void> {
  for (let attempt = 0; ; attempt += 1) {
    const { _computed, ...body } = await api<StudioState>("/api/state");
    change(body as StudioState);
    try {
      await api("/api/state", "PUT", { ...body, base_revision: _computed.revision });
      return;
    } catch (err) {
      if ((err as { status?: number }).status !== 409 || attempt) throw err;
    }
  }
}

export const saveCards = (canvasId: string, moved: Record<string, { x: number; y: number }>): Promise<void> => editState((state) => {
  for (const card of state.canvases.find((c) => c.id === canvasId)?.cards ?? []) Object.assign(card, moved[card.entity_id]);
});
