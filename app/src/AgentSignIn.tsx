// The sign-in of a coding agent, wherever one is shown as not signed in: a button, how it is getting on, what to do.
import { useEffect, useRef, useSyncExternalStore, type ReactNode } from "react";
import { api, q } from "./api";
import { PHONE } from "./frame";
import { T } from "./i18n";
import { cliOf, signInView, type Press, type SignIns } from "./signIn";
import type { MachineNode } from "./types";
import { Command, useAct } from "./ui";

/* One state for all places that show it. It is asked for again only while a sign-in is under way. */
let known: SignIns | null = null;
let timer: ReturnType<typeof setTimeout> | undefined;
const shown = new Set<() => void>();
async function read(): Promise<void> {
  const next = await api<SignIns>("/api/live/sign-in").catch(() => null);
  if (next) known = next;
  shown.forEach((tell) => tell());
  clearTimeout(timer);
  const going = Object.values(known?.clis ?? {}).some((c) => c.now && ["starting", "waiting", "checking", "done"].includes(c.now.state));
  if (shown.size && (going || !next)) timer = setTimeout(() => void read(), 1000);
}
const listen = (tell: () => void) => {
  shown.add(tell);
  if (shown.size === 1) void read();
  return () => { shown.delete(tell); if (!shown.size) clearTimeout(timer); };
};

/** `inList`: the agent's own line in a list of them, with the button that starts it at its end. `onCard`: only the state
    and the buttons, there is no room for more; `onMore` opens the place that says the rest. `told`: why it is asked for
    stands above it already. */
export const AgentSignIn = (props: Parameters<typeof SigningIn>[0]) => (PHONE ? <p className="h">{T("登录要在电脑上做。", "Signing in is done on the computer.")}</p> : <SigningIn {...props} />);
function SigningIn({ cli, node, refused, refresh, inList, onCard, onMore, told }: {
  cli: string; node: MachineNode; refused?: string; refresh: () => Promise<void>; inList?: { label: ReactNode; more?: ReactNode }; onCard?: boolean; onMore?: () => void; told?: boolean;
}) {
  const all = useSyncExternalStore(listen, () => known);
  const { busy, act } = useAct();
  const state = all?.clis[cli]?.now?.state;
  const was = useRef(state);
  useEffect(() => {
    if (state === "done" && was.current !== "done") void refresh();
    was.current = state;
  }, [state]);
  const view = all && signInView(cli, all, node.is_embedded ? null : node.node_id, refused, node.discovered_tools.find((t) => cliOf(t.executor_type, t.binary) === cli)?.login_command);
  const line = (end?: ReactNode) => inList && <div className="t tool"><div>{inList.label}</div>{inList.more}{end}</div>;
  if (!view) return line() ?? null;
  const press = (does: Press) => void act(async () => {
    const url = `/api/live/sign-in/${q(cli)}`;
    try {
      if (does === "start" || does === "terminal") await api(url, "POST", { way: does === "terminal" ? "terminal" : "page", again: Boolean(refused) });
      else await api(`${url}/${does === "reopen" ? "page" : "cancel"}`, "POST");
    } finally { await read(); }
  });
  const buttons = (most?: number) => view.presses.filter((p) => !onCard || p.does !== "close").slice(0, most).map((p) => p.does === "link"
    ? <a key={p.does} className={`btn ${p.main ? "pri" : ""}`} href={all.clis[cli]!.now!.link!} target="_blank" rel="noreferrer">{p.label}</a>
    : <button key={p.does} type="button" className={p.main && !inList && !onCard ? "pri" : p.does === "cancel" || p.does === "close" ? "ghost" : ""} disabled={busy} onClick={() => press(p.does)}>{p.label}</button>);
  if (onCard) return <div className="signin">
    {view.short && <div className={`st ${view.tone}`}><i /><span>{view.short}</span></div>}
    <div className="acts">{view.commands.length ? <button type="button" onClick={onMore}>{T("怎么登录", "How to sign in")}</button> : buttons(2)}</div></div>;
  const idle = !view.tone && !view.commands.length; // nothing to report yet: the button stands in the line itself
  const block = <div className="signin" role="group" aria-label={T("登录", "Sign in")}>
    {view.text && !(told && idle) && (view.tone ? <div className={`st ${view.tone}`} role="status"><i /><span>{view.text}</span></div> : <p className="h">{view.text}</p>)}
    {view.commands.map((c) => <Command key={c} text={c} />)}
    {view.more && <p className="h">{view.more}</p>}
    {view.presses.length > 0 && !(inList && idle) && <div className="acts">{buttons()}</div>}
    {view.stuck && <p className="h">{T("登录页打不开，或者没有反应？", "Does the page not open, or nothing happens? ")}<button type="button" className="link" disabled={busy} onClick={() => press("terminal")}>{T("在终端里登录", "Sign in in a terminal")}</button></p>}
    {view.key && <details><summary>{view.key.ask}</summary><p className="h">{view.key.text}</p></details>}
  </div>;
  if (!inList) return block;
  // On another computer every agent needs the same few lines: folded, so that a list stays a list.
  if (view.commands.length && !view.tone) return <>{line()}<div className="signin"><details><summary>{T("怎么登录", "How to sign in")}</summary>{block}</details></div></>;
  return <>{line(idle && buttons())}{block}</>;
}
