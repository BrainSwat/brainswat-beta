import { AlertDialog } from "@base-ui/react/alert-dialog";
import { Menu } from "./controls";
import { T } from "./i18n";
import { Icon } from "./icons";
import type { Ways } from "./Side";

/** The project of this window is open in another one. Nothing is given out here until it is decided which of them it is. */
export function Taken({ name, ways, take }: { name: string; ways: Ways; take: () => void }) {
  const free = ways.projects.filter((p) => p.id !== ways.here && !p.open);
  return <AlertDialog.Root open><AlertDialog.Portal><AlertDialog.Backdrop className="shade" forceRender /><AlertDialog.Popup className="dialog ask-first">
    <AlertDialog.Title>{T(`「${name}」已经开在另一个窗口`, `“${name}” is open in another window`)}</AlertDialog.Title>
    <AlertDialog.Description render={<div />}>{T("一个项目只用一个窗口，免得在两处同时派活。", "A project has one window, so that work is not given out in two places at once.")}</AlertDialog.Description>
    <footer>{free.length > 0 && <Menu trigger={<button type="button">{T("换一个项目", "Another project")}<Icon name="down" size={14} /></button>} entries={free.map((p) => ({ id: p.id, label: p.name, icon: <Icon name="folder" />, onPick: () => ways.choose(p.id) }))} />}
      <button type="button" className="pri" onClick={take}>{T("在这里用", "Use it here")}</button></footer>
  </AlertDialog.Popup></AlertDialog.Portal></AlertDialog.Root>;
}
