import { expect, it, vi } from "vitest";

vi.stubGlobal("localStorage", { getItem: () => "en", setItem: () => undefined });
vi.stubGlobal("window", { addEventListener: () => undefined });
const { openCommand } = await import("./LetIn");

it("the command that lets others in opens the same BrainSwat, not an empty one", () => {
  expect(openCommand({ instance: null, port: 8451, data_dir: "/home/me/ma-data" }, "192.0.2.7")).toBe(
    "bswat service install --port 8451 --data-dir /home/me/ma-data --network-mode lan --host 192.0.2.7 --public-url http://192.0.2.7:8451");
  expect(openCommand({ instance: null, port: 8443, data_dir: "C:\\Users\\Me You\\data" }, "x")).toContain('--data-dir "C:\\Users\\Me You\\data" ');
});
