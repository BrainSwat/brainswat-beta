export type Lang = "zh" | "en";

const stored = localStorage.getItem("bswat-lang");
export let lang: Lang = stored === "zh" || stored === "en" ? stored : navigator.language.startsWith("zh") ? "zh" : "en";

/** Both languages side by side at the place of use, so neither can be forgotten. */
export const T = (zh: string, en: string): string => (lang === "zh" ? zh : en);

/** The language as the browser knows it, for the page itself and for dates. */
export const locale = (): string => (lang === "zh" ? "zh-CN" : "en");

const watching = new Set<() => void>();
/** Calls `draw` whenever the language changes, until the returned function is called. */
export function watchLang(draw: () => void): () => void {
  watching.add(draw);
  return () => void watching.delete(draw);
}

/** App draws itself again and everything in it follows; what the server says in words is read again where `lang` is
    a dependency. The page is not loaded again, so the operator stays where they were, with what they were typing. */
export function setLang(next: Lang): void {
  localStorage.setItem("bswat-lang", next);
  speak(next);
}
/** The other windows change with it. */
export const followLang = (): void => window.addEventListener("storage", (e) => { if (e.key === "bswat-lang" && (e.newValue === "zh" || e.newValue === "en")) speak(e.newValue); });
function speak(next: Lang): void {
  lang = next;
  document.documentElement.lang = locale();
  watching.forEach((draw) => draw());
}

const TIME = { hour: "2-digit", minute: "2-digit", hour12: false } as const, DAY = { month: "numeric", day: "numeric" } as const;
// Making a formatter takes far longer than using it, and a long conversation shows hundreds of times: they are kept until the
// language or the time zone of the computer changes.
let made = { key: "", time: new Intl.DateTimeFormat(), day: new Intl.DateTimeFormat() };
function say(what: "time" | "day", at: Date): string {
  if (Number.isNaN(at.getTime())) return "Invalid Date";
  const key = `${locale()} ${new Date().getTimezoneOffset()}`;
  if (made.key !== key) made = { key, time: new Intl.DateTimeFormat(locale(), TIME), day: new Intl.DateTimeFormat(locale(), DAY) };
  return made[what].format(at);
}
const isToday = (at: Date) => at.toDateString() === new Date().toDateString();
export function clock(iso: string | null | undefined): string {
  if (!iso) return "";
  const at = new Date(iso);
  return isToday(at) ? say("time", at) : `${say("day", at)} ${say("time", at)}`;
}
/** Where there is little room: the time today, the date of another day. */
export function shortClock(iso: string | null | undefined): string {
  const at = iso ? new Date(iso) : null;
  return at && !isToday(at) ? say("day", at) : clock(iso);
}
