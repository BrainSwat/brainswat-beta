// How an agent looks everywhere: the mark of its product, what it does, and the quota ring.
import type { CSSProperties, ReactNode } from "react";
import { amounts, money, paysByUse, readAt, toneOf } from "./balance";
import { Tip } from "./controls";
import { T, clock } from "./i18n";
import { windowName, leftOf, shortCount, tightestWindow, tokensUsed } from "./model";
import type { Balance, Entity, Run, Worker } from "./types";

const GLYPHS: Record<string, { label: string; draw: ReactNode }> = {
  claude: { label: "Claude Code", draw: <path d="M8 2.500v11M2.5 8h11M4.2 4.200l7.6 7.600M11.8 4.200l-7.6 7.6" /> },
  codex: { label: "Codex", draw: <><path d="M5.5 4.5 2.5 8l3 3.500M10.5 4.500l3 3.5-3 3.5" /><path d="M9 3.5 7 12.5" /></> },
  agy: { label: "AGY", draw: <path d="m8 2.5 5 10L8 10l-5 2.500z" /> },
  dsh: { label: "DeepSeek Harness", draw: <><path d="M2.5 5.300c1.800-1.700 3.700-1.700 5.500 0s3.700 1.700 5.500 0" /><path d="M8 8.200v5.300M5.700 11.300 8 13.600l2.300-2.300" /></> },
  opencode: { label: "OpenCode", draw: <><rect x="3" y="3" width="10" height="10" rx="2" /><rect x="6" y="6" width="4" height="4" rx=".8" fill="currentColor" stroke="none" /></> },
  workbuddy: { label: "WorkBuddy", draw: <><circle cx="5.4" cy="5" r="1.8" /><circle cx="10.6" cy="5" r="1.8" /><path d="M2.2 12.500c0-2.300 1.300-3.700 3.200-3.700 1.100 0 2 .5 2.6 1.300.6-.8 1.500-1.300 2.600-1.300 1.900 0 3.200 1.400 3.200 3.7" /></> },
  acp: { label: "ACP", draw: <><circle cx="4.5" cy="8" r="2" /><circle cx="11.5" cy="4.5" r="2" /><circle cx="11.5" cy="11.5" r="2" /><path d="m6.3 7.1 3.4-1.700M6.3 8.900l3.4 1.7" /></> },
  cursor: { label: "Cursor", draw: <path d="m3.5 3 9 4.5-4.3 1.300L6.8 13z" /> },
  aider: { label: "Aider", draw: <path d="m4 12.5 4-9 4 9M5.4 9.500h5.2" /> },
  openhands: { label: "OpenHands", draw: <><circle cx="8" cy="8" r="4.8" /><circle cx="8" cy="8" r="1.6" fill="currentColor" stroke="none" /></> },
  mock: { label: "Mock", draw: <rect x="3" y="3" width="10" height="10" rx="2" strokeDasharray="2.4 2" /> },
  custom: { label: "CLI", draw: <path d="M3.5 5 6.8 8l-3.3 3M8.2 11h4.3" /> },
};

export function productOf(entity: Entity | undefined, worker?: Worker): string {
  const type = worker?.executor_type ?? entity?.provider?.type ?? "";
  if (type === "claude_code") return "claude";
  if (type === "acp") {
    const names = `${entity?.id} ${entity?.name} ${entity?.agent_id}`;
    return /opencode/i.test(names) ? "opencode" : /workbuddy|codebuddy/i.test(names) ? "workbuddy" : /\bdsh\b|deepseek harness/i.test(names) ? "dsh" : "acp";
  }
  return GLYPHS[type] ? type : "custom";
}

/** The product's own colour and mark; its name is what a screen reader and a pointer get. `tile`: the card's mark, the size of a line. */
export function AgentMark({ entity, worker, small, tile }: { entity?: Entity; worker?: Worker; small?: boolean; tile?: boolean }) {
  const product = productOf(entity, worker);
  const { label, draw } = GLYPHS[product]!;
  return <span className={`mark ${small ? "small" : tile ? "tile" : ""}`} style={{ "--a": `var(--p-${product})` } as CSSProperties} role="img" aria-label={label} title={label}>
    <svg viewBox="0 0 16 16" aria-hidden="true">{draw}</svg></span>;
}

const ROLES = {
  plans: { draw: <><circle cx="8" cy="3.5" r="1.9" /><circle cx="3.6" cy="12.3" r="1.9" /><circle cx="12.4" cy="12.3" r="1.9" /><path d="M8 5.400v2.400M3.6 10.400V9.300A1.5 1.5 0 0 1 5.1 7.800h5.800a1.5 1.5 0 0 1 1.5 1.500v1.1" /></>, say: () => T("规划：拆任务、分活、审查", "Plans: splits the work, hands it out, reviews") },
  works: { draw: <path d="M9.8 4.100a2.9 2.9 0 0 1 3.7-1.200l-1.9 1.9.3 1.5 1.5.3 1.9-1.900M9.8 4.100a2.9 2.9 0 0 0 .1 2.600L3 13.600M13.5 2.9 11.6 4.800l1.8 1.8 1.3-1.300a2.9 2.9 0 0 1-3.9 2.800L4.7 14.200a1.2 1.2 0 0 1-1.7-1.7" />, say: () => T("执行：改代码", "Works: changes the code") },
};
export function RoleMarks({ plans }: { plans: boolean }) {
  return <span className="roles">{(plans ? ["plans", "works"] as const : ["works"] as const).map((r) => <span key={r} className={r} role="img" aria-label={ROLES[r].say()} title={ROLES[r].say()}><svg viewBox="0 0 16 16" aria-hidden="true">{ROLES[r].draw}</svg></span>)}</span>;
}

const STALE_MS = 15 * 60_000;
const tone = (left: number, stale: boolean) => (stale ? "stale" : left > 50 ? "good" : left >= 20 ? "mid" : "low");

/** What is left on an account paid by use, in the ring's place; every currency and when it was read on hover. */
function Money({ balance }: { balance: Balance }) {
  const [most] = balance.amounts;
  const said = `${T("余额", "Balance")} ${amounts(balance)}${T("，", ". ")}${readAt(balance)}`;
  return <span className={`spent money ${toneOf(balance)}`} role="img" aria-label={said} title={said}>{most ? money(most, true) : "0"}<small>{T("余额", "balance")}</small></span>;
}

/** What is left in the tightest window; every window on hover. Nothing when the account reports no number. */
export function QuotaRing({ worker }: { worker?: Worker }) {
  const account = worker?.account;
  if (account?.balance) return <Money balance={account.balance} />;
  const window = tightestWindow(account);
  if (!account || !window) return null;
  const left = leftOf(window)!;
  const seen = Date.parse(account.checked_at ?? account.observed_at ?? "");
  const stale = !(Date.now() - seen <= STALE_MS);
  const round = 2 * Math.PI * 14;
  const windows = <span className="wins"><b>{T("额度", "Quota")}</b>{(account.windows ?? []).map((w) => {
    const l = leftOf(w);
    return <span key={`${w.group ?? ""}${w.name}`}><em>{windowName(w.name)}</em>{l !== null ? <i><u style={{ width: `${l}%` }} /></i> : <i />}<em>{l === null ? "—" : `${Math.round(l)}%`}</em>{w.resets_at && Date.parse(w.resets_at) > Date.now() && <small>{T(`${clock(w.resets_at)} 重置`, `Resets ${clock(w.resets_at)}`)}</small>}</span>;
  })}{stale && !Number.isNaN(seen) && <small>{T(`${clock(new Date(seen).toISOString())} 读到的`, `Read at ${clock(new Date(seen).toISOString())}`)}</small>}</span>;
  return <Tip text={windows}><span className={`ring ${tone(left, stale)}`} tabIndex={0} role="img" aria-label={T(`额度剩 ${Math.round(left)}%`, `${Math.round(left)}% of the quota left`)}>
    <svg viewBox="0 0 32 32" aria-hidden="true"><circle cx="16" cy="16" r="14" />{left >= 0.5 && <circle className="arc" cx="16" cy="16" r="14" strokeDasharray={round} strokeDashoffset={round * (1 - left / 100)} />}</svg>
    <b>{Math.round(left)}</b>
  </span></Tip>;
}

/** The batches of the project only: a question outside a batch and an attempt that was stopped are not counted yet. */
export const spentText = (tokens: number): string => T(`它做这个项目的各批任务用了 ${tokens.toLocaleString()} token`, `It used ${tokens.toLocaleString()} tokens for this project's batches`);
/** For an agent that is paid by use and whose balance is not known: what it used. */
export function Spent({ worker, runs, brainId }: { worker?: Worker; runs: Run[]; brainId?: string }) {
  const tokens = worker && paysByUse(worker) && !worker.account?.balance ? tokensUsed(runs, worker.agent_id, brainId) : 0;
  if (!tokens) return null;
  const said = spentText(tokens);
  return <span className="spent" role="img" aria-label={said} title={said}>{shortCount(tokens)}<small>token</small></span>;
}
