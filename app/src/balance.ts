// The money left on an account that is paid by use: what an agent has where others have a quota. No React.
import { T, clock } from "./i18n";
import type { Account, Balance, Worker } from "./types";
import { isBuddy } from "./workbuddy";

/** An older reading is shown in grey and holds nothing back, as in the Broker: the account may have been topped up since. */
const OLD_MS = 15 * 60_000;
const SIGNS: Record<string, string> = { CNY: "¥", USD: "$" };

/** An amount with its currency sign. `short` leaves the cents out of a large one, where there is little room. */
export function money({ currency, amount }: { currency: string; amount: string }, short = false): string {
  const less = amount.startsWith("-");
  const [whole = "0", cents = "00"] = amount.replace("-", "").split(".");
  const said = whole.replace(/\B(?=(\d{3})+$)/g, ",") + (short && whole.length > 3 ? "" : `.${cents}`);
  const sign = SIGNS[currency];
  return `${less ? "-" : ""}${sign ?? ""}${said}${sign ? "" : ` ${currency}`}`;
}

export type BalanceTone = "good" | "low" | "empty" | "stale";
export function toneOf(balance: Balance, now = Date.now()): BalanceTone {
  if (!(now - Date.parse(balance.read_at) <= OLD_MS)) return "stale";
  return balance.state === "ok" ? "good" : balance.state;
}

/** Whether new work waits for money. Never by a guess: an old or missing reading does not count. */
export const outOfMoney = (account: Account | undefined): boolean => !!account?.balance && toneOf(account.balance) === "empty";

/** The amounts in one line, the one with the most left first; an account without any wallet has nothing. */
export const amounts = (balance: Balance): string => balance.amounts.map((one) => money(one)).join(T("、", ", ")) || "0";

export const readAt = (balance: Balance): string => T(`${clock(balance.read_at)} 读到`, `Read at ${clock(balance.read_at)}`);

export const TOP_UP = "https://platform.deepseek.com/top_up";
export const topUp = (): string => T(`到 DeepSeek 的网站充值。读到新的余额后，它会自己接着做。`, `Top it up on DeepSeek's website. It goes on by itself once the new balance is read.`);

/** DeepSeek Harness is billed by use, and so is any agent whose account reports a balance. WorkBuddy uses credits and does
    not say how many are left. */
export const paysByUse = (worker: Worker): boolean => worker.executor_type === "dsh" || !!worker.account?.balance || isBuddy(worker);
