import { useEffect, useRef, useState } from "react";
import { api, operation, pause, q, type ApiError } from "./api";
import { GitHub, RepoPicker, TokenForm, useGitHub } from "./Connect";
import { PHONE } from "./frame";
import { T, lang } from "./i18n";
import { CopyTeam } from "./CopyTeam";
import { Folders } from "./Folders";
import { ChooseFolder, useArrived } from "./OpenFolder";
import { SeveralPlaces } from "./Places";
import { foundLines, type Arrived } from "./arrived";
import { isAddress } from "./placeText";
import { cliOf } from "./signIn";
import { MANAGED, ToolLine } from "./Tools";
import type { MachineNode, Offer, Project, Team } from "./types";
import { Dialog, useAct, useSay } from "./ui";

export const projectIdFrom = (name: string, taken: string[]): string => {
  const base = name.toLowerCase().normalize("NFKD").replace(/[^a-z0-9]+/g, "-").slice(0, 28).replace(/^-+|-+$/g, "") || "project"; // the Broker takes 2 to 32
  let id = base.length < 2 ? `${base}-1` : base;
  for (let n = 2; taken.includes(id); n += 1) id = `${base}-${n}`;
  return id;
};

/** Why a computer refused to hand over a folder, for the refusals an operator can act on; others come as the Worker put them. */
export const REFUSED: Record<string, [string, string]> = {
  not_absolute: ["请填写那台电脑上的完整路径。", "Enter the full path on that computer."],
  no_commits: ["这个 Git 仓库还没有提交，先提交一次。", "This Git repository has no commits yet. Commit once first."],
  // what a Git address was refused for
  invalid_address: ["请填写 https:// 开头的 Git 地址，或这台电脑上文件夹的完整路径。不支持 SSH 地址。", "Enter a Git address that starts with https://, or a folder's full path on this computer. SSH addresses are not supported."],
  unreachable: ["连不上这个地址。检查地址和网络，再试一次。", "This address cannot be reached. Check it and the network, then try again."],
  not_found: ["没有找到。检查地址或路径。", "Nothing was found there. Check the address or path."],
  timeout: ["太久没有回应，已停止。再试一次。", "It took too long to answer and was stopped. Try again."],
  empty_repository: ["这个仓库还没有任何提交。", "This repository has no commits yet."],
  changed: ["文件夹刚刚变了，请再看一次。", "The folder changed just now. Look at it again."],
  too_wide: ["这是那台电脑的主目录或者整个磁盘，不能当成一个项目。填里面放代码的那个文件夹。", "This is a home folder or a whole drive on that computer, not one project. Enter the folder inside it that holds the code."],
  over_limit: ["文件太多或太大。把依赖和构建产物加进 .gitignore 再试。", "Too many or too large files. Add dependencies and build output to .gitignore and try again."],
};
const plain = (err: unknown): string => {
  const detail = (err as ApiError).detail as { code?: string; refusal?: { code?: string } } | undefined;
  const code = detail?.refusal?.code ?? detail?.code ?? "";
  return REFUSED[code] ? T(...REFUSED[code]) : (err as Error).message;
};
const megabytes = (bytes: number) => (bytes < 1048576 ? `${Math.max(1, Math.round(bytes / 1024))} KB` : `${(bytes / 1048576).toFixed(1)} MB`);

interface Preview { commit: string; head_branch: string | null; file_count: number; total_bytes: number; source: string; uncommitted?: number; key_files?: string[] }
type Where = "here" | "github" | string; // or the ID of another computer

/** Open a project: one field, or a pick from GitHub or another computer. The team is set up right after. */
export function NewProject({ taken, nodes, dialog, onMade }: { taken: string[]; nodes: MachineNode[]; dialog: boolean; onMade: (projectId: string) => Promise<void> }) {
  const [from, setFrom] = useState<Where>("here");
  const [where, setWhere] = useState("");
  const [error, setError] = useState("");
  const [locked, setLocked] = useState<string | null>(null); // the address a host wants a login for
  const [seen, setSeen] = useState<Preview | null>(null);
  const [step, setStep] = useState("");
  const [browsing, setBrowsing] = useState(false);
  const [several, setSeveral] = useState<{ place: string; names: string[] } | null>(null); // a folder of repositories: together, or one of them
  const [keys, setKeys] = useState<{ place: string; names: string[]; together: boolean } | null>(null); // key files, said before the folder is opened
  const [joint, setJoint] = useState<{ places: string[]; name?: string } | null>(null); // several places, opened as one project
  const [arrived, setArrived] = useState<Arrived | null>(null); // dropped on the window, or opened from the file manager
  const [since, setSince] = useState(0); // seconds the opening has taken
  const attempt = useRef(0); // the opening on screen; one the user gave up on changes nothing any more
  useEffect(() => { if (!step) { setSince(0); return; } const timer = setInterval(() => setSince((n) => n + 1), 1000); return () => clearInterval(timer); }, [Boolean(step)]);
  const github = useGitHub();
  const say = useSay();
  const busy = Boolean(step); // not `useAct`: after "Stop waiting" another folder can be opened at once
  const act = (work: () => Promise<void>) => work(); // `open` shows its own errors
  const others = nodes.filter((n) => !n.is_embedded && n.node_status === "ONLINE");
  const node = others.find((n) => n.node_id === from);
  const pick = (next: Where) => { setFrom(next); setError(""); setLocked(null); setSeen(null); setSeveral(null); setKeys(null); setBrowsing(false); };
  const type = (text: string) => { setWhere(text); setSeen(null); setLocked(null); setSeveral(null); setKeys(null); setError(""); };

  useArrived(joint ? null : (paths) => { // it is shown, and opened only by a click
    if (busy) { say(T("正在打开另一个项目，好了以后再放一次。", "Another project is being opened. Try again when that is done."), true); return; }
    pick("here"); type(paths[0]!); setArrived(null);
    void api<Arrived>("/api/live/folders/arrived", "POST", { paths }).then((now) => {
      if (now.folders.length > 1) { setJoint({ places: now.folders }); return; }
      type(now.folders[0]!); setArrived(now);
      if (now.found?.repositories.length) setSeveral({ place: now.folders[0]!, names: now.found.repositories });
    }, (err) => setError(plain(err)));
  });

  const finish = async (id: string, turn: number, failed?: string) => {
    if (failed || turn !== attempt.current) { // failed, or given up: no half-made project stays in the list
      await api(`/api/live/projects/${q(id)}/archive`, "POST", { archived: true }).catch(() => undefined);
      if (failed) throw new Error(failed);
      return;
    }
    await onMade(id);
  };
  const nameOf = (place: string) => place.replace(/[\\/]+$/, "").split(/[\\/:]/).pop()!.replace(/\.git$/, "") || "project";
  const open = async (address?: string, together = false, told = false) => {
    const turn = ++attempt.current;
    const place = address ?? where.trim().replace(/^"(.*)"$/, "$1");
    if (!place) return;
    setError(""); setLocked(null); setSeveral(null); setKeys(null); setBrowsing(false);
    const url = isAddress(place);
    const name = nameOf(place);
    const basics = { project_id: projectIdFrom(name, taken), name };
    try {
      if (node) {
        if (!seen) {
          setStep(T(`正在看 ${node.node_id} 上的文件夹…`, `Looking at the folder on ${node.node_id}…`));
          const asked = await api<{ diag_id: string }>(`/api/live/nodes/${q(node.node_id)}/import-preview`, "POST", { path: place });
          setSeen((await operation(asked.diag_id)).preview as Preview);
          return;
        }
        const branch = /^[A-Za-z0-9][A-Za-z0-9._/-]{0,99}$/.test(seen.head_branch ?? "") && !/\.\.|\.lock$|\/$/.test(seen.head_branch!) ? seen.head_branch! : "main";
        const made = await api<{ project: { project_id: string }; import_error?: string; import_operation?: { diag_id: string } }>("/api/live/projects", "POST",
          { ...basics, source: "node", node_id: node.node_id, path: place, commit: seen.commit, branch });
        const id = made.project.project_id;
        setStep(T(`正在从 ${node.node_id} 传代码（约 ${megabytes(seen.total_bytes)}）…`, `Bringing the code over from ${node.node_id} (about ${megabytes(seen.total_bytes)})…`));
        const failed = made.import_error ?? await operation(made.import_operation!.diag_id).then(() => undefined, plain);
        setSeen(null);
        return await finish(id, turn, failed);
      }
      setStep(url ? T("正在下载代码…", "Downloading the code…") : T("正在读取代码…", "Reading the code…"));
      const made = await api<{ project: { project_id: string }; import_error?: string; uncommitted?: number; upstream_job?: { status: string } }>("/api/live/projects", "POST",
        { ...basics, ...(url ? { source: "url", url: place } : { source: "path", path: place, ...(together ? { repositories: "together" } : {}), ...(told ? { key_files: "left_out" } : {}) }) });
      const id = made.project.project_id;
      let failed = made.import_error;
      if (made.upstream_job) {
        while (turn === attempt.current) {
          const { job } = await api<{ job: { status: string; result: { outcome: string; message?: string } | null } | null }>(`/api/live/projects/${q(id)}/upstream/job`);
          if (job?.status !== "running") {
            if (job?.result && ["failed", "refused", "error"].includes(job.result.outcome)) failed = job.result.message ?? job.result.outcome;
            break;
          }
          await pause(1000);
        }
      }
      await finish(id, turn, failed);
      if (made.uncommitted && turn === attempt.current) say(T(`${made.uncommitted} 处还没提交的改动没有带进来，Agent 看不到。提交后，在项目卡片上拿最新代码。`, `${made.uncommitted} uncommitted ${made.uncommitted === 1 ? "change" : "changes"} did not come along, so the agents do not see ${made.uncommitted === 1 ? "it" : "them"}. Commit, then get the newest code from the project's card.`), "keep");
    } catch (err) {
      if (turn !== attempt.current) return;
      const detail = (err as ApiError).detail as { code?: string; repositories?: string[]; files?: string[] } | undefined;
      const code = detail?.code;
      if (code === "several_repositories") setSeveral({ place, names: detail!.repositories ?? [] });
      else if (code === "key_files") setKeys({ place, names: detail!.files ?? [], together });
      else if (code === "auth_required" || code === "auth_failed") {
        setLocked(place);
        setError(code === "auth_failed" ? T("保存的登录打不开这个仓库。", "The saved login cannot open this repository.") : T("这个仓库要登录才能读，或者地址不对。", "This repository needs a login, or the address is wrong."));
      } else setError(plain(err));
    } finally { if (turn === attempt.current) setStep(""); }
  };
  const giveUp = () => { attempt.current += 1; setStep(""); };
  const connected = github.status?.enabled && github.status.state === "connected";
  if (joint) return <SeveralPlaces start={joint.places} name={joint.name} dialog={dialog} github={github} elsewhere={others.length > 0} onMade={onMade} onBack={(place) => { setJoint(null); pick("here"); type(place); }} />;
  return (
    <form className="start" onSubmit={(e) => { e.preventDefault(); void act(() => open()); }}>
      <label htmlFor="where"><b>{T("项目在哪里？", "Where is the project?")}</b></label>
      <div className="seg" role="group" aria-label={T("从哪里打开", "Open from")}>
        <button type="button" aria-pressed={from === "here"} disabled={busy} onClick={() => pick("here")}>{T("本机或 Git 地址", "Here or a Git address")}</button>
        <button type="button" aria-pressed={from === "github"} disabled={busy} onClick={() => pick("github")}>GitHub</button>
        {others.map((n) => <button type="button" key={n.node_id} aria-pressed={from === n.node_id} disabled={busy} onClick={() => pick(n.node_id)}>{n.node_id}</button>)}</div>
      {from === "here" && !browsing && !step && <ChooseFolder dialog={dialog} main={!where.trim()} start={isAddress(where) ? "" : where.trim()} onBrowse={() => setBrowsing(true)} onPick={(path) => { type(path); void act(() => open(path)); }} />}
      {from === "github" ? connected
        ? <fieldset disabled={busy}><RepoPicker installUrl={github.status!.install_url} onPick={(r) => void act(() => open(r.clone_url))} /></fieldset>
        : <GitHub {...github} />
        : !browsing && <><input id="where" type="text" autoFocus={!dialog || node !== undefined} value={where} onChange={(e) => type(e.target.value)} disabled={busy}
          placeholder={(node ? /win/i.test(node.host_os) : navigator.userAgent.includes("Windows")) ? "D:\\code\\shop-api" : "/home/me/code/shop-api"} />
          <p className="h">{node ? T(`${node.node_id} 上的文件夹，写完整路径。`, `A folder on ${node.node_id}: its full path.`)
            : T("这台电脑上的文件夹，或者 Git 地址。原来的文件不会被改动，交付时才会写回去。", "A folder on this computer, or a Git address. Your files stay untouched until you deliver.")}</p></>}
      {seen && <p>{T(`${seen.file_count} 个文件，约 ${megabytes(seen.total_bytes)}${seen.head_branch ? `，分支 ${seen.head_branch}` : ""}。`, `${seen.file_count} files, about ${megabytes(seen.total_bytes)}${seen.head_branch ? `, branch ${seen.head_branch}` : ""}.`)}
        {!!seen.uncommitted && T(`${seen.uncommitted} 处还没提交的改动不会带过来。`, ` ${seen.uncommitted} uncommitted changes will not come along.`)}
        {!!seen.key_files?.length && T(`密钥文件会留在原处，不带进项目：${seen.key_files.join("，")}。`, ` Key files stay out of the project: ${seen.key_files.join(", ")}.`)}</p>}
      {arrived?.folders[0] === where && !step && !browsing && foundLines(arrived).map((line) => line.tone === "bad" ? <p key={line.text} className="err" role="alert">{line.text}</p> : <div key={line.text} className={`st ${line.tone}`}><i /><span>{line.text}</span></div>)}
      {browsing && <Folders start={isAddress(where) ? "" : where.trim()} label={T("打开这个文件夹", "Open this folder")} onClose={() => setBrowsing(false)} onPick={(path) => { type(path); setBrowsing(false); void act(() => open(path)); }} />}
      {several && <div className="offer"><b>{T(`这个文件夹里有 ${several.names.length} 个 Git 仓库`, `This folder holds ${several.names.length} Git repositories`)}</b>
        {several.names.length > 1 && <><p className="h">{T("合成一个项目，每个仓库都带上自己的提交历史，交付时各自送回。旁边的其他文件不会带进来。", "One project in which each repository keeps its commit history. Delivery takes the work back to each of them. Other files beside them stay out.")}</p>
          <div className="acts"><button type="button" className="pri" disabled={busy} onClick={() => setJoint({ places: several.names.map((n) => `${several.place.replace(/[\\/]$/, "")}/${n}`), name: nameOf(several.place) })}>{T("各自保留历史（推荐）", "Keep each one's history (recommended)")}</button></div></>}
        <p className="h">{T("或者当成一个文件夹打开，不带提交历史。做完写回各自的文件夹，由你提交。", "Or open it as one folder, without their history. Finished work is written back to each folder for you to commit.")}</p>
        <div className="acts"><button type="button" className={several.names.length > 1 ? "" : "pri"} disabled={busy} onClick={() => void act(() => open(several.place, true))}>{T("当成一个文件夹打开", "Open as one folder")}</button></div>
        <p className="h">{T("或者只打开一个，保留它的提交历史：", "Or open just one, with its commit history:")}</p>
        <div className="acts">{several.names.map((n) => <button type="button" key={n} disabled={busy} onClick={() => void act(() => open(`${several.place.replace(/[\\/]$/, "")}/${n}`))}>{n}</button>)}</div></div>}
      {keys && <div className="offer"><b>{T("这个文件夹里有密钥文件", "This folder holds key files")}</b>
        <p className="mono">{keys.names.slice(0, 6).join(T("，", ", "))}{keys.names.length > 6 && T(` 等 ${keys.names.length} 处`, ` and ${keys.names.length - 6} more`)}</p>
        <p className="h">{T("它们会留在原处，不带进项目。", "They stay where they are and out of the project.")}</p>
        <div className="acts"><button type="button" className="pri" disabled={busy} onClick={() => void act(() => open(keys.place, keys.together, true))}>{T("不带它们，打开项目", "Open without them")}</button></div></div>}
      {step && <><div className="st run"><i /><span>{step}{since >= 3 && ` ${since} ${T("秒", "s")}`}</span></div>
        {since >= 15 && <p className="h">{T("大的仓库要几分钟。文件夹在网络盘上会更慢，可以先复制到本机。", "A large repository takes minutes. A network drive is slower: copy the folder here first.")}</p>}
        {since >= 3 && <div className="acts"><button type="button" onClick={giveUp}>{T("不等了", "Stop waiting")}</button></div>}</>}
      {error && <p className="err" role="alert">{error}</p>}
      {locked && <div className="offer">{/^https:\/\/github\.com\//i.test(locked) && !connected && <><b>{T("用 GitHub 登录", "Sign in with GitHub")}</b><GitHub {...github} /><p className="h">{T("或者用访问令牌：", "Or use an access token:")}</p></>}
        <TokenForm url={locked} onSaved={() => void act(() => open(locked))} /></div>}
      {from !== "github" && !browsing && !several && !keys && !step && <div className="acts"><button className={dialog && from === "here" && !where.trim() ? "" : "pri"} disabled={busy || !where.trim()}>{busy ? T("正在打开…", "Opening…") : node && !seen ? T("看一下这个文件夹", "Look at the folder") : T("打开项目", "Open project")}</button></div>}
      {!node && !browsing && !several && !keys && !step && <div className="offer another"><button type="button" className="link" onClick={() => setJoint({ places: where.trim() ? [where.trim().replace(/^"(.*)"$/, "$1")] : [] })}>{T("再加一个地方", "Add another place")}</button>
        <p className="h">{T("代码分在几个仓库或文件夹里时，把它们合成一个项目。", "For code spread over several repositories or folders: one project from all of them.")}</p></div>}
    </form>
  );
}

/** An agent that may join once the user agrees. */
function OfferLine({ offer, onAgree, busy }: { offer: Offer; onAgree: () => void; busy: boolean }) {
  return <div className="offer"><p>{offer.binary === "codebuddy" ? T("这台电脑上还有 WorkBuddy。它做任务会用你账户的 credits，并把代码发给它的服务。", "WorkBuddy is on this computer too. Its tasks use your account's credits and send your code to its service.")
    : T(`这台电脑上还有 ${offer.name}。它的免费模型会把代码发给模型提供方。`, `${offer.name} is on this computer too. Its free models send your code to the model's provider.`)}</p>
    <div className="acts"><button disabled={busy} onClick={onAgree}>{T(`同意，让 ${offer.name} 加入`, `Agree and add ${offer.name}`)}</button></div></div>;
}

/** Agents on this computer that could join a team that is already working and need only the user's word. */
export const Offers = (props: { projectId: string; onJoined: () => Promise<void> }) => !PHONE && <Offered {...props} />;
function Offered({ projectId, onJoined }: { projectId: string; onJoined: () => Promise<void> }) {
  const [found, setFound] = useState<Offer[]>([]);
  const { busy, act } = useAct();
  const url = `/api/live/projects/${q(projectId)}/team`;
  useEffect(() => { let here = true; void api<Team>(url).then((t) => { if (here) setFound(t.offers ?? []); }, () => undefined); return () => { here = false; }; }, [url]);
  return <>{found.filter((o) => o.need === "consent").map((o) => <OfferLine key={o.binary} offer={o} busy={busy} onAgree={() => void act(async () => {
    setFound((await api<Team>(url, "POST", { agreed: [o.binary] })).offers ?? []);
    await onJoined();
  })} />)}</>;
}

/** Shown until the project has a team that works. */
export function TeamSetup({ projectId, over, auto, nodes, refresh, teams = [], onCopied, onReady }: { projectId: string; over: boolean; auto: boolean; nodes: MachineNode[]; refresh: () => Promise<void>; teams?: Project[]; onCopied?: (team: Team) => void; onReady: () => Promise<void> }) {
  const [team, setTeam] = useState<Team | null>(null);
  const [offers, setOffers] = useState<Offer[]>([]);
  const [agreed, setAgreed] = useState<string[]>([]);
  const [error, setError] = useState("");
  const [nobody, setNobody] = useState(false); // no agent can work yet: the team waits for an installation or a sign-in
  const { busy, act } = useAct();
  const url = `/api/live/projects/${q(projectId)}/team`;
  const here = useRef(true); // a set-up belongs to the card on screen: one that was replaced stops asking
  useEffect(() => { here.current = true; return () => { here.current = false; }; }, []);
  const set = (next: string[]) => act(async () => {
    setError("");
    setNobody(false);
    setAgreed(next);
    try {
      // The built-in Worker registers a moment after the server starts.
      for (let tries = 0; here.current; tries += 1) {
        try { setTeam(await api<Team>(url, "POST", { agreed: next })); break; } catch (err) {
          const now = await api<Team>(url);
          if (now.stage !== "none" && now.stage !== "failed") { setTeam(now); break; } // already under way
          if ((err as { detail?: { code?: string } }).detail?.code !== "no_node" || tries > 15) throw err;
          await new Promise((resolve) => setTimeout(resolve, 1000));
        }
      }
    } catch (err) {
      setOffers((err as { detail?: { offers?: Offer[] } }).detail?.offers ?? []);
      if ((err as { detail?: { code?: string } }).detail?.code === "no_agents") setNobody(true);
      else setError((err as Error).message);
    }
  });
  // Installed or signed in, here or in a terminal: the set-up goes on by itself once the computer reports it.
  const missing = offers.filter((o) => o.need !== "consent").map((o) => o.binary);
  useEffect(() => {
    if (!nobody || busy) return;
    const timer = setInterval(() => void api<Team>(url).then((t) => {
      const still = t.offers ?? [];
      if (missing.some((b) => !still.some((o) => o.binary === b))) void set(agreed);
      else setOffers(still);
    }, () => undefined), 1500);
    return () => clearInterval(timer);
  }, [nobody, busy, missing.join(), agreed.join()]);
  const home = nodes.find((n) => n.is_embedded);
  const place = (o: Offer) => MANAGED.indexOf(cliOf(o.executor_type, o.binary));
  const waiting = nobody && home ? offers.filter((o) => o.need !== "consent" && place(o) >= 0).sort((a, b) => Number(b.need === "login") - Number(a.need === "login") || place(a) - place(b))
    .flatMap((o) => home.discovered_tools.filter((t) => t.binary === o.binary && t.executor_type === o.executor_type)) : [];
  // With other teams to take over, the user chooses.
  useEffect(() => { void api<Team>(url).then((t) => { setTeam(t);
    if (t.stage !== "none" || teams.length) return;
    if (auto) void set([]);
    // WorkBuddy does not count: it joins only once the user agrees, and it cannot plan.
    else if (home && !home.discovered_tools.some((x) => MANAGED.includes(x.executor_type) && x.available && x.login_state !== "logged_out")) { setOffers(t.offers ?? []); setNobody(true); } }, (err: Error) => setError(err.message)); }, [projectId]);
  useEffect(() => { if (team) void api<Team>(url).then(setTeam, () => undefined); }, [lang]); // why it failed, in the language chosen now
  const stage = team?.stage ?? "none";
  const moving = stage === "starting_agents" || stage === "connecting_planner";
  useEffect(() => {
    if (stage === "ready") { void onReady(); return; }
    if (!moving) return;
    const timer = setInterval(() => void api<Team>(url).then(setTeam, () => undefined), 700);
    return () => clearInterval(timer);
  }, [stage, moving]);
  // A canvas someone drew without a planner is left as it is: nothing covers it, and the chat says what is missing.
  if (over && !error && !nobody && (!team || stage === "ready")) return null;
  return (
    <div className={over ? "veil" : "bare"}><div className="start">
      <b>{T("组建团队", "Set up the team")}</b>
      {(team?.members ?? []).map((m) => <div key={m.agent_id} className={`st ${moving ? "run" : "ok"}`}><i /><span>{m.name}{m.agent_id === team?.planner_id && T("，规划，也执行", ", plans and works")}</span></div>)}
      {nobody && <p>{T("还没有能干活的 Agent。登录或安装一个，团队会自己接着组建。", "No agent can work yet. Sign in to one or install one, and the set-up goes on by itself.")}</p>}
      {waiting.map((t) => <ToolLine key={t.executor_type + t.binary} node={home!} tool={t} refresh={refresh} update={false} />)}
      {nobody && <p className="h">{T("已经装好却没认出来？重启 BrainSwat 再看。", "Installed one, but it is not found? Restart BrainSwat.")}</p>}
      {stage === "none" && !error && !nobody && <p>{T("找出这台电脑上装好并登录的 Agent，连到这个项目。", "Finds the agents installed and signed in on this computer and connects them to the project.")}</p>}
      {stage === "starting_agents" && <p className="h">{T("正在启用 Agent…", "Starting the agents…")}</p>}
      {stage === "connecting_planner" && <p className="h">{T("正在接通规划者…", "Connecting the orchestrator…")}</p>}
      {(error || team?.error) && <p className="err" role="alert">{error || team?.error}</p>}
      {!moving && offers.filter((o) => o.need === "consent").map((o) => <OfferLine key={o.binary} offer={o} busy={busy} onAgree={() => void set([...agreed, o.binary])} />)}
      {!moving && stage !== "ready" && <div className="acts"><button className={nobody ? "" : "pri"} disabled={busy} onClick={() => void set(agreed)}>{error || nobody || stage === "failed" ? T("再试一次", "Try again") : T("组建团队", "Set up the team")}</button></div>}
      {!moving && stage === "none" && teams.length > 0 && <CopyTeam projectId={projectId} teams={teams} waiting={busy} onCopied={(made) => { onCopied?.(made); setTeam(made); }} />}
    </div></div>
  );
}

export function SignIn({ onDone }: { onDone: () => void }) {
  const [token, setToken] = useState("");
  const [error, setError] = useState("");
  const { busy, act } = useAct();
  return (
    <Dialog title={T("登录", "Sign in")} onClose={() => undefined}>
      <form onSubmit={(e) => { e.preventDefault(); void act(async () => {
        const res = await fetch("/login", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ token: token.trim() }) });
        if (res.ok) onDone(); else setError(res.status === 401 ? T("口令不对", "Wrong token") : T("登录失败", "Sign-in failed"));
      }); }}>
        <label htmlFor="token">{T("在运行 BrainSwat 的电脑上执行 bswat login，把口令贴在这里。", "Run bswat login on the computer that runs BrainSwat and paste the token here.")}</label>
        <input id="token" type="password" autoFocus value={token} onChange={(e) => setToken(e.target.value)} />
        {error && <p className="err" role="alert">{error}</p>}
        <div className="acts"><button className="pri" disabled={busy || !token.trim()}>{T("登录", "Sign in")}</button></div></form>
    </Dialog>
  );
}
