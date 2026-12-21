/* Topology Studio · F76 memory in the project's Settings: the operator's preferences (for all projects) and this
 * project's notes, each with who wrote it and where it came from; add, edit, delete and move between the layers.
 * Classic script sharing the global scope; load order is set in index.html. Everything shown comes from
 * GET /api/live/projects/{id}/memory (read when the block is drawn and after each action, never on a timer).
 * A Brain writes the notes too, so their text is only ever inserted escaped. */

const MEMORY_SCOPES = ["service", "project"];
const memoryState = { projectId: null, data: null, error: null, editing: null, busy: false, loading: false };

/** "12-21", with the year when it is not this one. */
function memoryDate(iso, now = new Date()) {
  const date = new Date(iso);
  if (!iso || Number.isNaN(date.getTime())) return "";
  const day = `${String(date.getMonth() + 1).padStart(2, "0")}-${String(date.getDate()).padStart(2, "0")}`;
  return date.getFullYear() === now.getFullYear() ? day : `${date.getFullYear()}-${day}`;
}

/** One line for the project's first screen: how many notes each layer holds. */
function memoryRowText(projectId) {
  if (!appState.live.connected) return t("brainChat.statusDisconnected");
  if (memoryState.projectId !== projectId || (!memoryState.data && !memoryState.error)) return t("memory.loading");
  if (!memoryState.data) return t("memory.loadFailed", { reason: memoryState.error });
  const count = (scope) => (memoryState.data[scope] || []).length;
  return count("service") + count("project") ? t("memory.row", { service: count("service"), project: count("project") }) : t("memory.rowNone");
}

/** Who wrote it, when, and the conversation it came from. */
function memoryNoteMetaHtml(note, projectId) {
  const who = note.author === "operator" ? t("memory.byYou") : t("memory.byBrain", { name: note.author_name || note.author || "" });
  const parts = [esc(who), esc(memoryDate(note.updated_at))];
  const source = note.source;
  if (source?.conversation_id) {
    const label = esc(t("memory.fromChat", { title: source.title || "" }));
    // Another project's conversation cannot be opened from here: say where the note came from, without a link.
    parts.push(source.project_id === projectId
      ? `<button type="button" class="memory-source" data-act="source" data-conversation-id="${esc(source.conversation_id)}">${label}</button>`
      : label);
  }
  return parts.filter(Boolean).join(" · ");
}

function memoryFormHtml(scope, note, maxChars) {
  return `
    <form class="memory-form" data-scope="${esc(scope)}" data-note-id="${esc(note?.note_id || "")}" novalidate>
      <textarea class="textarea" name="text" maxlength="${Number(maxChars) || 200}" rows="3"
        placeholder="${esc(t(`memory.placeholder.${scope}`))}" aria-label="${esc(t(`memory.layer.${scope}`))}">${esc(note?.text || "")}</textarea>
      <div class="text-xs post-merge-error" role="alert"></div>
      <div class="timer-rule-actions">
        <button type="submit" class="btn btn-primary btn-xs">${esc(t("memory.save"))}</button>
        <button type="button" class="btn btn-secondary btn-xs" data-act="cancel">${esc(t("memory.cancel"))}</button>
        <span class="muted text-xs">${esc(t("memory.maxChars", { count: Number(maxChars) || 200 }))}</span>
      </div>
    </form>`;
}

function memoryNoteHtml(note, scope, { disabled, projectId }) {
  const off = disabled ? "disabled" : "";
  const move = scope === "project" ? "promote" : "demote";
  return `
    <li class="timer-rule memory-note" data-note-id="${esc(note.note_id)}" data-scope="${esc(scope)}">
      <div class="memory-note-text">${esc(note.text)}</div>
      <div class="muted text-xs timer-rule-meta">${memoryNoteMetaHtml(note, projectId)}</div>
      ${note.suggestion === "pending" ? `<div class="text-xs memory-suggestion" role="status">${esc(t("memory.suggested"))}</div>` : ""}
      <div class="timer-rule-actions">
        <button type="button" class="btn btn-secondary btn-xs" data-act="edit" ${off}>${esc(t("memory.edit"))}</button>
        <button type="button" class="btn btn-secondary btn-xs" data-act="delete" ${off}>${esc(t("memory.delete"))}</button>
        <button type="button" class="btn btn-secondary btn-xs" data-act="${move}" ${off}>${esc(t(`memory.${move}`))}</button>
        ${note.suggestion === "pending" ? `<button type="button" class="btn btn-secondary btn-xs" data-act="keep" ${off}>${esc(t("memory.keep"))}</button>` : ""}
      </div>
    </li>`;
}

function memoryLayerHtml(scope, state) {
  const data = state.data;
  const notes = data[scope] || [];
  const limit = Number(data.limits?.[scope]) || 0;
  const editing = state.editing;
  const disabled = Boolean(state.busy || editing);
  const options = { disabled, projectId: state.projectId };
  const rows = notes.map((note) => (editing?.noteId === note.note_id
    ? `<li class="timer-rule is-editing">${memoryFormHtml(scope, note, data.max_chars)}</li>`
    : memoryNoteHtml(note, scope, options))).join("");
  const adding = editing && !editing.noteId && editing.scope === scope;
  const full = notes.length >= limit;
  return `
    <div class="memory-layer" data-scope="${esc(scope)}">
      <div class="memory-layer-head">
        <span class="memory-layer-name">${esc(t(`memory.layer.${scope}`))}</span>
        <span class="muted text-xs">${esc(t("memory.count", { count: notes.length, limit }))}</span>
      </div>
      <div class="muted text-xs memory-layer-desc">${esc(t(`memory.desc.${scope}`))}</div>
      ${notes.length ? `<ul class="timer-rule-list">${rows}</ul>` : (adding ? "" : `<div class="muted text-xs memory-empty">${esc(t(`memory.empty.${scope}`))}</div>`)}
      ${adding ? memoryFormHtml(scope, null, data.max_chars)
    : `<button type="button" class="btn btn-secondary btn-xs" data-act="add" ${disabled || full ? "disabled" : ""} ${full ? `title="${esc(t("memory.fullHint", { limit }))}"` : ""}>${esc(t("memory.add"))}</button>`}
    </div>`;
}

/** The whole block, from what the Broker said. Pure, so the tests can read every state. */
function memoryBlockHtml(state, { connected = true } = {}) {
  let body;
  if (!connected) body = `<div class="muted text-xs" role="status">${esc(t("brainChat.statusDisconnected"))}</div>`;
  else if (state?.error) body = `<div class="text-xs post-merge-error" role="alert">${esc(t("memory.loadFailed", { reason: state.error }))}</div>`;
  else if (!state?.data) body = `<div class="muted text-xs" role="status">${esc(t("memory.loading"))}</div>`;
  else body = MEMORY_SCOPES.map((scope) => memoryLayerHtml(scope, state)).join("");
  return `
    <div id="memory-block" class="info-card memory-block" data-project-id="${esc(state?.projectId || "")}">
      <div class="form-label">${esc(t("memory.title"))}</div>
      <div class="muted text-xs" style="margin:-2px 0 6px">${esc(t("memory.desc"))}</div>
      ${body}
    </div>`;
}

async function refreshMemory(projectId) {
  memoryState.loading = true;
  try {
    const data = await apiFetch(`/api/live/projects/${encodeURIComponent(projectId)}/memory`, { cache: "no-store" });
    if (memoryState.projectId !== projectId) return;
    memoryState.data = data;
    memoryState.error = null;
  } catch (err) {
    if (memoryState.projectId !== projectId) return;
    memoryState.error = err.message;
  } finally {
    if (memoryState.projectId === projectId) memoryState.loading = false;
  }
  drawMemory();
}

/** A suggestion was settled in the inbox, or a Brain's turn ended: re-read the open block (an open form stays). */
function refreshOpenMemory() {
  const slot = document.getElementById("memory-settings");
  if (!slot || !memoryState.projectId || slot.dataset.projectId !== memoryState.projectId) return;
  if (memoryState.editing || !appState.live.connected) return;
  refreshMemory(memoryState.projectId);
}

function drawMemory() {
  const slot = document.getElementById("memory-settings");
  if (!slot || slot.dataset.projectId !== memoryState.projectId) return;
  const row = document.getElementById("project-memory-row");
  if (row) row.textContent = memoryRowText(memoryState.projectId);
  slot.innerHTML = memoryBlockHtml(memoryState, { connected: Boolean(appState.live.connected) });
  if (memoryState.editing) slot.querySelector("form textarea")?.focus?.();
}

async function memoryAction(fn) {
  if (memoryState.busy) return;
  memoryState.busy = true;
  drawMemory();
  try {
    await fn();
  } catch (err) {
    showToast(t("memory.actionFailed", { message: err.message }), "error");
  } finally {
    memoryState.busy = false;
    await refreshMemory(memoryState.projectId);
    // A settled suggestion leaves the inbox too.
    if (typeof refreshLiveSnapshot === "function") refreshLiveSnapshot({ silent: true });
  }
}

/** Draw the block into its slot in the project's Settings and wire it. A redraw of the same project keeps an
 *  open form (live updates redraw the inspector); opening another project reads its notes. */
function renderMemory(slot, projectId, previousBlock) {
  if (!slot) return;
  slot.dataset.projectId = projectId;
  if (memoryState.projectId !== projectId) {
    Object.assign(memoryState, { projectId, data: null, error: null, editing: null, busy: false, loading: false });
  }
  const reopened = previousBlock?.dataset.projectId !== projectId;
  if (projectId && appState.live.connected && !memoryState.loading
      && (reopened || (!memoryState.data && !memoryState.editing))) {
    if (reopened && !memoryState.editing) memoryState.error = null;
    refreshMemory(projectId);
  }
  if (previousBlock?.dataset.projectId === projectId && memoryState.editing && previousBlock.querySelector("form")) {
    slot.append(previousBlock); // a note being typed survives the inspector's redraw
  } else {
    drawMemory();
  }
  if (slot.dataset.memoryBound) return;
  slot.dataset.memoryBound = "1";
  const base = "/api/live/memory/";
  slot.addEventListener("click", (event) => {
    const button = event.target.closest?.("button[data-act]");
    if (!button || button.disabled) return;
    const act = button.dataset.act;
    const row = button.closest("[data-note-id]");
    const noteId = row?.dataset.noteId || "";
    const scope = button.closest("[data-scope]")?.dataset.scope || "";
    const note = (memoryState.data?.[scope] || []).find((item) => item.note_id === noteId);
    const post = (path, body) => apiFetch(`${base}${encodeURIComponent(noteId)}/${path}`, { method: "POST", body: JSON.stringify(body || {}) });
    if (act === "add") {
      memoryState.editing = { scope, noteId: null };
      drawMemory();
    } else if (act === "edit" && note) {
      memoryState.editing = { scope, noteId };
      drawMemory();
    } else if (act === "cancel") {
      memoryState.editing = null;
      drawMemory();
    } else if (act === "source") {
      if (typeof focusChatConversation === "function") focusChatConversation(button.dataset.conversationId);
    } else if (act === "delete" && note) {
      if (!confirm(t("memory.deleteConfirm"))) return;
      memoryAction(async () => {
        await apiFetch(`${base}${encodeURIComponent(noteId)}`, { method: "DELETE" });
        showToast(t("memory.deleted"), "success");
      });
    } else if (act === "promote" && note) {
      memoryAction(async () => {
        await post("promote");
        showToast(t("memory.promoted"), "success");
      });
    } else if (act === "demote" && note) {
      memoryAction(async () => {
        await post("demote", { project_id: memoryState.projectId });
        showToast(t("memory.demoted"), "success");
      });
    } else if (act === "keep" && note) {
      memoryAction(async () => {
        await post("keep");
        showToast(t("memory.kept"), "success");
      });
    }
  });
  slot.addEventListener("submit", (event) => {
    event.preventDefault();
    const form = event.target;
    const error = form.querySelector(".post-merge-error");
    const text = form.elements.namedItem("text").value.trim();
    if (!text) {
      error.textContent = t("memory.needText");
      return;
    }
    if (form.dataset.saving) return;
    form.dataset.saving = "true";
    error.textContent = "";
    const noteId = form.dataset.noteId;
    const save = noteId
      ? apiFetch(`${base}${encodeURIComponent(noteId)}`, { method: "PATCH", body: JSON.stringify({ text }) })
      : apiFetch(`/api/live/projects/${encodeURIComponent(memoryState.projectId)}/memory`, {
        method: "POST", body: JSON.stringify({ scope: form.dataset.scope, text }),
      });
    save.then(async () => {
      memoryState.editing = null;
      showToast(t("memory.saved"), "success");
      await refreshMemory(memoryState.projectId);
    }, (err) => {
      error.textContent = err.message; // the form keeps what was typed
    }).finally(() => { delete form.dataset.saving; });
  });
}
