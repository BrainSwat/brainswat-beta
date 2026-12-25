// Loaded into one start of DeepSeek Harness by the Worker (adapters/dsh_adapter.py): asks the harness for the balance of
// the account its runs are billed to, prints one line and ends the process. The harness resolves its own credential and
// sends it; what is printed is amounts or a fixed word, never a key, a token or an error text.
export const name = "bswat-balance";

const MAX_ANSWER = 65536;

async function ask(ctx, { api, platform, version, timeoutMs }) {
  await ctx.get("loader")?.await(); // the model routes and the account service connect while it loads
  const auth = ctx.get("deepseekAuth"); // not `inject`: without the service this would then never run, and never end
  const kind = auth.routeKind(ctx.get("agentDefaultModel").currentSelection().provider);
  const url = `${api}/user/balance`;
  const request = { consumer: name, accepts: [kind], billing: kind, destination: { url } };
  // Another provider, or an address of the user's own: nothing is asked, and no credential is released for it.
  if (!kind || !auth.candidates(request).length) return { state: "none" };
  if (kind === "api-key") {
    const key = await auth.authorize(request);
    if (!key) return { state: "none" };
    const answer = await fetch(url, { headers: key.headers, redirect: "error", signal: AbortSignal.timeout(timeoutMs) });
    const text = answer.ok ? await answer.text() : "";
    if (!text || text.length > MAX_ANSWER) return { state: "failed" };
    const said = JSON.parse(text);
    return { state: "key", available: said.is_available, amounts: said.balance_infos.map((one) => [one.currency, one.total_balance]) };
  }
  const account = ctx.get("deepseekAccount");
  const view = await account?.getState();
  if (view?.status !== "credential-stored" || new URL(view.links.topUpUrl).origin !== platform) return { state: "none" };
  const said = await account.getBalance({ version, locale: "en", timezoneOffsetSeconds: new Date().getTimezoneOffset() * -60 });
  if (said === null) return { state: "none" }; // DeepSeek refused the sign-in and the harness removed it
  if (said.status !== "ready") return { state: "failed" };
  return { state: "account", amounts: [...said.value, ...said.bonusWallets].map((one) => [one.currency, one.balance]) };
}

export function apply(ctx, config) {
  // Not awaited: the harness waits for this function before it counts as loaded.
  void ask(ctx, config).catch(() => ({ state: "failed" })).then((said) => {
    process.stdout.write(`${JSON.stringify({ type: name, ...said })}\n`, () => ctx.get("appExit")(0));
  });
}
