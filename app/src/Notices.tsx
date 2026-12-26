// Notifications of Windows, for the Windows application only: anywhere else there is nothing to switch.
import { api, useRead } from "./api";
import { Switch } from "./controls";
import { PHONE } from "./frame";
import { T } from "./i18n";
import { useAct } from "./ui";

const PATH = "/api/live/app/notifications";
interface Answer { notifications: { on: boolean; /** Windows itself is set to show none. */ blocked: boolean } | null }
export interface Notices { on: boolean; blocked: boolean; busy: boolean; look: () => void; turn: (on: boolean) => void }

/** Read when the page opens and when its language changes: the server notes the language, which the notifications follow. */
export function useNotices(): Notices | undefined {
  const { data, read } = useRead<Answer>(PHONE ? null : PATH);
  const { busy, act } = useAct();
  const now = data?.notifications;
  return now ? { ...now, busy, look: () => void read(), turn: (on) => void act(async () => { try { await api(PATH, "POST", { on }); } finally { await read(); } }) } : undefined;
}

export const NoticeSwitch = ({ on, blocked, busy, turn }: Notices) => <Switch label={T("Windows 通知", "Windows notifications")} on={on} busy={busy} onPick={turn}
  hint={on && blocked ? T("Windows 里关掉了通知，现在不会出现。到 Windows 设置的「系统 → 通知」里打开。", "Notifications are switched off in Windows, so none appear. Switch them on in the Windows settings under System → Notifications.")
    : T("窗口不在前面时，有事等你或一批做完会提醒。", "Tells you when something waits for you or a batch is done, while no window is in front.")} />;
