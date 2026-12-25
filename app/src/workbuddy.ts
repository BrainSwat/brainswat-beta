// WorkBuddy's reasons for not working, told by its computer in English, in words for the operator. No React.
import { dshNow, dshTrouble } from "./dsh";
import { T } from "./i18n";
import { nodeTrouble, type Trouble } from "./nodeText";
import type { Worker } from "./types";

/** What it needs from the operator before it can go on; null for any other text. */
export function buddyTrouble(said: string | null | undefined, here = false): Trouble | null {
  if (!said || !/WorkBuddy/.test(said)) return null;
  const node = nodeTrouble(said, here);
  if (node) return node;
  if (/not signed in/i.test(said)) return { title: T("没有登录", "Not signed in"), signIn: true,
    text: T("WorkBuddy 没有登录，或者登录已经失效。在它的卡片上点「登录」，再点「继续」。", "WorkBuddy is not signed in, or its sign-in no longer works. Press Sign in on its card, then Resume.") };
  if (/no credits left/i.test(said)) return { title: T("credits 用完了", "No credits left"),
    text: T("WorkBuddy 账户的 credits 用完了。在 WorkBuddy 的网站上查看或补充，再点「继续」。", "The WorkBuddy account has no credits left. Check or add credits on WorkBuddy's website, then press Resume.") };
  if (/desktop app is on this computer/.test(said)) return { title: T("只有桌面应用，用不了", "Only the desktop app, which is not enough"), install: true,
    text: T("那台电脑上有 WorkBuddy 桌面应用，但它自带的命令行不能接任务，要再装一个命令行。", "The WorkBuddy desktop app is on that computer, but the command line inside it cannot take tasks. Its own command line is needed too.") };
  return null;
}
/** Its Worker reads the sign-in from its files and says so in the account's `source`. */
export const isBuddy = (worker?: Worker): boolean => worker?.executor_type === "acp" && worker.account?.source === "workbuddy sign-in";

/** What an agent's own text means for the operator, whichever agent said it. */
export const trouble = (said: string | null | undefined, here = false): Trouble | null => dshTrouble(said, here) ?? buddyTrouble(said, here);

/** What keeps this agent from working now, as its computer reports it. The button for a missing sign-in comes from `signIn.ts`. */
export function troubleNow(worker?: Worker): Trouble | null {
  if (worker?.executor_type !== "acp" || worker.node_status !== "ONLINE") return dshNow(worker);
  return worker.health === "READY" ? null : buddyTrouble(worker.health_detail);
}
