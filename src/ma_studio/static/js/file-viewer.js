/* Topology Studio · File viewer and project files (F64). One window shows a file of a task (before / after) or of a
 * project's branch; the bytes come from /api/live/files/*, which decides what a file may do in the browser.
 * Classic script sharing the global scope; load order is set in index.html. */

const FILE_PAGE_MODES = ["offline", "static", "online"];

const fileViewerState = {
  open: false,
  source: null, // { projectId, taskId, attemptNo, path, oldPath, status } or { projectId, ref, path }
  side: "after",
  mode: "offline", // of a web page; back to this each time a file is opened
  info: null,
  error: "",
  seq: 0,
  list: [], // the files "previous" and "next" step through
  returnFocus: null,
};

const projectFilesState = { open: false, projectId: "", ref: "integration", folder: "", data: null, error: "", loading: false, seq: 0 };

/** The same suffixes as ma_core/file_preview.py; used only to decide which rows get a preview button. */
const FILE_KIND_SUFFIXES = {
  image: "png jpg jpeg gif webp avif bmp ico svg", pdf: "pdf", page: "html htm", markdown: "md markdown",
  audio: "mp3 wav ogg oga m4a flac aac", video: "mp4 m4v webm mov ogv", office: "docx doc xlsx xls pptx ppt odt ods odp rtf",
};

function fileKindOf(path) {
  const name = String(path || "").split("/").pop();
  const suffix = name.includes(".") ? name.split(".").pop().toLowerCase() : "";
  return Object.keys(FILE_KIND_SUFFIXES).find((kind) => FILE_KIND_SUFFIXES[kind].split(" ").includes(suffix)) || "other";
}

function fileSizeText(bytes) {
  const n = Number(bytes) || 0;
  if (n < 1024) return `${n} B`;
  return n < 1024 * 1024 ? `${(n / 1024).toFixed(1)} KB` : `${(n / 1024 / 1024).toFixed(1)} MB`;
}

function fileUrl(what, source, side, extra = {}) {
  const q = new URLSearchParams({ project_id: source.projectId });
  if (source.taskId) {
    q.set("task_id", source.taskId);
    if (source.attemptNo !== null && source.attemptNo !== undefined) q.set("attempt_no", String(source.attemptNo));
    q.set("side", side);
  } else {
    q.set("ref", source.ref || "integration");
  }
  q.set("path", extra.path || (side === "before" && source.oldPath ? source.oldPath : source.path));
  Object.entries(extra).forEach(([key, value]) => { if (key !== "path") q.set(key, value); });
  return `/api/live/files/${what}?${q.toString()}`;
}

/** The sides of a file there are: an added file has no "before", a deleted one no "after". */
function fileSides(source) {
  if (!source?.taskId) return ["after"];
  if (source.status === "A" || source.status === "C") return ["after"];
  return source.status === "D" ? ["before"] : ["before", "after"];
}

/** A picture's address in a Markdown file of the project, or null for one the viewer does not load. */
function fileMarkdownImage(source, side) {
  const own = side === "before" && source.oldPath ? source.oldPath : source.path;
  return (url) => {
    if (/^[a-z][a-z0-9+.-]*:/i.test(url) || url.startsWith("//") || url.startsWith("#")) return null;
    let name = url.split(/[?#]/)[0];
    try { name = decodeURIComponent(name); } catch { return null; }
    const parts = name.startsWith("/") ? [] : own.split("/").slice(0, -1);
    for (const part of name.split("/")) {
      if (part === "..") { if (!parts.length) return null; parts.pop(); }
      else if (part && part !== ".") parts.push(part);
    }
    const path = parts.join("/");
    return fileKindOf(path) === "image" ? fileUrl("raw", source, side, { path }) : null;
  };
}

/** What shows the file itself. Nothing of the file is put into Studio's own page except escaped text. */
function fileContentHtml(source, side, info, mode) {
  const raw = esc(fileUrl("raw", source, side));
  const name = esc(source.path);
  const note = (key, params) => `<div class="fv-note">${esc(t(key, params))}</div>`;
  if (info.kind === "symlink" || info.kind === "lfs") return note(`files.${info.kind}`);
  if (info.too_large) return note("files.tooLarge", { size: fileSizeText(info.size), limit: fileSizeText(info.limit) });
  if (info.kind === "image") return `<div class="fv-image"><img src="${raw}" alt="${name}" data-fv-media></div>`;
  if (info.kind === "pdf") return `<iframe class="fv-frame" src="${raw}" title="${name}"></iframe>`;
  if (info.kind === "office") {
    if (info.converted) return `<iframe class="fv-frame" src="${esc(fileUrl("office", source, side))}" title="${name}"></iframe>`;
    if (info.reason && info.reason !== "not_connected") return note(`files.office.${["timeout", "busy"].includes(info.reason) ? info.reason : "failed"}`);
    return `<div class="fv-note"><p>${esc(t("files.office.needed"))}</p><button type="button" class="btn btn-secondary btn-sm" data-fv-integrations>${esc(t("files.office.openIntegrations"))}</button></div>`;
  }
  if (info.kind === "audio") return `<audio controls preload="metadata" src="${raw}" data-fv-media></audio>`;
  if (info.kind === "video") return `<video controls playsinline preload="metadata" src="${raw}" data-fv-media></video>`;
  if (info.kind === "page") {
    const sandbox = mode === "static" ? "" : "allow-scripts";
    return `<iframe class="fv-frame fv-page" sandbox="${sandbox}" referrerpolicy="no-referrer" src="${esc(fileUrl("page", source, side, { mode }))}" title="${name}"></iframe>`;
  }
  if (info.kind === "markdown") return `<div class="fv-text md-body">${renderMarkdown(info.text, { image: fileMarkdownImage(source, side) })}</div>`;
  if (info.kind === "text") return `<pre class="fv-text fv-plain">${esc(info.text)}</pre>`;
  return note("files.noPreview");
}

function filePageNotes(info, mode) {
  const notes = [];
  if (info.external && mode !== "online") notes.push(t("files.pageExternal"));
  if (info.missing?.length) notes.push(t("files.pageMissing", { files: info.missing.join(t("chat.listSep")) }));
  if (mode === "online") notes.push(t("files.pageOnlineNote"));
  return notes;
}

/** The whole window body; pure, so the tests can read it without a browser. */
function fileViewerHtml(s) {
  const { source, side, mode, info } = s;
  const sides = fileSides(source);
  const at = s.list.findIndex((item) => item.path === source.path && item.taskId === source.taskId);
  const compare = sides.length === 2 && s.info?.kind === "image";
  const choice = (value, label, on, attr) => `<button type="button" class="btn btn-xs ${on ? "btn-primary" : "btn-ghost"}" aria-pressed="${on}" ${attr}="${value}">${esc(label)}</button>`;
  const sideButtons = sides.length === 2
    ? `<span class="fv-group" role="group" aria-label="${esc(t("files.sideAria"))}">${compare ? choice("both", t("files.both"), side === "both", "data-fv-side") : ""}${sides.map((value) => choice(value, t(`files.${value}`), side === value, "data-fv-side")).join("")}</span>`
    : source.taskId ? `<span class="pill">${esc(t(sides[0] === "before" ? "files.deleted" : "files.added"))}</span>` : "";
  const modes = info?.kind === "page" && !info.too_large
    ? `<label class="fv-mode">${esc(t("files.modeLabel"))} <select class="select" data-fv-mode>${FILE_PAGE_MODES.map((value) => `<option value="${value}"${value === mode ? " selected" : ""}>${esc(t(`files.mode.${value}`))}</option>`).join("")}</select></label>`
    : "";
  const downloads = (side === "both" ? sides : [side]).map((value) =>
    `<a class="btn btn-secondary btn-xs" href="${esc(fileUrl("raw", source, value, { download: "true" }))}" download>${esc(side === "both" ? t(`files.download.${value}`) : t("files.downloadBtn"))}</a>`).join("");
  let body;
  if (s.error) body = `<div class="fv-note" role="alert">${esc(s.error)}</div>`;
  else if (!info) body = `<div class="fv-note">${esc(t(fileKindOf(source.path) === "office" ? "files.office.converting" : "files.loading"))}</div>`;
  else if (side === "both") {
    body = `<div class="fv-compare">${sides.map((value) => `<figure><figcaption>${esc(t(`files.${value}`))}</figcaption>${fileContentHtml(source, value, info, mode)}</figure>`).join("")}</div>`;
  } else body = fileContentHtml(source, side, info, mode);
  const notes = info?.kind === "page" && !info.too_large ? filePageNotes(info, mode) : [];
  return `
    <div class="modal-header fv-header">
      <div class="fv-title"><h2 id="fv-title" class="modal-title">${esc(source.path)}</h2>
        <p class="modal-sub">${esc([source.oldPath && source.oldPath !== source.path ? t("files.renamedFrom", { path: source.oldPath }) : "", info ? fileSizeText(info.size) : ""].filter(Boolean).join(" · "))}</p></div>
      <button type="button" class="btn-icon" data-fv-close aria-label="${esc(t("files.closeAria"))}">✕</button>
    </div>
    <div class="fv-bar">
      ${sideButtons}${modes}
      <span class="fv-spacer"></span>
      ${s.list.length > 1 && at >= 0 ? `<span class="fv-group"><button type="button" class="btn btn-ghost btn-xs" data-fv-step="-1" aria-label="${esc(t("files.prev"))}" ${at === 0 ? "disabled" : ""}>‹</button><span class="muted text-xs">${at + 1} / ${s.list.length}</span><button type="button" class="btn btn-ghost btn-xs" data-fv-step="1" aria-label="${esc(t("files.next"))}" ${at === s.list.length - 1 ? "disabled" : ""}>›</button></span>` : ""}
      ${downloads}
    </div>
    ${notes.length ? `<div class="fv-notes">${notes.map((text) => `<div>${esc(text)}</div>`).join("")}</div>` : ""}
    <div class="fv-body">${body}</div>`;
}

/** Close a window of index.html by its backdrop or Esc. Esc closes this window only, not the task drawer behind it. */
function bindFileModal(modal, close) {
  if (modal.dataset.bound) return false;
  modal.dataset.bound = "true";
  modal.addEventListener("click", (e) => { if (e.target === modal) close(); });
  modal.addEventListener("keydown", (e) => {
    if (e.key === "Escape") { e.stopPropagation(); close(); }
  });
  return true;
}

function renderFileViewer() {
  const s = fileViewerState;
  if (!s.open) return;
  const modal = document.getElementById("file-viewer");
  if (bindFileModal(modal, closeFileViewer)) {
    modal.addEventListener("click", (e) => {
      const side = e.target.closest("[data-fv-side]");
      const step = e.target.closest("[data-fv-step]");
      if (e.target.closest("[data-fv-close]")) closeFileViewer();
      else if (e.target.closest("[data-fv-integrations]")) openIntegrationsPage();
      else if (side) { s.side = side.dataset.fvSide; loadFileViewer(); }
      else if (step) {
        const at = s.list.findIndex((item) => item.path === s.source.path && item.taskId === s.source.taskId);
        const next = s.list[at + Number(step.dataset.fvStep)];
        if (next) openFileViewer(next, s.list);
      }
    });
    modal.addEventListener("change", (e) => {
      const mode = e.target.closest("[data-fv-mode]");
      if (mode) { s.mode = mode.value; renderFileViewer(); }
    });
    // A file that is not what its name says, or a format this browser lacks.
    modal.addEventListener("error", (e) => {
      if (e.target.matches?.("[data-fv-media]")) {
        (e.target.closest(".fv-image") || e.target).outerHTML = `<div class="fv-note">${esc(t("files.cannotShow"))}</div>`;
      }
    }, true);
  }
  const card = modal.firstElementChild;
  card.innerHTML = fileViewerHtml(s);
  modal.classList.remove("hidden");
  if (!modal.contains(document.activeElement) || document.activeElement === document.body) card.focus();
}

async function loadFileViewer() {
  const s = fileViewerState;
  const seq = ++s.seq;
  s.info = null;
  s.error = "";
  renderFileViewer();
  try {
    const info = await apiFetch(fileUrl("info", s.source, s.side === "before" ? "before" : "after"), { cache: "no-store" });
    if (seq !== s.seq) return;
    s.info = info;
  } catch (err) {
    if (seq !== s.seq) return;
    s.error = err?.detail?.code === "branch_cleaned" ? t("diff.branchCleaned") : t("files.loadFailed", { reason: String(err?.message || err) });
  }
  renderFileViewer();
}

function openFileViewer(source, list = []) {
  const s = fileViewerState;
  if (!s.open) s.returnFocus = document.activeElement;
  const sides = fileSides(source);
  Object.assign(s, {
    open: true, source, list, mode: "offline",
    side: sides.length === 2 && fileKindOf(source.path) === "image" ? "both" : sides[sides.length - 1],
  });
  return loadFileViewer();
}

function closeFileViewer() {
  const s = fileViewerState;
  s.open = false;
  s.seq += 1;
  const modal = document.getElementById("file-viewer");
  if (modal) {
    modal.classList.add("hidden");
    modal.firstElementChild.innerHTML = ""; // stops a playing video and a running page
  }
  s.returnFocus?.focus?.();
  s.returnFocus = null;
}

// Installed or switched on just now: the document on screen can be shown.
document.addEventListener("bswat:integrations-closed", () => {
  if (fileViewerState.open && fileViewerState.info?.kind === "office" && !fileViewerState.info.converted) loadFileViewer();
});

/** The viewer's sources for a task's changed files, from the loaded diff. */
function taskFileSources(projectId, taskId, attemptNo, files) {
  return (files || []).map((file) => ({
    projectId, taskId, attemptNo, path: file.path, oldPath: file.old_path || file.path, status: file.status,
  }));
}

/* ---------------------------------------------------------------- a run's files, in the conversation */

const runOutputsState = new Map(); // "project|run|state" -> { files, total }, or null while it is read

function runOutputsKey(projectId, runId, stamp) {
  return `${projectId}|${runId}|${stamp}`;
}

function runOutputsHtml(runId, outputs, shown = 6) {
  if (!outputs?.files?.length) return "";
  const more = outputs.total - Math.min(shown, outputs.files.length);
  return `<div class="chat-outputs"><span class="chat-meta">${esc(t("files.outputs"))}</span>${outputs.files.slice(0, shown).map((file, index) =>
    `<button type="button" class="chat-output" data-run-output="${index}" data-output-run="${esc(runId)}" title="${esc(`${file.path} · ${file.title}`)}"><span class="pill">${esc(t(`files.kind.${file.kind}`))}</span><span class="chat-output-name">${esc(file.path.split("/").pop())}</span></button>`).join("")}${
    more > 0 ? `<button type="button" class="chat-output" data-run-output="${shown}" data-output-run="${esc(runId)}">${esc(t("files.more", { count: more }))}</button>` : ""}</div>`;
}

/** Fill every run card's outputs line. Read once per state of the run; a failed read shows nothing and is tried again later. */
async function fillRunOutputs(root, projectId) {
  const slots = [...root.querySelectorAll("[data-outputs-run]")];
  await Promise.all(slots.map(async (slot) => {
    const runId = slot.dataset.outputsRun;
    const key = runOutputsKey(projectId, runId, slot.dataset.outputsStamp);
    if (!runOutputsState.has(key)) {
      runOutputsState.set(key, null);
      try {
        runOutputsState.set(key, await apiFetch(`/api/live/files/outputs?${new URLSearchParams({ project_id: projectId, run_id: runId })}`, { cache: "no-store" }));
      } catch {
        runOutputsState.delete(key);
      }
      root.querySelectorAll(`[data-outputs-run="${CSS.escape(runId)}"]`).forEach((el) => {
        el.innerHTML = runOutputsHtml(runId, runOutputsState.get(key));
        el.dataset.outputsKey = key;
      });
    } else if (slot.dataset.outputsKey !== key && runOutputsState.get(key)) {
      slot.innerHTML = runOutputsHtml(runId, runOutputsState.get(key));
      slot.dataset.outputsKey = key;
    }
  }));
}

async function openRunOutput(button) {
  const key = button.closest("[data-outputs-run]")?.dataset.outputsKey || "";
  const projectId = key.split("|")[0];
  const outputs = runOutputsState.get(key);
  const file = outputs?.files[Number(button.dataset.runOutput)];
  if (!file) return;
  const list = await outputSources(projectId, file, outputs.files);
  openFileViewer(list[Number(button.dataset.runOutput)], list);
}

/** The viewer's sources for `files` of a run. The diff of `file`'s task knows whether there is a version before, and
 * where a renamed file was. */
async function outputSources(projectId, file, files) {
  const list = files.map((item) => ({ projectId, taskId: item.task_id, attemptNo: item.attempt_no, path: item.path, status: "A" }));
  try {
    const diff = await fetchTaskDiff(file.task_id, projectId, file.attempt_no);
    const known = new Map(taskFileSources(projectId, file.task_id, file.attempt_no, diff.files).map((source) => [source.path, source]));
    return list.map((item) => (item.taskId === file.task_id && known.get(item.path)) || item);
  } catch {
    return list; // the viewer says why it cannot read the file
  }
}

/* ---------------------------------------------------------------- names in the conversation's text */

/** The tasks and files of the runs shown in `root`: { tasks: id -> run, files: path -> its newest entry, names: what a
 * text may call a file (its path or its name) -> the paths it can mean }. */
function chatMentionTargets(root) {
  const targets = { tasks: new Map(), files: new Map(), names: new Map() };
  root.querySelectorAll("[data-outputs-run]").forEach((slot) => {
    const runId = slot.dataset.outputsRun;
    (findRunAndTask(runId, "").run?.tasks || []).forEach((task) => targets.tasks.set(task.id, runId));
    const key = slot.dataset.outputsKey || "";
    (runOutputsState.get(key)?.files || []).forEach((file) => targets.files.set(file.path, { ...file, projectId: key.split("|")[0] }));
  });
  targets.files.forEach((_file, path) => {
    new Set([path, path.split("/").pop()]).forEach((name) => targets.names.set(name, [...(targets.names.get(name) || []), path]));
  });
  return targets;
}

/** Split `text` into plain strings and { name } for each known name standing on its own. In a code span (`whole`) only
 * a span that is exactly a name counts, so commands stay as they are. Pure. */
function splitMentions(text, names, whole = false) {
  if (whole) return names.includes(text.trim()) ? [{ name: text.trim() }] : [text];
  if (!names.length) return [text];
  const known = [...names].sort((a, b) => b.length - a.length).map((name) => name.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"));
  return text.split(new RegExp(`(?<![\\w./\\\\-])(${known.join("|")})(?![\\w/\\\\-]|\\.\\w)`))
    .map((part, index) => (index % 2 ? { name: part } : part)).filter((part) => part !== "");
}

/** Turn the names of this conversation's tasks and files in what was written into buttons. Safe to run again. */
function linkChatMentions(root) {
  const targets = chatMentionTargets(root);
  const names = [...targets.tasks.keys(), ...targets.names.keys()];
  if (!names.length) return;
  root.querySelectorAll(".chat-msg-brain .md-body, .chat-turn-last-body, .chat-event .md-body, .chat-event-body").forEach((body) => {
    const walker = document.createTreeWalker(body, NodeFilter.SHOW_TEXT);
    const nodes = [];
    while (walker.nextNode()) if (!walker.currentNode.parentElement.closest("pre, a, button")) nodes.push(walker.currentNode);
    nodes.forEach((node) => {
      const parts = splitMentions(node.data, names, Boolean(node.parentElement.closest("code")));
      if (parts.every((part) => typeof part === "string")) return;
      node.replaceWith(...parts.map((part) => {
        if (typeof part === "string") return part;
        const button = document.createElement("button");
        button.type = "button";
        button.className = "chat-ref";
        button.textContent = part.name;
        if (targets.tasks.has(part.name)) {
          button.dataset.chatTask = part.name;
          button.dataset.chatRun = targets.tasks.get(part.name);
          button.title = t("chat.openTask");
        } else {
          button.dataset.chatFile = part.name;
          button.title = t("files.open");
        }
        return button;
      }));
    });
  });
}

/** Open the file a text names: the integration branch's version once its task is merged, else the task's own. A name
 * several files share lists them first. */
async function openChatFile(button, root) {
  if (button.nextElementSibling?.classList.contains("chat-ref-choices")) return button.nextElementSibling.remove();
  const targets = chatMentionTargets(root);
  const paths = targets.files.has(button.dataset.chatFile) ? [button.dataset.chatFile] : targets.names.get(button.dataset.chatFile) || [];
  if (paths.length > 1) {
    const choices = document.createElement("span");
    choices.className = "chat-ref-choices";
    choices.innerHTML = paths.map((path) => `<button type="button" class="chat-output" data-chat-file="${esc(path)}">${esc(path)}</button>`).join("");
    button.after(choices);
    return undefined;
  }
  const file = targets.files.get(paths[0]);
  if (!file) return undefined;
  if (file.merged) {
    const source = { projectId: file.projectId, ref: "integration", path: file.path };
    try {
      await apiFetch(fileUrl("info", source, "after"), { cache: "no-store" });
      return openFileViewer(source);
    } catch {
      // Removed from the branch since: the task's own version is still there.
    }
  }
  return openFileViewer((await outputSources(file.projectId, file, [file]))[0]);
}

/* ---------------------------------------------------------------- project files */

function projectFilesHtml(s) {
  const crumbs = s.folder ? s.folder.split("/") : [];
  const crumbHtml = [`<button type="button" class="pf-crumb" data-pf-folder="">${esc(s.projectName || s.projectId)}</button>`,
    ...crumbs.map((name, index) => `<button type="button" class="pf-crumb" data-pf-folder="${esc(crumbs.slice(0, index + 1).join("/"))}">${esc(name)}</button>`)].join(`<span class="muted">/</span>`);
  let body;
  if (s.error) body = `<div class="fv-note" role="alert">${esc(s.error)}</div>`;
  else if (!s.data) body = `<div class="fv-note">${esc(t("files.loading"))}</div>`;
  else if (!s.data.entries.length) body = `<div class="fv-note">${esc(t("files.emptyFolder"))}</div>`;
  else {
    body = `<ul class="pf-list">${s.data.entries.map((entry) => {
      const path = s.folder ? `${s.folder}/${entry.name}` : entry.name;
      return entry.type === "folder"
        ? `<li><button type="button" class="pf-row" data-pf-folder="${esc(path)}"><span class="pf-icon" aria-hidden="true">▸</span><span class="pf-name">${esc(entry.name)}</span></button></li>`
        : `<li><button type="button" class="pf-row" data-pf-file="${esc(path)}"><span class="pf-icon" aria-hidden="true"></span><span class="pf-name">${esc(entry.name)}</span>${entry.kind !== "other" ? `<span class="pill">${esc(t(`files.kind.${entry.kind}`))}</span>` : ""}<span class="muted text-xs">${esc(fileSizeText(entry.size))}</span></button></li>`;
    }).join("")}</ul>${s.data.truncated ? `<div class="fv-note">${esc(t("files.folderTruncated", { count: s.data.entries.length }))}</div>` : ""}`;
  }
  return `
    <div class="modal-header"><div><h2 id="pf-title" class="modal-title">${esc(t("files.projectTitle"))}</h2>
      <p class="modal-sub">${esc(s.data ? t("files.branchNote", { branch: s.data.branch, commit: s.data.commit.slice(0, 8) }) : t("files.projectSub"))}</p></div>
      <button type="button" class="btn-icon" data-pf-close aria-label="${esc(t("files.closeAria"))}">✕</button></div>
    <div class="fv-bar"><nav class="pf-crumbs" aria-label="${esc(t("files.crumbsAria"))}">${crumbHtml}</nav><span class="fv-spacer"></span>
      <span class="fv-group" role="group" aria-label="${esc(t("files.refAria"))}">${["integration", "main"].map((ref) =>
        `<button type="button" class="btn btn-xs ${s.ref === ref ? "btn-primary" : "btn-ghost"}" aria-pressed="${s.ref === ref}" data-pf-ref="${ref}">${esc(t(`files.ref.${ref}`))}</button>`).join("")}</span></div>
    <div class="pf-body">${body}</div>`;
}

function renderProjectFiles() {
  const s = projectFilesState;
  if (!s.open) return;
  const modal = document.getElementById("project-files");
  if (bindFileModal(modal, closeProjectFiles)) {
    modal.addEventListener("click", (e) => {
      const folder = e.target.closest("[data-pf-folder]");
      const file = e.target.closest("[data-pf-file]");
      const ref = e.target.closest("[data-pf-ref]");
      if (e.target.closest("[data-pf-close]")) closeProjectFiles();
      else if (folder) { s.folder = folder.dataset.pfFolder; loadProjectFiles(); }
      else if (ref) { s.ref = ref.dataset.pfRef; s.folder = ""; loadProjectFiles(); }
      else if (file) {
        const list = s.data.entries.filter((entry) => entry.type === "file").map((entry) => ({
          projectId: s.projectId, ref: s.ref, path: s.folder ? `${s.folder}/${entry.name}` : entry.name,
        }));
        openFileViewer(list.find((item) => item.path === file.dataset.pfFile), list);
      }
    });
  }
  const card = modal.firstElementChild;
  card.innerHTML = projectFilesHtml(s);
  modal.classList.remove("hidden");
  if (!modal.contains(document.activeElement) || document.activeElement === document.body) card.focus();
}

async function loadProjectFiles() {
  const s = projectFilesState;
  const seq = ++s.seq;
  s.data = null;
  s.error = "";
  renderProjectFiles();
  try {
    const data = await apiFetch(`/api/live/files/tree?${new URLSearchParams({ project_id: s.projectId, ref: s.ref, folder: s.folder })}`, { cache: "no-store" });
    if (seq !== s.seq) return;
    s.data = data;
  } catch (err) {
    if (seq !== s.seq) return;
    s.error = err?.detail?.code === "no_branch" ? t("files.noBranch", { branch: err.detail.branch }) : t("files.loadFailed", { reason: String(err?.message || err) });
  }
  renderProjectFiles();
}

function openProjectFiles(projectId, projectName = "") {
  Object.assign(projectFilesState, { open: true, projectId, projectName, ref: "integration", folder: "" });
  return loadProjectFiles();
}

function closeProjectFiles() {
  projectFilesState.open = false;
  projectFilesState.seq += 1;
  document.getElementById("project-files")?.classList.add("hidden");
}
