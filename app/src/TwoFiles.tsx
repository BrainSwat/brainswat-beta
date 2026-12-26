// Two versions of one file beside nothing else, where there is no patch to read: loaded when one is looked at.
import { MultiFileDiff } from "@pierre/diffs/react";
import { useMemo } from "react";
import { LOOK, speaks } from "./PatchView";

export default function TwoFiles({ path, was, now, theme }: { path: string; was: string; now: string; theme: "system" | "light" | "dark" }) {
  const of = (contents: string) => ({ name: path, contents, ...(speaks(path) ? {} : { lang: "text" as const }) });
  const [oldFile, newFile] = useMemo(() => [of(was), of(now)] as const, [path, was, now]);
  const options = useMemo(() => ({ theme: { light: "pierre-light", dark: "pierre-dark" }, themeType: theme, diffStyle: "unified" as const, disableFileHeader: true, diffIndicators: "bars" as const, overflow: "wrap" as const, unsafeCSS: LOOK }), [theme]);
  return <MultiFileDiff oldFile={oldFile} newFile={newFile} options={options} />;
}
