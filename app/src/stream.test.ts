import { expect, it } from "vitest";
import { hub, type FromHub, type Listener, type ToHub } from "./stream";

it("one stream serves every window: each hears of its own project, and is told when it may have missed something", () => {
  const opened: { after: number; on: Listener }[] = [];
  const join = hub((project, after, on) => { expect(project).toBeNull(); opened.push({ after, on }); return () => undefined; });
  const window = () => {
    const heard: FromHub[] = [];
    const port = { postMessage: (message: FromHub) => void heard.push(message), onmessage: null as MessagePort["onmessage"] };
    join(port);
    return { say: (data: ToHub) => port.onmessage!.call(port as unknown as MessagePort, { data } as MessageEvent), take: () => heard.splice(0) };
  };
  const event = (project_id: string, seq: number) => opened[0]!.on.event({ event: "task.created", id: String(seq), data: JSON.stringify({ project_id, seq }) }, false);
  const [a, b, late] = [window(), window(), window()];
  a.say({ project: "a", after: 7 });
  b.say({ project: "b", after: 9 });
  expect(opened.map((o) => o.after)).toEqual([7]);
  expect([a.take(), b.take()]).toEqual([[{ up: undefined }], [{ up: undefined }]]); // it is there, and not connected yet
  opened[0]!.on.link(true, false);
  expect([a.take(), b.take()]).toEqual([[{ up: true, missed: false }], [{ up: true, missed: false }]]);
  event("a", 10); event("_global", 11); event("_system", 11); // `_system`: a computer came or went
  expect([a.take(), b.take()].map((heard) => heard.map((m) => m.sent?.id))).toEqual([["10", "11", "11"], ["11", "11"]]);
  late.say({ project: "a", after: 9 }); // its reading is older than event 10
  expect(late.take()).toEqual([{ up: true, missed: true }]);
  late.say({ project: "a", after: 10 });
  expect(late.take()).toEqual([{ up: true, missed: false }]);
  a.say(null); a.take();
  event("a", 12);
  expect([a.take(), late.take().length]).toEqual([[], 1]);
  opened[0]!.on.link(true, true); // it was gone for a while
  expect(b.take()).toEqual([{ up: true, missed: true }]);
});
