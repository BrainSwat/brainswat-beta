import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { App } from "./App";
import { followLang, locale } from "./i18n";
import { followSight } from "./sight";
import { followTheme } from "./Theme";
import "./tokens.css";
import "./controls.css";
import "./app.css";
import "./shell.css";
import "./canvas.css";
import "./link.css";
import "./chat.css";
import "./sheet.css";
import "./review.css";
import "./middle.css";
import { Sure } from "./controls";
import { ToastProvider } from "./ui";
import { noteError } from "./api";

window.addEventListener("error", (e) => noteError(e.message));
window.addEventListener("unhandledrejection", (e) => noteError(String((e.reason as Error)?.message ?? e.reason)));

followLang();
followTheme();
followSight();
document.documentElement.lang = locale();
createRoot(document.getElementById("root")!).render(<StrictMode><ToastProvider><App /><Sure /></ToastProvider></StrictMode>);
