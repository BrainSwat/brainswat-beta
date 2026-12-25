// How a changed file is named, wherever one is: its folder in grey, and how many lines came and went.
export const Num = ({ add, del }: { add: number; del: number }) => <span className="num">{add > 0 && <b>+{add}</b>}{del > 0 && <i>−{del}</i>}</span>;
export function Path({ path }: { path: string }) { const at = path.lastIndexOf("/") + 1; return <span className="path"><i>{path.slice(0, at)}</i>{path.slice(at)}</span>; }
