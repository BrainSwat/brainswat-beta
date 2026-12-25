// DeepSeek Harness's own reasons for not working, told by its computer in English, in words for the operator. No React.
import { T } from "./i18n";
import { nodeTrouble, type Trouble } from "./nodeText";
import type { Worker } from "./types";

/** What it needs from the operator before it can go on; null for any other text. `here`: it is on this computer. */
export function dshTrouble(said: string | null | undefined, here = false): Trouble | null {
  if (said && /could not start its BrainSwat tools/.test(said)) return { title: T("规划工具没有启动", "Its planning tools did not start"),
    text: T("它的 BrainSwat 工具没有启动，所以这一轮没有运行。在它的设置里重新选「让它来规划」。", "Its BrainSwat tools did not start, so this turn was not run. Choose “Let it plan” in its settings again.") };
  // Claude Code says the same words when the provider it is pointed at refuses it, which may be another than DeepSeek.
  if (said && /no balance left/i.test(said)) return { title: T("余额不足", "No balance left"), text: !/DeepSeek/.test(said)
    ? T("它的账户没有余额了。到它的服务商那里充值，再点「继续」。", "Its account has no balance left. Top it up at its provider, then press Resume.")
    : T("DeepSeek 账户没有余额了。到 platform.deepseek.com 充值，几分钟内它会自己接着做；没有的话点「继续」。", "The DeepSeek account has no balance left. Top it up at platform.deepseek.com: it goes on by itself within a few minutes. If it does not, press Resume.") };
  if (!said || !/DeepSeek/.test(said)) return null;
  const node = nodeTrouble(said, here);
  if (node) return node;
  if (/not signed in/i.test(said)) return { title: T("没有登录", "Not signed in"),
    text: T("它没有登录 DeepSeek。在它的卡片上点「登录」，再点「继续」。", "It is not signed in to DeepSeek. Press Sign in on its card, then Resume.") };
  if (/refused the sign-in/i.test(said)) return { title: T("登录失效", "Its sign-in no longer works"),
    text: T("DeepSeek 不接受现在的登录或 API Key。在它的卡片上重新登录或换一个 Key，再点「继续」。", "DeepSeek refuses the present sign-in or API key. Sign in again or save another key from its card, then press Resume.") };
  if (/no working sandbox/i.test(said)) return { title: T("没有沙箱，不能运行命令", "No sandbox, so it runs no command"),
    text: /cannot plan/.test(said) ? T("它的电脑上没有可用的沙箱，所以它不能规划。在那台电脑上安装 bubblewrap（Linux），或者换一个 Agent 规划。", "Its computer has no working sandbox, so it cannot plan. Install bubblewrap there (Linux), or let another agent plan.")
      : T("它的电脑上没有可用的沙箱，所以它不运行任何命令。在那台电脑上安装 bubblewrap（Linux），或者在设置里把它的权限设为「完全放开」。", "Its computer has no working sandbox, so it runs no command at all. Install bubblewrap there (Linux), or set its permission to “No limits”.") };
  const refused = /rejects the model or effort set for it: ([^]+)/.exec(said);
  if (refused) return { title: T("模型或思考强度不可用", "Model or effort not accepted"),
    text: T(`它不接受现在选的模型或思考强度，在它的设置里换一个。它说：「${refused[1]!.trim()}」`, `It does not accept the model or effort that is set. Choose another in its settings. It says: “${refused[1]!.trim()}”`) };
  if (/asks for a newer DeepSeek Harness/.test(said)) return { title: T("版本太旧", "Too old"),
    text: T("DeepSeek 要求更新版本的 DeepSeek Harness。在它的电脑上更新，再接着做。", "DeepSeek asks for a newer DeepSeek Harness. Update it on its computer, then go on.") };
  return null;
}

/** What keeps this agent from working now, as its computer reports it. A missing sign-in is said by `signIn.ts`. */
export function dshNow(worker?: Worker): Trouble | null {
  if (worker?.executor_type !== "dsh" || worker.node_status !== "ONLINE") return null;
  return worker.health === "READY" ? null : dshTrouble(worker.health_detail);
}
