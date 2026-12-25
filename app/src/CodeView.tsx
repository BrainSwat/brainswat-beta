// A whole file with its language's colours: loaded, like the changes, when one is looked at for the first time.
import { File } from "@pierre/diffs/react";
import { useMemo } from "react";
import { LOOK, speaks } from "./PatchView";

export default function CodeView({ path, text, theme }: { path: string; text: string; theme: "system" | "light" | "dark" }) {
  const file = useMemo(() => ({ name: path, contents: text, ...(speaks(path) ? {} : { lang: "text" as const }) }), [path, text]);
  const options = useMemo(() => ({ theme: { light: "pierre-light", dark: "pierre-dark" }, themeType: theme, disableFileHeader: true, overflow: "wrap" as const, unsafeCSS: LOOK }), [theme]);
  return <File file={file} options={options} />;
}
