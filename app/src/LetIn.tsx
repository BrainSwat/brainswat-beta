import { useRead } from "./api";
import { T } from "./i18n";
import { Command } from "./ui";

/** How the server was started; `instance` where the Windows application did it, which answers this computer only. */
export interface Started { instance: string | null; port: number; data_dir: string }
/** Lets the local network in. Without the port and the folder in use, another and empty BrainSwat would open. */
export const openCommand = ({ port, data_dir }: Started, address: string): string =>
  `bswat service install --port ${port} --data-dir ${/^[\w@%+=:,./~\\-]+$/.test(data_dir) ? data_dir : `"${data_dir}"`} --network-mode lan --host ${address} --public-url http://${address}:${port}`;

/** What to run so that others than this computer reach this server; `says` goes before it. */
export function LetIn({ says, application }: { says: string; application: string }) {
  const { data, error } = useRead<Started>("/api/live/app");
  if (!data) return error ? <p className="err">{error}</p> : null;
  if (data.instance) return <p className="h">{application}</p>;
  return <><p className="h">{says}{T("在运行 BrainSwat 的电脑上，填好地址运行一次：", " On the computer BrainSwat runs on, fill in the address and run this once:")}</p>
    <Command text={openCommand(data, T("<这台电脑的局域网地址>", "<this computer's address>"))} />
    <p className="h">{T("平时用 bswat serve 启动的，不要运行这条，给它加上同样的参数。以后都用新地址打开，先运行 bswat login 登录。局域网里的传输没有加密，只在信得过的网络里用。", "If you start it with bswat serve, do not run this; add the same options there. From then on, open it at that address; bswat login signs you in. The local network carries it unencrypted, so use one you trust.")}</p>
    <p className="h">{T("BrainSwat 在 WSL 里，或者不在家也要用时，装好 Tailscale，把 lan 换成 tailscale，地址换成它给的。", "With BrainSwat in WSL, or to reach it from elsewhere, install Tailscale, write tailscale instead of lan, and take the address it gives.")}</p></>;
}
