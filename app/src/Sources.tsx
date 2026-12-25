import { useEffect, useState } from "react";
import type { Desk } from "./Actions";
import { api, q, useRead } from "./api";
import { Connections } from "./Connect";
import { T, lang } from "./i18n";
import { blockedThere, goesTo, placeOf, whyThere } from "./placeText";
import type { Project, PullRequestSettings, Source, Sources as Answer } from "./types";
import { Icon, useAct, useSay } from "./ui";

const urlOf = (projectId: string) => `/api/live/projects/${q(projectId)}/sources`;

/** What delivery does was changed on a card: whoever shows it reads it again. */
export const deliverySettings = new EventTarget();

/** The places a project's code comes from when there are several; [] for one place, null while that is not known. */
export function usePlaces(projectId: string | null): Source[] | null {
  const [seen, setSeen] = useState<{ projectId: string; places: Source[] } | null>(null);
  useEffect(() => {
    if (!projectId) return;
    let here = true;
    let again: ReturnType<typeof setTimeout> | undefined;
    const read = () => void api<Answer>(urlOf(projectId)).then((a) => { if (here) setSeen({ projectId, places: a.several ? a.sources : [] }); },
      () => { if (here) { setSeen((now) => (now?.projectId === projectId ? now : { projectId, places: [] })); clearTimeout(again); again = setTimeout(read, 5000); } });
    read();
    deliverySettings.addEventListener("change", read);
    return () => { here = false; clearTimeout(again); deliverySettings.removeEventListener("change", read); };
  }, [projectId, lang]);
  return seen && seen.projectId === projectId ? seen.places : null;
}

/** Where the code is, for a project without a folder of its own on record. */
export function PlaceLines({ projectId, shown }: { projectId: string; shown?: string }) {
  const { data } = useRead<Answer>(urlOf(projectId));
  if (!data?.several) return <>{shown || (data?.sources[0] && placeOf(data.sources[0])) || "—"}</>;
  return <ul className="lines">{data.sources.map((s) => <li key={s.source_id}><b>{s.folder}</b> {placeOf(s)}</li>)}</ul>;
}

/** What a delivery does with the finished work of this project. */
export function DeliveredHow({ projectId }: { projectId: string }) {
  const { data } = useRead<Answer>(urlOf(projectId));
  if (!data) return <>—</>;
  const [one] = data.sources;
  const pr = one?.pull_request?.github_pr;
  return <>{data.several || !one ? T("各自的来源，由你点一下才会送出。去处见「设置」", "Each place it came from, only when you say so. Settings say where")
    : !one.delivery.kind ? goesTo(one.delivery) : one.delivery.reason_code === "pr_off" ? whyThere(one.delivery) : one.delivery.kind === "pull_request" && pr?.enabled && pr.auto
      ? T(`${goesTo(one.delivery)}。一批任务做完就自动开`, `${goesTo(one.delivery)}. Opened by itself when a batch is finished`)
      : T(`${goesTo(one.delivery, one.node_id)}。由你点一下才开始`, `${goesTo(one.delivery, one.node_id)}. Only when you say so`)}</>;
}

const REPOSITORY = /^(?:[A-Za-z0-9-]+\/(?!\.{1,2}$|\.git$)[A-Za-z0-9_.-]+)?$/;

/** Who opens the pull requests, or what is missing for that. */
function Login({ credential, host, onConnect }: { credential: PullRequestSettings["credential"]; host: string | null; onConnect: () => void }) {
  const login = credential?.login;
  if (credential?.set) return <p className="h">{credential.source === "integration" ? T(`用 GitHub 登录 ${login?.account ?? ""} 来开。`, `Opened with the GitHub login ${login?.account ?? ""}.`)
    : credential.source === "github_pr" ? T("用旧版界面里填的令牌位置来开。", "Opened with the token location given in the classic view.") : T(`用为 ${host} 保存的访问令牌来开。`, `Opened with the access token saved for ${host}.`)}</p>;
  return <div className="st wait"><i /><span>{login?.state === "needs_reconnect" ? T("GitHub 登录过期了，要重新连接才能开 PR。", "The GitHub login has expired. Connect it again to open pull requests.")
    : T(`还没有连接 ${host === "github.com" || !host ? "GitHub" : host}，开不了 PR。`, `${host === "github.com" || !host ? "GitHub" : host} is not connected, so no pull request can be opened.`)} <button type="button" className="link" onClick={onConnect}>{T("去连接", "Connect it")}</button></span></div>;
}

/** The settings as they are sent: never a token, and a repository only where it is a choice. */
export const settingsBody = (pr: PullRequestSettings, enabled: boolean, auto: boolean, repository: string) =>
  ({ enabled, auto, ...(pr.target.from_upstream ? {} : { repository: repository.trim() }) });

function PullRequests({ source, pr, several, url, onSaved }: { source: Source; pr: PullRequestSettings; several: boolean; url: string; onSaved: () => Promise<unknown> }) {
  const now = pr.github_pr;
  const [enabled, setEnabled] = useState(now.enabled);
  const [auto, setAuto] = useState(now.auto);
  const [repository, setRepository] = useState(now.repository);
  useEffect(() => { setEnabled(now.enabled); setAuto(now.auto); setRepository(now.repository); }, [now.enabled, now.auto, now.repository]);
  const [links, setLinks] = useState(false);
  const { busy, act } = useAct();
  const say = useSay();
  const { target } = pr;
  // A source that is a Git address has its repository in it: elsewhere than on GitHub there is nothing to set.
  if (target.from_upstream && !target.available) return <p className="h">{target.host ? T(`它在 ${target.host} 上，不能开 PR。`, `It is on ${target.host}, where no pull request can be opened.`) : T("它不在 GitHub 上，不能开 PR。", "It is not on GitHub, so no pull request can be opened.")}</p>;
  const wrong = !target.from_upstream && !REPOSITORY.test(repository.trim());
  const changed = enabled !== now.enabled || auto !== now.auto || repository.trim() !== now.repository;
  const base = target.base ?? "main";
  const lands = !several && source.delivery.kind !== "pull_request"; // Deliver does something else here; a pull request comes on top
  return <><form onSubmit={(e) => { e.preventDefault(); if (!wrong) void act(async () => {
    await api(`${url}/${q(source.source_id)}/github-pr`, "PUT", settingsBody(pr, enabled, auto, repository));
    await onSaved();
    deliverySettings.dispatchEvent(new Event("change"));
    say(T("已保存", "Saved"));
  }); }}>
    <label className="o"><input type="checkbox" checked={enabled} onChange={(e) => setEnabled(e.target.checked)} /><span>{T("开 Pull Request", "Open pull requests")}
      <small>{lands ? T("交付照旧，PR 是另外开的。", "Deliver works as before; pull requests come on top.") : several ? T("关掉后，改动写到一个新分支。", "Switched off, the changes go to a new branch.") : T("关掉后，做完的活没有地方交付。", "Switched off, finished work has nowhere to go.")}</small></span></label>
    {enabled && <>
      {!several && <label className="o"><input type="checkbox" checked={auto} onChange={(e) => setAuto(e.target.checked)} /><span>{T("一批任务做完就自动开", "Open one by itself when a batch is finished")}
        {lands && !auto && <small>{T("不勾的话，只能在旧版界面里手动开。", "Without this, one can only be opened by hand in the classic view.")}</small>}</span></label>}
      {target.from_upstream ? <p className="h">{T(`开到 ${target.repository}，合入 ${base}。`, `In ${target.repository}, into ${base}.`)}</p> : <>
        <label className="lbl">{T("GitHub 仓库", "GitHub repository")}<input type="text" value={repository} spellCheck={false} onChange={(e) => setRepository(e.target.value)} placeholder={target.repository || "owner/repository"} /></label>
        {wrong ? <p className="err" role="alert">{T("要写成 owner/repository", "Write it as owner/repository")}</p>
          : <p className="h">{!target.available ? T("它的 origin 不在 GitHub 上，填了仓库才会开 PR。", "Its origin is not on GitHub. Name a repository to get pull requests.") : source.node_id || !source.path ? T("这里读不到它的 origin，要填写仓库。", "Its origin cannot be read here, so name the repository.") : T("留空就用这个文件夹的 origin。", "Empty uses this folder's origin.")} {T(`合入 ${base}。`, `Pull requests go into ${base}.`)}</p>}</>}
      {target.available && <Login credential={pr.credential} host={target.host} onConnect={() => setLinks(true)} />}
    </>}
    {changed && <div className="acts"><button disabled={busy || wrong}>{T("保存", "Save")}</button></div>}
  </form>
    {links && <Connections onClose={() => { setLinks(false); void onSaved(); deliverySettings.dispatchEvent(new Event("change")); }} />}</>;
}

/** Where the code comes from, what delivery does with each place, and its pull-request settings. */
export function SourceList({ project, desk }: { project: Project; desk: Desk }) {
  const url = urlOf(project.project_id);
  const { data, error, read } = useRead<Answer>(url);
  if (error) return <><h4>{T("代码来源", "Where the code comes from")}</h4><p className="err">{error}</p></>;
  if (!data) return null;
  const { several, sources } = data;
  return <>
    <h4>{several ? T(`代码来自 ${sources.length} 个地方`, `The code comes from ${sources.length} places`) : T("代码来源", "Where the code comes from")}</h4>
    {several && <p className="h">{T("Agent 能同时看到它们，每个地方是一个文件夹。原来的文件在交付之前不会动。", "Agents see them side by side, each in its own folder. The originals stay untouched until you deliver.")}</p>}
    {sources.map((s) => {
      const why = whyThere(s.delivery);
      const place = placeOf(s);
      return <div className="rule source" key={s.source_id}>
        <div className="titled"><Icon name={s.kind === "folder" ? "folder" : "branch"} /><b>{s.folder ?? project.name}</b></div>
        <small>{place || T("代码是推送进来的", "The code was pushed here")}{s.branch && ` · ${s.branch}`}</small>
        <div className={`st ${blockedThere(s.delivery) ? "wait" : s.delivery.kind ? "ok" : ""}`}><i /><span>{goesTo(s.delivery, s.node_id)}{why && <small>{why}</small>}</span></div>
        {s.pull_request && <details><summary>{T("Pull Request 设置", "Pull request settings")}</summary>
          <PullRequests source={s} pr={s.pull_request} several={several} url={url} onSaved={() => Promise.all([read(), desk.refresh()])} /></details>}
      </div>;
    })}
    <p className="h">{T("已经打开的项目暂时不能再加地方。要合在一起用，请用所有这些地方新开一个项目。", "An open project cannot take another place yet. To use more together, open a new project from all of them.")}</p>
  </>;
}
