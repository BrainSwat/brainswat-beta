// The Node.js an agent from npm needs, whichever agent it is, told by its computer in English, in words for the operator. No React.
import { T } from "./i18n";

/** What keeps an agent from working. `install`, `signIn`: that is the answer to it; `link`: where the operator gets what is missing. */
export interface Trouble { title: string; text: string; link?: string; install?: boolean; signIn?: boolean }

export const NODE_LINK = "https://nodejs.org/en/download";
/** Said by a computer whose BrainSwat gets a Node.js of its own; an older one, or a system Node.js has no build for, does not. */
const OWN = /Node\.js of its own/;

/** `here`: the agent is on this computer. */
export function nodeTrouble(said: string, here = false): Trouble | null {
  const node = /needs Node\.js (.+?)(?:; this computer has v?(\d[\d.]*\d)|, and this computer has none)/.exec(said);
  if (!node) return null;
  const wanted = node[1]!.replace(/,? or (?=\d)/g, "|").split("|").map((one) => {
    const [least = "", line] = one.split(/ or a later | or later/);
    return line ? T(`${least} 以上的 ${line}.x`, `${least} or a later ${line}.x`) : T(`${least} 以上`, `${least} or newer`);
  }).join(T("，或者 ", ", or "));
  const on = here ? T("这台电脑上", "this computer") : T("它的电脑上", "its computer");
  const has = node[2] ? T(`它需要 Node.js ${wanted}，${on}是 ${node[2]}。`, `It needs Node.js ${wanted}; ${on} has ${node[2]}. `) : T(`它需要 Node.js ${wanted}，${on}没有。`, `It needs Node.js ${wanted}, and ${on} has none. `);
  const title = node[2] ? T("Node.js 版本不对，用不了", "Not usable with its Node.js") : T("缺少 Node.js，用不了", "Not usable without Node.js");
  if (OWN.test(said)) return { title, install: true,
    text: has + T("在「电脑」里点它的「安装」，BrainSwat 会给它单独配一份，电脑上别的程序不受影响。", "Press Install beside it under Computers: BrainSwat gets it one of its own, and nothing else on the computer changes.") };
  const again = T(`再重启${here ? " BrainSwat" : "那台电脑上的 BrainSwat"}。`, `then restart BrainSwat${here ? "" : " on that computer"}.`);
  return { title, link: NODE_LINK,
    text: has + (node[2] ? T("从 nodejs.org 更新 Node.js，", "Update Node.js from nodejs.org, ") : T("从 nodejs.org 安装，", "Install it from nodejs.org, ")) + again };
}

/** Said before an installation is confirmed, when a Node.js comes along with it. */
export const nodeComesAlong = (said: string | undefined, here = false): string => (said && OWN.test(said)
  ? T(`${here ? "这台" : "那台"}电脑上没有合适的 Node.js，BrainSwat 会用自己的一份，还没有就先从 nodejs.org 下载，大约 35 MB。电脑上别的程序不受影响。`,
    `${here ? "This" : "That"} computer has no Node.js that fits, so BrainSwat uses one of its own. If it is not there yet, it is downloaded from nodejs.org first, about 35 MB. Nothing else on the computer changes.`) : "");
