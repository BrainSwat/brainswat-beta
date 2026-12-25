// Signing in a coding agent: which one needs it, and what is said while it goes on. No React and no requests here.
import { T } from "./i18n";
import type { ExecutorConfig, InboxItem, MachineNode, Tool, Worker } from "./types";

export interface SignInNow {
  way: "page" | "terminal"; state: "starting" | "waiting" | "checking" | "done" | "opened" | "failed";
  reason: string; said: string; opened: boolean; can_reopen: boolean; link: string | null;
}
export interface SignIns {
  here: boolean; why_not: string;
  clis: Record<string, { command: string; without_browser: string; terminal_only: boolean; now: SignInNow | null; signed_in_at?: string | null }>;
}

type Words = [zh: string, en: string];
/** What each one says about itself. To add an agent: an entry here, and one in `SIGN_INS` of `ma_worker/sign_in.py`.
    `page`: what to do on the page that opens; `window` and `byHand`: what it asks in the terminal window BrainSwat opens, and
    in one the user opens; `key`: where it recognises an API key or another provider by itself. */
const ABOUT: Record<string, { page?: Words; window?: Words; byHand?: Words; ask?: Words; key?: Words }> = {
  claude_code: { ask: ["用 API Key 或 CC Switch？", "Using an API key or CC Switch?"],
    key: ["不用在这里登录。CC Switch 设好就行；自己填的话，写进 ~/.claude/settings.json 的 env。半分钟内会自动认出来。",
      "No sign-in is needed here. CC Switch sets it up; by hand, it goes into env in ~/.claude/settings.json. It is recognised within half a minute."] },
  codex: { ask: ["用 API Key 或 CC Switch？", "Using an API key or CC Switch?"],
    key: ["不用在这里登录。CC Switch 设好就行；自己填的话，写进 ~/.codex 的 auth.json 或 config.toml。半分钟内会自动认出来。",
      "No sign-in is needed here. CC Switch sets it up; by hand, it goes into auth.json or config.toml in ~/.codex. It is recognised within half a minute."] },
  agy: {},
  dsh: { page: ["在网页里点「继续」，再点「登录」，或者「添加 API Key」。", "On the page, continue, then sign in or add an API key."],
    ask: ["用 API Key？", "Using an API key?"],
    key: ["点「登录」，在打开的网页里选「添加 API Key」。已经写在 ~/.dsh/.env 里的会自动认出来。", "Press Sign in and add the key on the page that opens. One in ~/.dsh/.env is recognised by itself."] },
  opencode: { ask: ["用 API Key？", "Using an API key?"], key: ["也点「登录」，在终端窗口里选提供方，再贴上 Key。", "Press Sign in too, choose the provider in the terminal window, then paste the key."] },
  codebuddy: { window: ["第一次会问是否信任当前文件夹，那是 BrainSwat 新建的空文件夹。再选站点，在打开的网页里登录；没有让你选就输入 /login。", "The first time it asks whether to trust its folder, an empty one made by BrainSwat. Then choose a site and sign in on the page that opens; if it does not ask for a site, type /login."],
    byHand: ["在一个空文件夹里运行：它先问是否信任当前文件夹，再让你选站点。", "Run it in an empty folder: it first asks whether to trust the folder, then which site to use."],
    ask: ["用 API Key？", "Using an API key?"],
    key: ["不用在这里登录。把 CODEBUDDY_API_KEY 写进 ~/.codebuddy/settings.json 的 env，国内站再加一行 CODEBUDDY_INTERNET_ENVIRONMENT，值是 internal。半分钟内会自动认出来。",
      "No sign-in is needed here. Put CODEBUDDY_API_KEY into env in ~/.codebuddy/settings.json; for the site in China also CODEBUDDY_INTERNET_ENVIRONMENT with the value internal. It is recognised within half a minute."] },
};

/** The name a CLI signs in under. An agent that talks ACP goes by its program. */
export const cliOf = (type: string, program = ""): string => (type === "acp" ? program : type);
/** The same for an agent as it is set up on its computer, where the program may be a path. */
export const cliOfAgent = (config: ExecutorConfig | undefined): string =>
  cliOf(config?.executor_type ?? "", String((config?.command as string[] | undefined)?.[0] ?? config?.binary ?? "").split(/[\\/]/).pop()!.replace(/\.(exe|cmd)$/i, ""));

/** An agent paused, or a planner stopped, because its service did not accept the sign-in. Only the Worker's own words for
    the pause count: a project's test may well fail with "authentication failed". */
export const isRefused = (item: InboxItem): boolean => (item.kind === "brain_stalled" && item.reason === "sign_in") || item.kind === "executor_paused"
  && /authentication failed\. Check CLI login|requires CLI login\.|refused the sign-in or API key|WorkBuddy is not signed in/.test(item.paused_reason ?? "");
export const refusedText = (item: InboxItem): string | null => (isRefused(item)
  ? T("它的登录失效了。在它的卡片上重新登录，再点「继续」。", "Its sign-in no longer works. Sign in again on its card, then press Resume.") : null);

export interface Need { cli: string; tool: Tool; node: MachineNode; refused: string } // `refused`: when it was paused for that, or ""
/** Whether this agent has to be signed in before it can work, as its computer reports it. */
export function signInNeed(worker: Worker | undefined, nodes: MachineNode[], items: InboxItem[] = []): Need | null {
  const node = nodes.find((n) => n.node_id === worker?.node_id && n.node_status === "ONLINE");
  const cli = worker?.executor_type === "acp" ? cliOfAgent(node?.configured_executors.find((x) => x.agent_id === worker.agent_id)) : worker?.executor_type;
  const tool = node?.discovered_tools.find((t) => cliOf(t.executor_type, t.binary) === cli && t.available && t.login_state !== undefined);
  if (!node || !cli || !tool) return null;
  const need = { cli, tool, node };
  if (tool.login_state === "logged_out") return { ...need, refused: "" };
  const paused = items.find(isRefused);
  return paused ? { ...need, refused: paused.sort_at || "-" } : null;
}
export const signedOutText = (): string => T("没有登录，还不能干活", "Not signed in, so it cannot work yet");

export type Press = "start" | "terminal" | "link" | "reopen" | "cancel" | "close";
export interface SignInView {
  tone: "wait" | "run" | "ok" | "bad" | ""; text: string; short: string; more: string; commands: string[];
  presses: { does: Press; label: string; main?: boolean }[]; stuck: boolean; key: { ask: string; text: string } | null;
}

const WRONG: Record<string, Words> = {
  not_found: ["找不到它的程序。在「电脑」里点「重新检查」。", "Its program was not found. Use “Check again” under Computers."],
  start: ["它的登录程序没能启动。", "Its sign-in could not be started."], no_page: ["它没有给出登录页。", "It named no sign-in page."],
  network: ["连不上登录的网站。检查网络或代理，再试一次。", "The sign-in site cannot be reached. Check the network or proxy, then try again."],
  ended: ["登录没有完成。", "The sign-in was not completed."], expired: ["等了太久，已经停下。", "It took too long and was stopped."],
  terminal: ["打不开终端窗口。自己打开一个终端，执行：", "No terminal window can be opened. Open one yourself and run:"],
};

/** What is shown for one agent: `where` is the computer it is on when that is another one, `typed` the command as that
    computer names it, which has a whole path when the agent came with BrainSwat's own Node.js. */
export function signInView(cli: string, all: SignIns, where: string | null, refused = "", typed = ""): SignInView | null {
  const spec = all.clis[cli] && { ...all.clis[cli]!, ...(typed ? { command: typed } : {}) };
  if (!spec) return null;
  const about = ABOUT[cli] ?? {};
  const now = spec.now;
  const say = (words?: Words) => (words ? T(...words) : "");
  const view: SignInView = { tone: "", text: "", short: "", more: "", commands: [], presses: [], stuck: false, key: about.key && about.ask ? { ask: say(about.ask), text: say(about.key) } : null };
  const other = spec.without_browser && spec.without_browser !== all.clis[cli]!.command ? [spec.without_browser] : [];
  // Signed in again since: all that is left is to let it go on.
  if (!now && refused && Date.parse(spec.signed_in_at ?? "") > Date.parse(refused)) return { ...view, key: null, tone: "ok", short: T("已重新登录，点「继续」", "Signed in again: press Resume"), text: T("已经重新登录。点「继续」，它就接着干活。", "Signed in again. Press Resume and it goes on.") };
  if (where !== null) return { ...view, commands: [spec.command, ...other],
    text: T(`它在 ${where} 上，要到那台电脑上登录：打开终端，执行下面的命令，按提示做完。这里半分钟内会自己更新。`, `It runs on ${where}, so sign in there: open a terminal, run this command and follow it. This page notices within half a minute.`),
    more: other.length ? T("那台电脑没有浏览器时，用第二条。", "Without a browser on that computer, use the second one.") : say(about.byHand) };
  if (!all.here) return { ...view, commands: [spec.command, ...other], more: say(about.byHand), text: `${all.why_not}${T("。或者在那台电脑的终端里执行：", ". Or run this in a terminal there:")}` };
  if (!now) return { ...view, text: refused ? T("它停下来，是因为登录没有被接受。", "It stopped because its sign-in was not accepted.") : "",
    presses: [{ does: "start", label: refused ? T("重新登录", "Sign in again") : T("登录", "Sign in"), main: true }] };
  const cancel = { does: "cancel" as const, label: T("取消", "Cancel") };
  const page = say(about.page);
  switch (now.state) {
    case "starting": return { ...view, key: null, tone: "run", text: now.way === "terminal" ? T("正在打开终端窗口…", "Opening a terminal window…") : T("正在打开登录页…", "Opening the sign-in page…"), short: T("正在打开登录页…", "Opening the sign-in page…"), presses: [cancel] };
    case "waiting": {
      if (now.way === "terminal") return { ...view, key: null, tone: "run", short: T("等你在终端窗口里登录", "Waiting for you in the terminal window"), presses: [cancel],
        text: [T("在打开的终端窗口里登录。", "Sign in in the terminal window that opened."), say(about.window), T("登录好了这里会自己更新。", "This page then updates by itself.")].filter(Boolean).join(T("", " ")) };
      const shown = [now.opened ? T("登录页已在浏览器里打开，等你登录。", "The sign-in page is open in the browser, waiting for you.") : now.link ? T("点「打开登录页」去登录。", "Open the sign-in page to go on.") : T("在浏览器打开的登录页里登录。", "Sign in on the page that opened in the browser."),
        page, T("登录好了这里会自己更新。", "This page then updates by itself.")].filter(Boolean).join(T("", " "));
      return { ...view, key: null, tone: "run", text: shown, short: T("等你在浏览器里登录", "Waiting for you in the browser"), stuck: true, presses: [
        ...(now.link ? [{ does: "link" as const, label: now.opened ? T("再打开登录页", "Open the page again") : T("打开登录页", "Open the sign-in page"), main: !now.opened }]
          : now.can_reopen ? [{ does: "reopen" as const, label: T("再打开登录页", "Open the page again") }] : []), cancel] };
    }
    case "checking": return { ...view, key: null, tone: "run", text: T("登录好了，正在更新…", "Signed in; updating…"), short: T("登录好了，正在更新…", "Signed in; updating…") };
    case "done": return { ...view, key: null, tone: "ok", text: refused ? T("登录好了。点「继续」，它就接着干活。", "Signed in. Press Resume and it goes on.") : T("登录好了，登录页可以关掉。", "Signed in. The sign-in page can be closed."), short: refused ? T("登录好了，点「继续」", "Signed in: press Resume") : T("登录好了", "Signed in") };
    case "opened": return { ...view, key: null, tone: "ok", text: T("终端窗口已打开，在里面选提供方并登录。", "A terminal window is open: choose a provider there and sign in."), short: T("终端窗口已打开", "A terminal window is open"), presses: [{ does: "close", label: T("知道了", "OK") }] };
    case "failed": {
      const terminal = now.reason === "terminal";
      const quoted = now.said && !["expired", "not_found", "start", "terminal"].includes(now.reason) ? T(`它说：「${now.said}」`, `It says: “${now.said}”`) : "";
      return { ...view, tone: "bad", text: terminal && now.said ? `${now.said}${T("。", ". ")}${say(WRONG.terminal)}` : say(WRONG[now.reason] ?? WRONG.ended), short: T("登录没有完成", "Not signed in yet"), more: quoted || (terminal ? say(about.byHand) : ""),
        commands: terminal ? [spec.command] : [],
        presses: [{ does: "start", label: T("再试一次", "Try again"), main: true }, ...(terminal || spec.terminal_only || now.reason === "not_found" ? [] : [{ does: "terminal" as const, label: T("在终端里登录", "Sign in in a terminal") }]), { does: "close", label: T("知道了", "OK") }] };
    }
  }
}
