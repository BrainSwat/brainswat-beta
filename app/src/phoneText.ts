// The words about phones that depend on how things stand.
import { T } from "./i18n";
import { jobFailed, jobText, type Say } from "./tailnetText";
import type { Question } from "./controls";
import type { Tailnet } from "./types";

/** What stands between a phone and this computer; null when nothing does. */
export function phonesText({ phones: { enabled, entrance }, tailscale: { state }, install }: Pick<Tailnet, "phones" | "tailscale" | "install">): (Say & { allow?: boolean }) | null {
  if (state === "userspace") return { tone: "wait", text: T("这台电脑上的 Tailscale 用的是 userspace 网络，不能这样用。原因见上面的「Tailscale」。", "Tailscale on this computer uses userspace networking, which this cannot use. See “Tailscale” above.") };
  if (state !== "online" && state !== "offline") return { tone: "wait", text: T("这台电脑的 Tailscale 还没有连上。", "Tailscale on this computer is not connected yet."), todo: T("先在上面的「Tailscale」里装好、登录。", "Install it and sign in under “Tailscale” above first.") };
  if (!enabled || entrance.state === "on") return null;
  if (entrance.reason === "firewall") {
    if (install.running) return jobText(install);
    return { tone: "wait", allow: true, text: T("手机还连不上：Windows 防火墙没有放行。", "Phones cannot connect yet: the Windows firewall keeps them out."),
      todo: jobFailed(install, true) || T("Windows 会问一次管理员权限。", "Windows asks for administrator rights once.") };
  }
  if (entrance.state === "error") return { tone: "wait", text: T("手机现在连不上。", "Phones cannot connect now."), todo: entrance.reason === "ports_taken"
    ? T("要用的端口（47620 到 47623）被别的程序占着。关掉那个程序，这里会自动继续。", "Another program uses the ports it needs (47620 to 47623). Close that program; it goes on here by itself.") : T("重新启动 BrainSwat 再看。", "Start BrainSwat again, then look here.") };
  if (state === "offline") return { tone: "wait", text: T("这台电脑的 Tailscale 没有连上网，手机现在连不上。", "Tailscale on this computer has no connection, so phones cannot reach it now.") };
  return { tone: "run", text: T("正在准备，好让手机能连上", "Getting ready for phones to connect") };
}

export const removeQuestion = (name: string): Question => ({ title: T(`移除 ${name}？`, `Remove ${name}?`), act: T("移除", "Remove"), danger: true,
  text: T("它马上就不能再用。要再用，得重新扫码。", "It stops working at once. To use it again, it has to scan a new code.") });

/** Where the page on a phone leaves something out that only the computer does. */
export const onTheComputer = (): string => T("这个要在电脑上做。", "This is done on the computer.");
