// Why a coding agent could not be installed or updated, from what its installer said. No React and no requests here.
import { T } from "./i18n";
import { NODE_LINK } from "./nodeText";

export interface InstallFailure { text: string; said: string; update: boolean; link?: string }

const CAUSES: [RegExp, zh: string, en: string][] = [
  [/ENOSPC|no space left|not enough space|磁盘空间不足/i, "磁盘满了。腾出一些空间，再试一次。", "The disk is full. Free some space, then try again."],
  [/curl: \((5|6|7|16|28|35|52|55|56|60)\)|ENOTFOUND|EAI_AGAIN|ECONNREFUSED|ECONNRESET|ETIMEDOUT|ENETUNREACH|could not resolve|failed to connect|unable to connect|timed? ?out|network is unreachable|name could not be resolved|远程名称|远程服务器/i,
    "连不上下载的网站。检查网络或代理，再试一次。", "The download site cannot be reached. Check the network or proxy, then try again."],
  [/error: 403|\b403 Forbidden|E403|\(403\)/i, "下载的网站拒绝了请求（403），可能是不支持你所在的地区。", "The download site refused the request (403); it may not serve your region."],
];

/** The Node.js that BrainSwat gets for an agent did not come. */
const NO_NODE: Record<string, [zh: string, en: string]> = {
  network: ["没拿到 Node.js：连不上 nodejs.org。检查网络或代理，再试一次。", "BrainSwat could not get Node.js: nodejs.org cannot be reached. Check the network or proxy, then try again."],
  slow: ["没拿到 Node.js：下载了 10 分钟还没完，已经停下。换个快一点的网络，再试一次。", "BrainSwat could not get Node.js: the download was not done after 10 minutes and was stopped. Try again on a faster network."],
  refused: ["没拿到 Node.js：nodejs.org 拒绝了请求。过一会再试一次。", "BrainSwat could not get Node.js: nodejs.org refused the request. Try again in a while."],
  checksum: ["没拿到 Node.js：下载的文件和官网的校验值对不上，已经删掉。再试一次。", "BrainSwat could not get Node.js: the file does not match the checksum nodejs.org names, so it was deleted. Try again."],
  archive: ["没拿到 Node.js：下载的文件不对，已经删掉。再试一次。", "BrainSwat could not get Node.js: the downloaded file is not right, so it was deleted. Try again."],
  start: ["Node.js 下载好了，但在那台电脑上启动不了，可能是系统太旧。", "Node.js was downloaded but does not start on that computer, which may be too old for it."],
  disk: ["Node.js 写不进 BrainSwat 自己的文件夹。看看磁盘和杀毒软件，再试一次。", "Node.js cannot be written into BrainSwat's own folder. Check the disk and the antivirus program, then try again."],
  unsupported: ["nodejs.org 没有适合那台电脑的 Node.js。", "nodejs.org has no Node.js for that computer."],
};

/** What an installation is doing, as the computer reports it while it runs. */
export function installStep(now: Record<string, any> | null | undefined, update = false): string {
  if (now?.step === "node") return now.mb ? T(`正在获取 Node.js（${now.mb} MB）… ${now.percent}%`, `Getting Node.js (${now.mb} MB)… ${now.percent}%`) : T("正在获取 Node.js…", "Getting Node.js…");
  if (now?.step === "unpack") return T("正在解压 Node.js…", "Unpacking Node.js…");
  return update ? T("正在更新，可能要几分钟…", "Updating; this can take a few minutes…") : T("正在安装，可能要几分钟…", "Installing; this can take a few minutes…");
}

/** npm says the reason first and then where in its own code it happened, field by field: none of that helps anybody. */
const NOISE = /^npm (error|ERR!)\s*(at .+|[{}]|[a-z]\w*: ('.*'|-?\d+),?|A complete log of this run.*|If you are behind a proxy.*)?$/;

/** The end of what a program printed, without colours, empty lines and npm's traces. */
const ending = (log: string, lines = 8): string => log.replace(/\x1b\[[0-9;?]*[A-Za-z]/g, "").split(/[\r\n]+/).map((l) => l.trimEnd()).filter((l) => l.trim() && !NOISE.test(l)).slice(-lines).join("\n");

/** `summary` and `log` as the computer reported them; `command` is what was run there. */
export function installFailure(summary: string, log: string, command: string, update = false): InstallFailure {
  const [, code = "", rest = summary] = /^([a-z_]+):\s*([^]*)$/.exec(summary) ?? [];
  const said = ending(log);
  const is = (zh: string, en: string): InstallFailure => ({ text: T(zh, en), said, update });
  if (code === "installed_not_on_path") return is("装好了，但 BrainSwat 还找不到它。重启 BrainSwat。", "Installed, but BrainSwat does not find it yet. Restart BrainSwat.");
  const own = /[\\/]tools[\\/]node[\\/]npm/.test(command); // with BrainSwat's own Node.js, into its own folder
  if (code === "no_node") {
    const [, reason = "", detail = rest] = /^(\w+):\s*([^]*)$/.exec(rest) ?? [];
    const [zh, en] = /ENOSPC|no space left|not enough space/i.test(detail) ? CAUSES[0]!.slice(1) as [string, string] : NO_NODE[reason] ?? NO_NODE.archive!;
    return { text: T(`${zh}也可以自己从 nodejs.org 安装 Node.js，再重启 BrainSwat。`, `${en} Or install Node.js from nodejs.org yourself, then restart BrainSwat.`), said: detail, update, link: NODE_LINK };
  }
  const missing = code === "missing_prerequisite" && /^(\S+) not on PATH/.exec(rest)?.[1];
  if (missing === "node" || missing === "npm") return is("缺少 Node.js。从 nodejs.org 安装，再重启 BrainSwat。", "Node.js is missing. Install it from nodejs.org, then restart BrainSwat.");
  if (missing) return is(`缺少 ${missing}。先安装它，再试一次。`, `${missing} is missing. Install it first, then try again.`);
  if (/ is busy$/.test(rest)) return is("它正在干活。做完再更新。", "It is at work. Update it afterwards.");
  if (/could not verify/.test(rest)) return is("装上了，但它启动不了。", "It was installed but does not start.");
  if (/installer timed out/.test(rest) && own) return is("15 分钟还没装完，已经停下。换个快一点的网络，再试一次。", "Not done after 15 minutes, so it was stopped. Try again on a faster network.");
  if (/installer timed out/.test(rest)) return is("15 分钟还没装完，已经停下。网络太慢的话，在终端里执行同一条命令。", "Not done after 15 minutes, so it was stopped. On a slow network, run the same command in a terminal.");
  // Which part failed: the package itself, which npm gets from a site of its own.
  if (/^npm (error|ERR!)/m.test(said) && CAUSES[1]![0].test(said)) return is("连不上 npm 的下载网站。检查网络或代理，再试一次。", "npm's download site cannot be reached. Check the network or proxy, then try again.");
  // The last lines first: what an installer got over by itself is further up.
  for (const text of [`${rest}\n${said}`, log]) for (const [pattern, zh, en] of CAUSES) if (pattern.test(text)) return is(zh, en);
  const denied = /EACCES|EPERM|permission denied|access is denied|拒绝访问/i.test(`${rest}\n${log}`);
  if (denied && own) return is("写不进 BrainSwat 自己的文件夹，可能有程序正占着它，比如杀毒软件。过一会再试一次。", "BrainSwat's own folder cannot be written to. Another program may be holding it, such as an antivirus. Try again in a while.");
  if (denied) return is(`没有权限写入安装目录。在终端里用管理员权限执行：${command}`, `No permission to write there. Run this as administrator in a terminal: ${command}`);
  return update ? is("更新没有成功。", "The update failed.") : is("安装没有成功。", "The installation failed.");
}
