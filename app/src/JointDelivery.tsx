import { useCallback, useEffect, useRef, useState } from "react";
import { api, q } from "./api";
import { PHONE } from "./frame";
import { T, lang } from "./i18n";
import { amount, blockedThere, changedPlaces, deliveredLine, goesTo, list, moving, newKey, outAlready, stepOf, whyThere } from "./placeText";
import { fetchNewest, syncUrl } from "./newest";
import { deliverySettings } from "./Sources";
import type { DeliverTab, Handover } from "./Review";
import type { DeliveredPlace, JointDelivery, JointPlan, PlannedPlace, Source, SyncPlan } from "./types";
import { Dialog, Icon, useSay } from "./ui";

const title = (count: number) => (!count ? T("交付", "Deliver") : count === 1 ? T("交付到 1 个地方", "Deliver to 1 place") : T(`交付到 ${count} 个地方`, `Deliver to ${count} places`));

function Planned({ item, newer }: { item: PlannedPlace; newer: boolean }) {
  const why = newer ? T("这里有新的改动，还没拿进来", "There are changes here that have not been fetched yet") : whyThere(item);
  const much = item.kind === "unchanged" ? "" : amount(item);
  return <li><b>{item.folder}</b><span className={item.kind === "unchanged" ? "off" : ""}>{goesTo(item)}{much && ` · ${much}`}
    {why && <small className={newer || blockedThere(item) ? "err" : ""}>{why}</small>}</span></li>;
}

function Delivered({ item, status }: { item: DeliveredPlace; status: JointDelivery["status"] }) {
  const line = deliveredLine(item, status);
  return <li><b>{item.folder}</b><span><span className={`st ${line.tone}`}><i /><span className={line.tone === "bad" ? "err" : ""}>{line.text}</span></span>
    {item.pr_url?.startsWith("https://") && <a href={item.pr_url} target="_blank" rel="noopener noreferrer">{T("看 PR", "Pull request")}{item.pr_number && ` #${item.pr_number}`}</a>}</span></li>;
}

/** Delivering a project of several places: all of them in one go, checked first. `places` is empty for any other project. */
export function useJointDelivery(projectId: string | null, places: Source[], commit: string | null, idle: boolean, refresh: () => Promise<void>, tab: DeliverTab) {
  const several = Boolean(projectId) && places.length > 0;
  const url = `/api/live/projects/${q(projectId ?? "")}`;
  const [plan, setPlan] = useState<JointPlan | null>(null);
  const [now, setNow] = useState<JointDelivery | null>(null); // on its way, delivered in part, or just ended
  const [nothing, setNothing] = useState(false);
  const [open, setOpen] = useState(false);
  const [asking, setAsking] = useState(false);
  const [error, setError] = useState("");
  const [newer, setNewer] = useState<string[]>([]); // the places that changed since their code was fetched: a delivery would refuse them
  const key = useRef(""); // a click whose answer was lost asks for the same delivery again
  const here = useRef(url);
  const say = useSay();
  here.current = url;

  const load = useCallback(async () => {
    if (!several) return;
    const next = await api<JointPlan>(`${url}/delivery`);
    // Refused before anything was counted: whether work waits at all is what the newest-code plan knows.
    const uncounted = !next.available && (next.details.items ?? []).every((item) => item.files == null && item.kind !== "unchanged");
    const none = uncounted && (await api<{ ahead: number | null }>(`${url}/sync`).catch(() => null))?.ahead === 0;
    if (here.current !== url) return;
    setPlan(next); setNothing(none);
    if (next.details.open) setNow(next.details.open);
  }, [url, several, lang]);
  const look = useCallback(async () => {
    const { sources } = await api<SyncPlan>(syncUrl(projectId ?? ""));
    if (here.current === url) setNewer((sources ?? []).filter((place) => place.changed).map((place) => place.source_id));
  }, [url, projectId]);
  useEffect(() => { setPlan(null); setNow(null); setOpen(false); setError(""); setNewer([]); key.current = ""; }, [url]);
  useEffect(() => {
    const read = () => void load().catch(() => undefined);
    read();
    deliverySettings.addEventListener("change", read);
    return () => deliverySettings.removeEventListener("change", read);
  }, [load, commit, idle]);

  // Some refusals end by themselves; the others are looked at again when the user comes back.
  const passing = !now && plan !== null && ["stopping", "sync_open", "undo_open", "delivery_open"].includes(plan.reason_code ?? "");
  const blocked = !now && plan !== null && !plan.available;
  useEffect(() => {
    if (!blocked) return;
    const read = () => void load().catch(() => undefined);
    const timer = passing ? setInterval(read, 3000) : undefined;
    window.addEventListener("focus", read);
    return () => { clearInterval(timer); window.removeEventListener("focus", read); };
  }, [load, blocked, passing]);

  // Followed until it ends, with the window open or not; a check can take minutes.
  const going = moving(now);
  const id = now?.delivery_id;
  useEffect(() => {
    if (!going) return;
    const timer = setInterval(() => void api<{ delivery: JointDelivery }>(`${url}/deliveries/${q(id!)}`).then(({ delivery }) => {
      if (here.current === url) setNow((old) => (old?.delivery_id === delivery.delivery_id && moving(old) ? delivery : old));
    }, () => undefined), 1500);
    return () => clearInterval(timer);
  }, [url, id, going]);
  const was = useRef(false);
  useEffect(() => {
    if (was.current && !going && now) {
      void Promise.all([load(), refresh()]).catch(() => undefined);
      if (!open) {
        say(now.status === "DELIVERED" ? stepOf("DELIVERED") : now.message ?? stepOf(now.status));
        if (now.status === "DELIVERED" || now.status === "CANCELLED") setNow(null);
      }
    }
    was.current = going;
  }, [going]);

  const send = (path: string, body?: unknown) => {
    if (asking) return;
    setAsking(true); setError("");
    api<{ delivery: JointDelivery }>(path, "POST", body).then(({ delivery }) => { if (here.current === url) { key.current = ""; setNow(delivery); if (!moving(delivery)) void Promise.all([load(), refresh()]).catch(() => undefined); } },
      (err: Error) => { if (here.current === url) { setError(err.message); void load().catch(() => undefined); } }).finally(() => setAsking(false));
  };
  const start = () => { key.current ||= newKey(); send(`${url}/deliveries`, { idempotency_key: key.current }); };
  const show = () => { setError(""); setOpen(true); if (!now) { void load().catch((err: Error) => setError(err.message)); void look().catch(() => undefined); } };
  /** The newest code first, then the plan again: what is delivered stands on it. */
  const fetchFirst = () => {
    if (asking || !projectId) return;
    setAsking(true); setError("");
    fetchNewest(projectId).then(async ({ outcome, text }) => {
      if (here.current !== url) return;
      setNow(null);
      if (outcome === "conflict") setError(T("新代码和 Agent 的改动冲突，还没有拿进来。点项目卡片，在「最新代码」里处理。", "The newest code conflicts with the agents' changes and was not brought in. Click the project card and settle it under “Newest code”."));
      else say(text);
      await Promise.all([load(), look(), refresh()]);
    }).catch((err: Error) => { if (here.current === url) setError(err.message); }).finally(() => setAsking(false));
  };
  const ended = now !== null && ["DELIVERED", "FAILED", "CANCELLED"].includes(now.status);
  const close = () => { setOpen(false); setError(""); if (ended) setNow(null); };

  const items = plan?.details.items ?? [];
  const changed = changedPlaces(items);
  const part = now?.status === "PARTIAL";
  const failed = now?.status === "FAILED" && !open;
  const ready = !now && idle && plan !== null && plan.available && changed.length > 0;
  const waiting = several && (part || ready || failed);
  // Nothing to deliver needs no word; a reason without a list of places does.
  const refused = !now && idle && !nothing && plan !== null && !plan.available && (changed.length > 0 || !items.length) ? plan.reason : null;

  const button = (primary: boolean) => (several ? <>
    <p className="count" title={list(places.map((p) => p.folder!))}><Icon name="folder" /><span>{T(`${places.length} 个地方：`, `${places.length} places: `)}{list(places.map((p) => p.folder!))}</span></p>
    {going ? <div className="deliver"><div className="st run"><i /><span>{stepOf(now!.status)}</span></div><div className="acts"><button onClick={show}>{T("看进度", "See progress")}</button></div></div>
      : waiting ? <div className="deliver">{part && <div className="st wait"><i /><span>{stepOf("PARTIAL")}</span></div>}{failed && <div className="st wait"><i /><span>{T("上次没有交付成", "The last delivery did not go through")}</span></div>}
        <div className="acts"><button className={primary ? "you" : ""} onClick={part || failed ? show : tab.show}>{part ? T("交付剩下的", "Deliver the rest") : failed ? T("看原因", "See why") : title(changed.length)}</button></div></div>
        : refused ? <div className="deliver"><p className="h">{T("现在还不能交付：", "Cannot be delivered yet: ")}{refused}</p></div> : null}
  </> : null);

  const getNewest = PHONE ? <p className="h">{T("先在电脑上拿最新代码，再交付。", "Get the newest code on the computer first, then deliver.")}</p> : <button className="pri" disabled={asking} onClick={fetchFirst}>{asking ? T("正在拿…", "Fetching…") : T("先拿最新代码", "Get the newest code first")}</button>;
  const out = now ? outAlready(now) : [];
  const count = now ? now.items.filter((item) => item.state !== "UNCHANGED").length : changed.length;
  const dialog = several && open && (now || plan) ? <Dialog title={title(count)} onClose={close}>
    {now ? <>
      <div className={`st ${going ? "run" : now.status === "DELIVERED" ? "ok" : part ? "wait" : now.status === "FAILED" ? "bad" : ""}`}><i /><span>{stepOf(now.status)}</span></div>
      {now.message && !going && now.status !== "DELIVERED" && <p className={now.status === "FAILED" ? "err" : ""}>{now.message}</p>}
      <ul className="joint">{now.items.map((item) => <Delivered key={item.source_id} item={item} status={now.status} />)}</ul>
      {(now.warnings ?? []).map((text) => <div className="st wait" key={text}><i /><span>{text}</span></div>)}
      {going && <p className="h">{T("可以关掉这个窗口，交付会继续。", "You can close this window; the delivery goes on.")}</p>}
      {now.status === "FAILED" && !now.message && <p className="h">{T("什么都没有送出去。", "Nothing was sent anywhere.")}</p>}
      {part && now.can_cancel && <p className="h">{T("取消的话，已经送到的留在那里，剩下的不再送。", "If you cancel, what is there already stays and the rest is not sent.")}</p>}
      {now.status === "CANCELLED" && !now.message && out.length > 0 && <p className="h">{T(`${list(out)} 已经送到，留在那里。`, `${list(out)} ${out.length === 1 ? "is" : "are"} there already and ${out.length === 1 ? "stays" : "stay"}.`)}</p>}
      {error && <p className="err" role="alert">{error}</p>}
      <div className="acts">
        {now.can_retry && <button className="pri" disabled={asking} onClick={() => send(`${url}/deliveries/${q(now.delivery_id)}/retry`)}>{part ? T("交付剩下的", "Deliver the rest") : T("再试一次", "Try again")}</button>}
        {!now.can_retry && now.status === "FAILED" && now.reason_code === "sources_moved" && getNewest}
        {!now.can_retry && now.status === "FAILED" && now.reason_code !== "sources_moved" && <button className="pri" disabled={asking} onClick={() => setNow(null)}>{T("重新交付", "Deliver again")}</button>}
        {now.can_cancel && <button disabled={asking} onClick={() => send(`${url}/deliveries/${q(now.delivery_id)}/cancel`)}>{T("取消交付", "Cancel the delivery")}</button>}
        {(going || ended) && <button className="ghost" onClick={close}>{T("关闭", "Close")}</button>}</div>
    </> : <>
      <ul className="joint">{items.map((item) => <Planned key={item.source_id} item={item} newer={newer.includes(item.source_id)} />)}</ul>
      {(plan!.details.warnings ?? []).map((text) => <div className="st wait" key={text}><i /><span>{text}</span></div>)}
      {plan!.available ? <p>{T("先把所有地方都检查一遍，有一个不通过，就什么都不交付。", "All of them are checked first. If one fails, nothing is delivered.")}</p> : <p className="err">{T("现在还不能交付：", "Cannot be delivered yet: ")}{plan!.reason}</p>}
      {error && <p className="err" role="alert">{error}</p>}
      <div className="acts">{newer.length ? getNewest : <button className="pri" disabled={asking || !plan!.available || !changed.length} onClick={start}>{T("交付", "Deliver")}</button>}<button className="ghost" onClick={close}>{T("取消", "Cancel")}</button></div>
    </>}
  </Dialog> : null;
  const hand: Handover | null = tab.open && ready ? { title: title(changed.length), commit, act: T("交付…", "Deliver…"), going: null, go: show,
    sentence: T("先把所有地方都检查一遍，有一个不通过，就什么都不交付。", "All of them are checked first. If one fails, nothing is delivered.") } : null;
  return { several, hand, going, waiting, held: Boolean(refused), button, dialog, delivered: undefined };
}
