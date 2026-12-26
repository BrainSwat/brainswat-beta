import { useEffect, useState } from "react";

type Qr = { addData: (text: string) => void; make: () => void; getModuleCount: () => number; isDark: (row: number, col: number) => boolean };
declare global { interface Window { qrcode?: (type: number, level: string) => Qr } }

export function QrCode({ text, label }: { text: string; label: string }) {
  const [ready, setReady] = useState(Boolean(window.qrcode));
  useEffect(() => {
    if (window.qrcode) return;
    const script = Object.assign(document.createElement("script"), { src: "/js/vendor-qrcode.js", onload: () => setReady(true) });
    document.head.append(script);
  }, []);
  if (!ready || !window.qrcode) return null;
  const code = window.qrcode(0, "M");
  code.addData(text);
  code.make();
  const size = code.getModuleCount();
  let path = "";
  for (let y = 0; y < size; y += 1) for (let x = 0; x < size; x += 1) if (code.isDark(y, x)) path += `M${x} ${y}h1v1h-1z`;
  return <svg className="qr" viewBox={`-3 -3 ${size + 6} ${size + 6}`} role="img" aria-label={label} shapeRendering="crispEdges"><rect x="-3" y="-3" width="100%" height="100%" fill="#fff" /><path d={path} fill="#000" /></svg>;
}
