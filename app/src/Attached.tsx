import { useState } from "react";
import type { Added } from "./attach";
import { q } from "./api";
import { size } from "./Files";
import { T } from "./i18n";
import type { MessageFile } from "./types";
import { Dialog, Icon } from "./ui";

const url = (file: MessageFile, download = false) => `/api/live/message-files/${q(file.file_id)}${download ? "?download=true" : ""}`;

/** A small picture; a click shows it large. */
function Picture({ file }: { file: MessageFile }) {
  const [large, setLarge] = useState(false);
  const [gone, setGone] = useState(false);
  if (gone) return <span className="gone"><Icon name="picture" />{T("图片不在了", "The picture is gone")}</span>;
  return <><button type="button" className="pic" title={file.name} aria-label={T(`放大 ${file.name}`, `Enlarge ${file.name}`)} onClick={() => setLarge(true)}><img src={url(file)} alt={file.name} onError={() => setGone(true)} /></button>
    {large && <Dialog wide title={file.name} onClose={() => setLarge(false)}><img className="large" src={url(file)} alt={file.name} />
      <div className="acts"><a className="btn" href={url(file, true)} download={file.name}><Icon name="get" />{T("下载", "Download")}</a></div></Dialog>}</>;
}

/** What went along with a message. */
export function Attached({ files }: { files: MessageFile[] }) {
  return <div className="added">{files.map((file) => (file.kind === "picture" ? <Picture key={file.file_id} file={file} />
    : <a key={file.file_id} className="file" href={url(file, true)} download={file.name} title={T(`下载 ${file.name}`, `Download ${file.name}`)}><Icon name="file" /><span>{file.name}</span><small>{size(file.size)}</small></a>))}</div>;
}

/** What goes along with the next message, in the box. */
export function Adding({ files, remove, frozen }: { files: Added[]; remove: (one: Added) => void; frozen: boolean }) {
  if (!files.length) return null;
  return <ul className="added" aria-label={T("这条消息带的文件", "Files of this message")}>{files.map((one) => <li key={one.key} className={one.error ? "bad" : ""}>
    {one.file?.kind === "picture" ? <Picture file={one.file} /> : <span className="file" title={one.name}><Icon name={one.error ? "warn" : "file"} /><span>{one.name}</span>
      <small role={one.error ? "alert" : "status"}>{one.error ?? (one.file ? size(one.size) : T("正在上传…", "Uploading…"))}</small></span>}
    <button type="button" className="take" disabled={frozen} onClick={() => remove(one)} title={T("去掉", "Take out")} aria-label={T(`去掉 ${one.name}`, `Take out ${one.name}`)}><Icon name="close" size={12} /></button></li>)}</ul>;
}
