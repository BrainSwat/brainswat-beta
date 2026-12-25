// One file's changes with its language's colours. A part of its own, loaded when changes are looked at for the first time; each
// language is another. It colours without WebAssembly, which the page's Content-Security-Policy does not allow.
import { getFiletypeFromFileName, i18n, parsePatchFiles } from "@pierre/diffs";
import { FileDiff } from "@pierre/diffs/react";
import { useMemo } from "react";
import { lang } from "./i18n";
import { bundledLanguages } from "./languages";

let told = "";
export const LOOK = ":host{--diffs-font-family:var(--mono)!important;--diffs-font-size:12px;--diffs-line-height:20px;--diffs-dark-bg:#191918!important;--diffs-light-bg:#ffffff!important}";

/** Whether its language is one the build brings. */
export const speaks = (name: string): boolean => Object.hasOwn(bundledLanguages, getFiletypeFromFileName(name));

export default function PatchView({ patch, split, theme }: { patch: string; split: boolean; theme: "system" | "light" | "dark" }) {
  if (told !== lang) {
    told = lang;
    i18n.set(lang === "zh" ? { locale: "zh", messages: { unmodifiedLines: "{count, plural, other {# 行没有改动}}", expandAll: "全部展开", noNewlineAtEndOfFile: "文件末尾没有换行" } } : { locale: "en", messages: {} });
  }
  const file = useMemo(() => {
    const read = parsePatchFiles(patch).flatMap((p) => p.files)[0]!;
    return speaks(read.name) ? read : { ...read, lang: "text" as const };
  }, [patch]);
  const options = useMemo(() => ({ theme: { light: "pierre-light", dark: "pierre-dark" }, themeType: theme, diffStyle: split ? "split" as const : "unified" as const,
    disableFileHeader: true, diffIndicators: "bars" as const, overflow: "wrap" as const, unsafeCSS: LOOK }), [split, theme]);
  return <FileDiff fileDiff={file} options={options} />;
}
