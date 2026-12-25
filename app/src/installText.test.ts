import { beforeAll, expect, test, vi } from "vitest";

let words: typeof import("./installText");
beforeAll(async () => {
  Object.assign(globalThis, { localStorage: { getItem: () => "en", setItem: () => undefined }, navigator: { language: "en", userAgent: "", platform: "" } });
  vi.resetModules();
  words = await import("./installText");
});
const text = (summary: string, log = "") => words.installFailure(summary, log, "npm install -g thing").text;

test("a failed installation says what to do, not an exit code", () => {
  expect(text("failed: exit 6", "curl: (6) Could not resolve host: claude.ai")).toMatch(/network or proxy/);
  expect(text("failed: exit 1", "npm error code ENOTFOUND\nnpm error network request to https://registry.npmjs.org failed")).toMatch(/^npm's download site.*network or proxy/);
  expect(text("failed: exit 1", "npm error code ENOSPC\nnpm error nospc no space left on device")).toMatch(/disk/);
  expect(text("failed: exit 22", "curl: (22) The requested URL returned error: 403")).toMatch(/403/);
  expect(text("failed: exit 243", "npm error code EACCES\nnpm error path /usr/lib/node_modules")).toContain("npm install -g thing");
  expect(text("missing_prerequisite: npm not on PATH")).toMatch(/Node\.js.*nodejs\.org/);
  expect(text("missing_prerequisite: curl not on PATH")).toMatch(/curl/);
  expect(text("installed_not_on_path: restart Worker or add codex to PATH")).toMatch(/Restart/);
});

test("an installation says which part it is at, a computer that says nothing gets the general words", () => {
  const steps = [null, { step: "node", percent: 0 }, { step: "node", percent: 45, mb: 38 }, { step: "unpack" }, { step: "install" }];
  expect(steps.map((now) => words.installStep(now))).toEqual(["Installing; this can take a few minutes…", "Getting Node.js…", "Getting Node.js (38 MB)… 45%", "Unpacking Node.js…", "Installing; this can take a few minutes…"]);
  expect(words.installStep({ step: "install" }, true)).toMatch(/^Updating/);
});

test("a Node.js that did not come says why, and the way without it", () => {
  const failed = (reason: string, detail = "x") => words.installFailure(`no_node: ${reason}: BrainSwat could not get Node.js. ${detail}`, "", "npm install");
  expect(failed("network").link).toContain("nodejs.org");
  expect(failed("network").text).toMatch(/cannot be reached.*Or install Node\.js from nodejs\.org yourself/);
  expect(failed("network", "certificate verify failed").said).toBe("BrainSwat could not get Node.js. certificate verify failed");
  expect(failed("checksum").text).toMatch(/checksum/);
  expect(failed("disk", "[Errno 28] No space left on device").text).toMatch(/disk is full/);
  expect(failed("something_new").text).toMatch(/not right/);
});

test("with BrainSwat's own Node.js nobody is sent to a terminal", () => {
  const own = "npm install -g --prefix C:\\Users\\me\\AppData\\Local\\BrainSwat\\app\\data\\local_worker\\tools\\node\\npm thing";
  const says = (summary: string, log = "") => words.installFailure(summary, log, own).text;
  expect(says("failed: exit 1", "npm error code EPERM\nnpm error syscall rename")).toMatch(/antivirus/);
  expect(says("failed: installer timed out")).not.toMatch(/terminal/);
});

test("the end of the output is kept as it was, without colours; an unknown reason leads to it", () => {
  const failure = words.installFailure("failed: exit 3", "one\n\n\u001b[31mSomething odd\u001b[0m\n", "x", true);
  expect(failure.said).toBe("one\nSomething odd");
  expect(failure.text).toMatch(/update/);
});

test("npm's reason is found and shown although a long trace follows it", () => {
  const trace = ["npm error     at ClientRequest.<anonymous> (/x/npm/node_modules/minipass-fetch/lib/index.js:130:14)", "npm error     at emitErrorEvent (node:_http_client:115:11)",
    "npm error     at onSocketNT (node:_http_client:1217:5) {", "npm error   code: 'ECONNREFUSED',", "npm error   errno: 'ECONNREFUSED',", "npm error   syscall: 'connect',",
    "npm error   address: '127.0.0.1',", "npm error   port: 8699,", "npm error   type: 'system',", "npm error   requiredBy: '.'", "npm error }", "npm error",
    "npm error If you are behind a proxy, please make sure that the 'proxy' config is set properly.  See: 'npm help config'", "npm error A complete log of this run can be found in: /x/debug-0.log"];
  const reason = ["npm error code ECONNREFUSED", "npm error syscall connect", "npm error errno ECONNREFUSED", "npm error FetchError: request to https://registry.npmjs.org/thing failed, reason: connect ECONNREFUSED 127.0.0.1:8699"];
  const failure = words.installFailure("failed: exit 1", [...reason, ...trace].join("\n"), "npm install -g thing");
  expect(failure.text).toMatch(/network or proxy/);
  expect(failure.said).toContain("FetchError: request to https://registry.npmjs.org/thing failed");
  expect(failure.said).not.toMatch(/ at |requiredBy|complete log/);
});
