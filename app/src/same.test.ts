import { expect, it } from "vitest";
import { keep } from "./same";

const read = (more: object = {}, worker: object = {}) => ({ runs: [{ id: "a", tasks: [{ id: 1, says: null }] }, { id: "b", tasks: [] }], workers: [{ id: "w", last_seen_at: 1, health: "READY", ...worker }], ...more });

it("what was read again and is the same stays the object it was, part by part", () => {
  const old = read();
  expect(keep(old, read())).toBe(old);
  const next = keep(old, read({ runs: [{ id: "a", tasks: [{ id: 1, says: "hi" }] }, { id: "b", tasks: [] }] }));
  expect(next).toEqual(read({ runs: [{ id: "a", tasks: [{ id: 1, says: "hi" }] }, { id: "b", tasks: [] }] }));
  expect([next.runs === old.runs, next.runs[1] === old.runs[1], next.workers === old.workers]).toEqual([false, true, true]);
  for (const other of [read({ runs: [] }), read({ more: undefined }), read({ runs: null }), read({ runs: {} })]) expect(keep(old, other)).toBe(other);
});
it("a sign of life alone is no change, and it comes along with one", () => {
  const old = read();
  expect(keep(old, read({}, { last_seen_at: 2 }))).toBe(old);
  expect(keep(old, read({}, { last_seen_at: 3, health: "FAULT" })).workers).toEqual([{ id: "w", last_seen_at: 3, health: "FAULT" }]);
});
