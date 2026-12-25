// What the part "Tailscale" shows, worked out from the server's document. No React and no requests here.
import type { Question } from "./controls";
import { T, clock } from "./i18n";
import type { MachineNode, Tailnet, TailnetAsking, TailnetHost, TailnetPeer, TailnetRequest } from "./types";

/** `todo`: what the operator can do about it, in a line of its own. */
export interface Say { tone: "run" | "wait" | "ok" | "off"; text: string; todo?: string; command?: string; link?: { url: string; label: string } }

/** One thing at a time: what stands between this computer and working with others. `off`: only switching it on is left;
 *  `halted`: something about Tailscale that BrainSwat cannot settle. `asked`: a sign-in was started from this page. */
export type Stage = "installing" | "install" | "off" | "signin" | "signing" | "halted" | "ready";
export function stageOf({ enabled, tailscale: { state, login_url, detail }, install }: Tailnet, asked = false): Stage {
  if (install.running && install.step !== "firewall") return "installing"; // the firewall is asked about with Tailscale already there
  if (state === "not_installed") return "install";
  if (state === "userspace") return "halted"; // switching on would be refused
  if (state === "starting") return "halted"; // also before the first reading: what is missing is not known yet
  if (!enabled) return "off";
  if (state === "online") return "ready";
  if (state === "needs_login") return login_url || asked || detail === "signing_in" ? "signing" : "signin";
  return "halted";
}

/** Something goes on that the next reading may show ended. */
export const underWay = (doc: Tailnet, asked = false): boolean => doc.install.running || doc.looking || doc.tailscale.state === "starting"
  || stageOf(doc, asked) === "signing" || doc.asking?.state === "waiting" || doc.asking?.state === "pairing" || doc.hosts.some((h) => h.state === "leaving");

const DETAIL: Record<string, [string, string]> = {
  not_read: ["正在读取 Tailscale 的状态", "Reading the state of Tailscale"], signing_in: ["正在登录", "Signing in"],
  open_tailscale: ["在这台电脑上打开 Tailscale，在它里面登录。", "Open Tailscale on this computer and sign in there."],
  own_settings: ["先运行这条命令。它会给出一条完整的命令，保留你原来的设置，再运行那一条。", "Run this command first. It prints a full command that keeps your own settings; run that one next."],
  permission: ["在这台电脑上，只有管理员能登录 Tailscale。", "Only an administrator can sign in to Tailscale on this computer."],
  login_failed: ["没有登录成功，再试一次。", "The sign-in failed. Try again."], login_timeout: ["等太久了，登录已经停下。再试一次。", "The sign-in took too long and was stopped. Try again."],
  login_address: ["拿到的登录地址不是 Tailscale 的，所以没有打开。", "The sign-in address was not Tailscale's, so it was not opened."],
  service: ["Tailscale 的后台服务没有回应，重新启动 Tailscale。", "Tailscale's background service does not answer. Start Tailscale again."],
  other_user: ["这台电脑的另一个用户正在用 Tailscale。让对方先退出。", "Another user of this computer is using Tailscale. They have to quit it first."],
  unreadable: ["读不懂 Tailscale 的回答，更新 Tailscale 再看。", "Tailscale's answer could not be read. Update Tailscale, then look here."],
};
/** More about the state, for the server's code; a sentence it sends already in words is taken as it is. */
export function detailText(detail: string): string {
  if (DETAIL[detail]) return T(...DETAIL[detail]!);
  return /^[a-z_]+$/.test(detail) ? T("Tailscale 现在用不了，重新启动它再看。", "Tailscale cannot be used now. Start it again, then look here.") : detail;
}

export function haltText({ tailscale: { state, detail, command } }: Tailnet): Say {
  const run = command ?? undefined;
  switch (state) {
    case "stopped": return { tone: "wait", text: T("Tailscale 没有打开。", "Tailscale is not running."), command: run,
      todo: run ? T("在这台电脑上运行：", "Run this on this computer:") : T("在这台电脑上打开 Tailscale，点「连接」。", "Open Tailscale on this computer and connect.") };
    case "starting": return { tone: "run", text: detailText(detail) || T("Tailscale 正在启动", "Tailscale is starting") };
    case "offline": return { tone: "wait", text: T("Tailscale 没有连上网。", "Tailscale has no connection."), command: run, todo: T("看看这台电脑的网络。连上后会自动继续。", "Check this computer's network. It goes on by itself once connected.") };
    case "needs_approval": return { tone: "wait", text: T("这台电脑还没有被批准进入你的 Tailscale 网络。", "This computer is not approved in your Tailscale network yet."),
      todo: T("在 Tailscale 的管理页批准它，这里会自动继续。", "Approve it on Tailscale's admin page; it goes on here by itself."), link: { url: "https://login.tailscale.com/admin/machines", label: T("打开管理页", "Open the admin page") } };
    case "userspace": return { tone: "wait", text: T("这台电脑上的 Tailscale 用的是 userspace 网络，在这种方式下分不清连接来自哪台电脑，所以不能启用。", "Tailscale on this computer uses userspace networking. That hides which computer a connection comes from, so this cannot be switched on."),
      todo: T("去掉 tailscaled 的 --tun=userspace-networking，再重新启动它。", "Remove --tun=userspace-networking from tailscaled and start it again.") };
    default: return { tone: "wait", text: T("读不到 Tailscale 的状态。", "The state of Tailscale cannot be read."), todo: detailText(detail) || T("重新启动 Tailscale，再看一次。", "Start Tailscale again, then look here."), command: run };
  }
}

export const megabytes = (bytes: number): string => `${Math.round(bytes / 1048576)} MB`;
const JOB: Record<string, [string, string]> = {
  download: ["正在下载 Tailscale", "Downloading Tailscale"], check: ["正在核对下载的文件", "Checking the download"],
  install: ["正在安装", "Installing"], firewall: ["等你在 Windows 的窗口里同意", "Waiting for your consent in the window of Windows"],
};
/** The step under way. The question of Windows names its command processor, not Tailscale, and may only blink in the taskbar. */
export function jobText({ step, percent, download_bytes }: Tailnet["install"]): Say {
  const how = step !== "download" ? "" : [percent != null && `${percent}%`, download_bytes > 0 && T(`共 ${megabytes(download_bytes)}`, `of ${megabytes(download_bytes)}`)].filter(Boolean).join(T("，", " "));
  return { tone: "run", text: T(...(JOB[step ?? ""] ?? JOB.check!)) + (how && ` ${how}`),
    todo: step === "install" || step === "firewall" ? T("Windows 会问是否允许「Windows 命令处理程序」，点「是」。没看到就看任务栏。", "Windows asks whether to allow “Windows Command Processor”: choose Yes. If you do not see it, look at the taskbar.") : undefined };
}
const FAILED: Record<string, [string, string]> = {
  declined: ["Windows 没有得到你的同意，什么都没有改动。", "Windows was not given your consent, so nothing was changed."],
  download_failed: ["没有下载下来。看看这台电脑的网络，再试一次。", "The download failed. Check this computer's network, then try again."],
  bad_checksum: ["下载的文件不完整，没有安装。再试一次。", "The downloaded file is damaged, so it was not installed. Try again."],
  bad_signature: ["下载的文件没有 Tailscale 的有效签名，所以没有安装。", "The downloaded file has no valid signature of Tailscale, so it was not installed."],
  disk_full: ["磁盘空间不够，安装需要 1 GB。", "There is not enough disk space; 1 GB is needed."],
  unsupported: ["这台电脑不能从这里安装 Tailscale。", "Tailscale cannot be installed on this computer from here."],
};
/** Why the last install, or the last question about the firewall, came to nothing; "" when it did not, or the operator ended it. */
export function jobFailed({ running, reason, message }: Tailnet["install"], firewall = false): string {
  if (running || !reason || reason === "cancelled") return "";
  if (firewall && reason !== "declined" && reason !== "failed") return ""; // left over from a download, before Tailscale came another way
  const why = FAILED[reason];
  if (why) return T(...why);
  return (firewall ? T("没有成功，再试一次。", "That did not work. Try again.") : T("没有装好，再试一次。", "It was not installed. Try again.")) + (message ? ` ${message}` : "");
}

/** Signed in and on: whether other computers can join this one; null when they can. */
export function entranceText({ entrance, install }: Tailnet): (Say & { allow?: boolean }) | null {
  if (entrance.state === "on") return null;
  if (entrance.firewall === "missing" || entrance.reason === "firewall") {
    if (install.running) return jobText(install);
    return { tone: "wait", allow: true, text: T("这台电脑可以加入别的电脑，但别的电脑还不能加入它：Windows 防火墙没有放行。", "This computer can join others, but others cannot join it yet: the Windows firewall keeps them out."),
      todo: jobFailed(install, true) || T("Windows 会问一次管理员权限。", "Windows asks for administrator rights once.") };
  }
  if (entrance.state === "error") return { tone: "wait", text: T("这台电脑可以加入别的电脑，但别的电脑现在不能加入它。", "This computer can join others, but others cannot join it now."),
    todo: entrance.reason === "ports_taken" ? T("要用的端口（47610 到 47613）被别的程序占着。关掉那个程序，这里会自动继续。", "Another program uses the ports it needs (47610 to 47613). Close that program; it goes on here by itself.") : T("重新启动 BrainSwat 再看。", "Start BrainSwat again, then look here.") };
  return { tone: "run", text: T("正在准备，好让别的电脑能加入这台", "Getting ready for other computers to join this one") };
}

const PHONES = ["ios", "android", "tvos"]; // BrainSwat does not run there
/** The other computers of the same account: those to join, those without BrainSwat, those that are off. One this computer works
 *  for already is in the list above, also when it does not answer; one that works for this computer can still be joined, which is the other
 *  direction. Before the first look nothing is known about BrainSwat on any of them. */
export function peerGroups({ peers, peers_at, hosts }: Pick<Tailnet, "peers" | "peers_at" | "hosts">): { ready: TailnetPeer[]; without: TailnetPeer[]; off: TailnetPeer[] } {
  const kept = hosts.filter((h) => h.state !== "removed");
  const joined = new Set(kept.map((h) => h.instance_id)), names = new Set(kept.map((h) => h.name));
  const others = peers.filter((p) => p.same_user && !PHONES.includes(p.os.toLowerCase()) && p.relation !== "host" && p.relation !== "both" && !joined.has(p.brainswat?.instance_id ?? ""));
  const rest = others.filter((p) => p.relation !== "helper" && !names.has(p.name)); // nothing to press on these, so none is listed twice
  return { ready: others.filter((p) => p.online && p.brainswat), without: peers_at ? rest.filter((p) => p.online && !p.brainswat) : [], off: rest.filter((p) => !p.online) };
}

/** What the list of them is for: which way joining works, or what is missing before there is one to join. */
export function peersHint(doc: Tailnet): string {
  const { ready, without, off } = peerGroups(doc);
  const there = T("在那台电脑上打开 BrainSwat，在「连接」里启用 Tailscale，登录同一个账号，它就会出现在这里。", "Open BrainSwat on that computer, switch on Tailscale under Connections there and sign in to the same account; then it can be joined here.");
  if (ready.length) return T("点「加入」，这台电脑就去帮它干活。想让它来帮这台，到它上面点「加入」。", "Press Join and this computer works for that one. To have it work for this one, press Join over there.");
  if (!doc.peers_at) return T("正在找…", "Looking…");
  if (doc.hosts.some((h) => h.state !== "removed")) return T("这台电脑没有别的可以加入了。想让哪台来帮它，到那台上面点「加入」。", "There is no other one to join. To have one of them work for this computer, press Join over there.");
  if (without.length || off.length) return T("现在没有可以加入的。", "There is none to join now. ") + there;
  return T("还没有找到别的电脑。", "No other computer was found. ") + there;
}

const until = (seconds: number): string => clock(new Date(seconds * 1000).toISOString());
/** `ended`: nothing more happens until it is asked again or put away. */
export function askingText({ name, state, code, reason, expires_at }: TailnetAsking): Say & { code?: string; ended?: boolean } {
  if (state === "waiting" && code) return { tone: "run", code, text: T(`在 ${name} 上核对同一个数字，然后点「同意」`, `On ${name}, check that the number is the same, then press Approve`), todo: T(`${until(expires_at)} 前有效。`, `Valid until ${until(expires_at)}.`) };
  if (state === "waiting") return { tone: "run", text: T(`正在联系 ${name}`, `Contacting ${name}`) };
  if (state === "pairing") return { tone: "run", text: T(`${name} 同意了，正在连接`, `${name} approved; connecting`) };
  const end = (text: string): Say & { ended: boolean } => ({ tone: "wait", ended: true, text });
  if (state === "denied") return end(T(`${name} 拒绝了。`, `${name} refused.`));
  if (state === "expired") return end(T(`${name} 一直没有同意，这次请求过期了。`, `Nobody approved on ${name} in time.`));
  switch (reason) {
    case "no_answer": return end(T(`${name} 没有回应。看看它上面的 BrainSwat 有没有打开、有没有启用 Tailscale。`, `${name} does not answer. Check that BrainSwat runs there and that Tailscale is switched on in it.`));
    case "already_joined": return end(T(`这台电脑已经在帮 ${name} 干活了。`, `This computer already works for ${name}.`));
    case "same_computer": return end(T(`${name} 就是这台电脑。`, `${name} is this computer.`));
    case "other_user": return end(T(`${name} 用的不是同一个 Tailscale 账号。`, `${name} does not use the same Tailscale account.`));
    case "refused": case "too_many": case "already_asking": return end(T(`${name} 现在不接受请求，过几分钟再试。`, `${name} takes no request now. Try again in a few minutes.`));
    case "pairing_failed": return end(T(`${name} 同意了，但没有连上。`, `${name} approved, but the connection failed.`));
    default: return end(T(`和 ${name} 没有谈成。两台电脑的 BrainSwat 都更新到最新，再试一次。`, `That did not work with ${name}. Update BrainSwat on both computers, then try again.`));
  }
}

const AWAY: Record<string, [string, string]> = {
  tailscale_off: ["这台电脑的 Tailscale 没有连上。", "Tailscale is not connected on this computer."], offline: ["它关机了，或者没有联网。", "It is off or has no network."],
  gone: ["它已经不在你的 Tailscale 里。", "It is no longer in your Tailscale network."], other_user: ["它换了一个 Tailscale 账号。", "It now uses another Tailscale account."],
  no_answer: ["它上面的 BrainSwat 没有打开。", "BrainSwat does not run there."],
};
/** How this computer stands with one it works for. */
export function hostText({ state, since, reason, tasks }: TailnetHost): Say {
  const why = AWAY[reason ?? ""] && T(...AWAY[reason!]!);
  const again = T("离开，再重新加入。", "Leave, then join again.");
  switch (state) {
    case "connected": return { tone: "ok", text: T("已连接", "Connected") };
    case "connecting": return { tone: "run", text: T("正在连接", "Connecting") };
    case "unreachable": return { tone: "wait", text: T(`连不上（${clock(since)} 起，会自动重连）`, `Out of reach since ${clock(since)}; it reconnects by itself`), todo: why };
    case "removed": return { tone: "off", text: T("对方已移除这台电脑", "It has removed this computer") };
    case "leaving": return { tone: "run", text: T("正在离开", "Leaving"), todo: tasks.length ? T("手上的做完就离开。", "It leaves once the work in hand is done.") : why && T("等它连上，告诉它一声就离开。", "It leaves once that computer can be told.") };
    default: return { tone: "wait", text: T("停下了", "Stopped"), todo: reason === "refused" ? T("它不再接受这台电脑。", "It no longer accepts this computer. ") + again
      : reason === "credentials" ? T("保存的配对读不出来。", "The saved pairing cannot be read. ") + again : T("重新启动 BrainSwat 再看；不行就", "Start BrainSwat again. If that does not help: ") + again };
  }
}
export const versionText = (host: TailnetHost): string => (host.version_differs && host.state !== "removed"
  ? T(`它的 BrainSwat 是 ${host.version}，和这台不一样。更新旧的那台。`, `Its BrainSwat is ${host.version}, not the version here. Update the older one.`) : "");

/** One that works for this computer, by the list of computers; null while that list does not know it. */
export function helperText(node: MachineNode | undefined): Say | null {
  if (!node) return null;
  if (node.node_status === "ONLINE") return { tone: "ok", text: T("在线", "Online") };
  const seen = node.last_seen_at ? until(node.last_seen_at) : "";
  return { tone: "off", text: T("离线", "Offline") + (seen && T(`，上次在线 ${seen}`, `, last seen ${seen}`)) };
}

/** While it is off or Tailscale is not there: the pairings are kept. */
export function pausedText({ hosts, helpers }: Pick<Tailnet, "hosts" | "helpers">): string {
  const names = [...new Set([...hosts.filter((h) => h.state !== "removed"), ...helpers].map((x) => x.name))];
  return names.length ? T(`和 ${names.join("、")} 的配对还在，先停着。`, `The pairing with ${names.join(", ")} is kept and paused.`) : "";
}

/* What is asked before something is done. */
export const joinQuestion = (name: string): Question => ({ title: T(`加入 ${name}？`, `Join ${name}?`), act: T("加入", "Join"),
  text: T(`这台电脑会替 ${name} 干活：${name} 能在这台电脑上运行命令，也能用这里的 Agent 和额度。\n只加入你自己的电脑。`, `This computer will work for ${name}: ${name} can run commands on this computer and use the agents here and their quota.\nJoin only your own computers.`) });
export const leaveQuestion = ({ name, tasks, state }: TailnetHost): Question => ({ title: T(`不再帮 ${name}？`, `Stop working for ${name}?`), act: T("离开", "Leave"), danger: true,
  text: (state === "leaving" ? T("现在就离开，不等手上的做完。", "It leaves now, without waiting for the work in hand.")
    : tasks.length ? T(`手上的 ${tasks.length} 个任务做完就离开，不再接新的。`, `It finishes the ${tasks.length === 1 ? "task" : `${tasks.length} tasks`} in hand, takes no more and leaves.`) : T("这台电脑不再替它干活。", "This computer no longer works for it."))
    + T("要再帮它，得重新加入。", " To help it again, join it again.") });
export function offQuestion({ hosts }: Pick<Tailnet, "hosts">): Question {
  const n = hosts.reduce((sum, h) => sum + h.tasks.length, 0);
  return { title: T("停用？", "Switch it off?"), act: T("停用", "Switch off"), danger: n > 0,
    text: T("配对都保留，先停着：这台电脑不替别的电脑干活，别的电脑也不替它干活。再启用就接着用。Tailscale 本身不受影响。", "Every pairing is kept and paused: this computer works for no other, and no other works for it. Switched on again, they go on. Tailscale itself is not touched.")
      + (n ? T(`\n正在替别的电脑做的 ${n} 个任务会中断。`, `\n${n === 1 ? "The task" : `The ${n} tasks`} under way for other computers will be cut off.`) : "") };
}

/** What approving means, for the inbox and the part itself. The one that asks works for this computer, never the other way round. */
export const requestText = ({ name }: Pick<TailnetRequest, "name">): string => T(`${name} 想来帮这台电脑干活`, `${name} wants to work for this computer`);
export const requestMeans = (): string => T("同意后，这里的任务可以交给它做，项目的代码会发到它上面。这台电脑不会因此替它干活。", "Once approved, tasks from here can run there and the project's code is sent to it. This computer does not work for it.");
