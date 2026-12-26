// One box for finding a conversation, something said in one, or a file. Ctrl K opens it.
import { Autocomplete } from "@base-ui/react/autocomplete";
import { Dialog } from "@base-ui/react/dialog";
import { useEffect, useMemo, useRef, useState } from "react";
import { FileIcon } from "./FileTree";
import { api, q } from "./api";
import { nameOf } from "./fileKind";
import { marked, wordsOf, type Found, type Said, type Sought } from "./found";
import { T, clock, shortClock } from "./i18n";
import { Icon } from "./icons";

type Row = { key: string; pick: () => void } & ({ is: "talk"; talk: Found["conversations"][number] } | { is: "said"; said: Said } | { is: "file"; path: string });
const Marked = ({ text, words }: { text: string; words: string[] }) => <>{marked(text, words).map((p, i) => (p.hit ? <mark key={i}>{p.text}</mark> : p.text))}</>;

function One({ row, words }: { row: Row; words: string[] }) {
  if (row.is === "file") { const name = nameOf(row.path), folder = row.path.slice(0, -name.length - 1); return <><FileIcon path={row.path} size={16} /><span className="grow"><Marked text={name} words={words} />{folder && <small><Marked text={folder} words={words} /></small>}</span></>; }
  const { at, archived, title } = row.is === "talk" ? row.talk : row.said;
  const put = archived && T("已归档", "Archived");
  return <><Icon name={archived ? "archive" : "chat"} /><span className="grow">{row.is === "talk" ? <Marked text={title} words={words} /> : <span className="said"><Marked text={row.said.text} words={words} /></span>}
    {row.is === "said" ? <small>{[row.said.mine ? T("你说的", "You said") : T("规划者说的", "The orchestrator said"), title, put].filter(Boolean).join(" · ")}</small> : put && <small>{put}</small>}</span><time title={clock(at)}>{shortClock(at)}</time></>;
}

export function Search({ projectId, name, onTalk, onSaid, onFile, onClose }: {
  projectId: string; name: string; onTalk: (id: string) => void; onSaid: (sought: Sought) => void; onFile: (path: string) => void; onClose: () => void;
}) {
  const [text, setText] = useState("");
  const [found, setFound] = useState<{ of: string; is: Found } | null>(null);
  const [error, setError] = useState("");
  const asked = text.trim();
  const gone = useRef(false); // to a hit: the focus does not go back to where it was
  useEffect(() => {
    if (!asked) { setFound(null); setError(""); return; }
    const stop = new AbortController();
    const soon = setTimeout(() => api<Found>(`/api/live/projects/${q(projectId)}/search`, "POST", { text: asked }, stop.signal)
      .then((is) => { setFound({ of: asked, is }); setError(""); }, (err: Error) => { if (!stop.signal.aborted) { setFound(null); setError(err.message); } }), 150);
    return () => { clearTimeout(soon); stop.abort(); };
  }, [asked, projectId]);
  const words = wordsOf(found?.of ?? "");
  const groups = useMemo(() => {
    if (!found) return [];
    const { conversations, said, files } = found.is, of = wordsOf(found.of);
    const list = [
      { value: T("对话", "Conversations"), items: conversations.map((talk): Row => ({ is: "talk", key: talk.conversation_id, talk, pick: () => onTalk(talk.conversation_id) })) },
      { value: T("说过的话", "Messages"), items: said.map((one): Row => ({ is: "said", key: `${one.message_id ?? one.seq}`, said: one, pick: () => onSaid({ hit: one, words: of }) })) },
      { value: T("文件", "Files"), items: files.map((path): Row => ({ is: "file", key: path, path, pick: () => onFile(path) })) },
    ];
    if (/[./]/.test(found.of)) list.unshift(list.pop()!); // that is how a file is called
    return list.filter((g) => g.items.length);
  }, [found]);
  const label = T(`在 ${name} 里搜索`, `Search in ${name}`);
  return <Dialog.Root open onOpenChange={(open) => { if (!open) onClose(); }}><Dialog.Portal><Dialog.Backdrop className="shade" /><Dialog.Popup className="dialog finder" aria-label={label} finalFocus={() => !gone.current}>
    <Autocomplete.Root items={groups} mode="none" inline open autoHighlight="always" value={text} itemToStringValue={(row: Row) => row.key} onValueChange={(value, { reason }) => { if (reason !== "item-press") setText(value); }}>
      <div className="findbox"><Icon name="search" /><Autocomplete.Input placeholder={label} aria-label={label} /><Dialog.Close className="ghost only" aria-label={T("关闭", "Close")}><Icon name="close" /></Dialog.Close></div>
      {groups.length > 0 && <Autocomplete.List className="findlist">{(group: { value: string; items: Row[] }) => <Autocomplete.Group key={group.value} items={group.items}><Autocomplete.GroupLabel className="grouplabel">{group.value}</Autocomplete.GroupLabel>
        <Autocomplete.Collection>{(row: Row) => <Autocomplete.Item key={row.key} value={row} className="item" onClick={() => { gone.current = true; onClose(); row.pick(); }}><One row={row} words={words} /></Autocomplete.Item>}</Autocomplete.Collection></Autocomplete.Group>}</Autocomplete.List>}
      {error ? <p className="err">{error}</p> : !asked ? <p className="h">{T("对话的标题、说过的话，和文件的名字。", "Titles of conversations, what was said in them, and names of files.")}</p>
        : found && !groups.length ? <p className="h" role="status">{T("没有找到。试试更短的词。", "Nothing found. Try a shorter word.")}</p>
          : found?.is.more && <p className="h">{T("还有更早的没有列出。多写一个词，范围会小一些。", "There are older ones. One more word narrows it down.")}</p>}
    </Autocomplete.Root></Dialog.Popup></Dialog.Portal></Dialog.Root>;
}
