import { expect, test, vi } from "vitest";
import type { Tailnet } from "./types";

vi.stubGlobal("localStorage", { getItem: () => "en" });
const { phonesText } = await import("./phoneText");

const doc = (state: string, phones: object = {}, install: object = {}) => ({
  tailscale: { state, detail: "" }, install: { running: false, step: null, reason: null, ...install },
  phones: { enabled: true, list: [], by_address: false, entrance: { state: "on", address: "http://100.64.0.1:47620", reason: null }, ...phones },
}) as unknown as Tailnet;
const waits = (reason: string, state = "waiting") => ({ entrance: { state, address: null, reason } });

test("what stands between a phone and this computer is said, one thing at a time", () => {
  expect(phonesText(doc("online"))).toBeNull();
  expect(phonesText(doc("online", { enabled: false, ...waits("", "off") }))).toBeNull();
  expect(phonesText(doc("needs_login"))!.todo).toBeTruthy();
  expect(phonesText(doc("online", waits("firewall")))!.allow).toBe(true);
  expect(phonesText(doc("online", waits("ports_taken", "error")))!.todo).toContain("47620");
  expect(phonesText(doc("offline", waits("tailscale")))!.tone).toBe("wait");
});
