/* Topology Studio · the prompt editor page: every card's instructions on this canvas, and what the Agents get. Classic script sharing the global scope; load order is set in index.html. */

/*
 * U40: a card's panel shows two lines of its instructions and opens this page. Text typed here is a draft until
 * "Save" (the canvas saves as a whole, so every changed card is saved together); the right side is what the Broker
 * compiles from the saved canvas, never from a draft. Everything is looked up by card id when it is needed: a save or
 * a canvas changed elsewhere replaces `appState.data`.
 */
const promptEditorState = {
  open: false,
  cardId: null,
  drafts: new Map(), // `${cardId}|base` or `${cardId}|canvas` -> { text, from } (`from`: the saved text it started from)
  saving: false,
  error: "",
  receiverId: null, // whose compiled block is on the right, when the open card is not an Agent
  preview: { agentId: null, status: "idle", text: "", error: "", seq: 0 },
  bound: false,
};

const PROMPT_FIELDS = ["base", "canvas"];

function promptCardRole(entity) {
  return entity.kind === "agent" && getCanvasAgentRoleInfo(entity).isBrain ? "brain" : "executor";
}

function promptCardDefault(entity) {
  return entity.kind === "agent" ? defaultAgentPrompt(promptCardRole(entity), entity.provider?.type) : "";
}

/** The saved text of one field as the operator reads it: an Agent that follows its role shows the role's text. */
function savedPromptText(entity, placed, field) {
  if (field === "canvas") return placed?.canvas_prompt_override || "";
  return entity.base_prompt || promptCardDefault(entity);
}

/** An Agent whose general instructions are its role's default (nothing of the operator's own). */
function promptFollowsDefault(entity, text) {
  return entity.kind === "agent" && Boolean(matchingPromptRole(text, promptCardRole(entity)));
}

/** "Default", "Customised", "Not written": what a card's general instructions are. */
function promptStatusText(entity, text = entity.base_prompt) {
  if (entity.kind === "agent") return t(promptFollowsDefault(entity, text) ? "inspAgent.promptDefault" : "inspAgent.promptCustom");
  return t(String(text || "").trim() ? "prompts.written" : "prompts.empty");
}

/** The instructions block on the first screen of every card's panel: two lines of each text and the way in. */
function promptSummaryHtml(entity, placed) {
  const base = savedPromptText(entity, placed, "base").trim();
  const canvasText = savedPromptText(entity, placed, "canvas").trim();
  const excerpt = (text) => `<div class="prompt-excerpt" title="${esc(text.slice(0, 600))}">${esc(text.slice(0, 400))}</div>`;
  return `
    <div class="inspector-prompt" id="inspector-prompt">
      <div class="inspector-prompt-head">
        <span class="form-label">${esc(t("prompts.title"))} <span class="prompt-status" id="prompt-status">${esc(promptStatusText(entity))}</span></span>
        <button type="button" id="btn-open-prompt-editor" class="btn btn-secondary btn-xs">${esc(t(isCanvasReadOnly() ? "prompts.view" : "prompts.open"))}</button>
      </div>
      ${base ? excerpt(base) : `<div class="muted text-xs">${esc(t("prompts.emptyHint"))}</div>`}
      ${canvasText ? `<div class="prompt-excerpt-label">${esc(t("prompts.canvasOnly"))}</div>${excerpt(canvasText)}` : ""}
    </div>`;
}

function bindPromptSummary(entity) {
  document.getElementById("btn-open-prompt-editor")?.addEventListener("click", () => openPromptEditor(entity.id));
}

function promptEditorPlaced(cardId) {
  return (getActiveCanvas()?.cards || []).find((card) => card.entity_id === cardId) || null;
}

/** The canvas's cards by kind, in canvas order; a card opened from the project without being placed comes too. */
function promptEditorCards() {
  const inventory = getAllInventoryMap();
  const ids = (getActiveCanvas()?.cards || []).map((card) => card.entity_id);
  if (promptEditorState.cardId && !ids.includes(promptEditorState.cardId)) ids.push(promptEditorState.cardId);
  const cards = ids.map((id) => inventory.get(id)).filter(Boolean);
  return ["agent", "project", "env"].map((kind) => ({ kind, cards: cards.filter((card) => card.kind === kind) }))
    .filter((group) => group.cards.length);
}

const promptDraftKey = (cardId, field) => `${cardId}|${field}`;

function promptEditorText(entity, placed, field) {
  return promptEditorState.drafts.get(promptDraftKey(entity.id, field))?.text ?? savedPromptText(entity, placed, field);
}

function setPromptDraft(entity, placed, field, text) {
  const key = promptDraftKey(entity.id, field);
  const saved = savedPromptText(entity, placed, field);
  if (text === saved) promptEditorState.drafts.delete(key);
  else promptEditorState.drafts.set(key, { text, from: promptEditorState.drafts.get(key)?.from ?? saved });
}

function isPromptCardDirty(cardId) {
  return PROMPT_FIELDS.some((field) => promptEditorState.drafts.has(promptDraftKey(cardId, field)));
}

/** Agents joined to this card by a line: they get its text in their compiled block. */
function promptReceivers(entity) {
  if (entity.kind === "agent") return [entity];
  const inventory = getAllInventoryMap();
  const ids = new Set();
  for (const edge of getActiveCanvas()?.edges || []) {
    if (edge.source === entity.id) ids.add(edge.target);
    if (edge.target === entity.id) ids.add(edge.source);
  }
  return [...ids].map((id) => inventory.get(id)).filter((item) => item?.kind === "agent");
}

function openPromptEditor(cardId) {
  Object.assign(promptEditorState, { open: true, cardId, error: "", receiverId: null });
  bindPromptEditor();
  document.getElementById("prompt-editor-modal")?.classList.remove("hidden");
  renderPromptEditor();
  loadPromptPreview();
  document.getElementById("inp-base-prompt")?.focus?.({ preventScroll: true });
}

function closePromptEditor() {
  if (promptEditorState.saving) return;
  if (promptEditorState.drafts.size && !confirm(t("prompts.discardConfirm"))) return;
  promptEditorState.open = false;
  promptEditorState.drafts.clear();
  promptEditorState.preview.seq += 1;
  document.getElementById("prompt-editor-modal")?.classList.add("hidden");
  renderInspector();
}

function promptEditorListHtml() {
  return promptEditorCards().map(({ kind, cards }) => `
    <div class="prompt-list-group">${esc(t(`prompts.kind.${kind}`))}</div>
    ${cards.map((entity) => {
      const placed = promptEditorPlaced(entity.id);
      const base = promptEditorText(entity, placed, "base");
      const own = entity.kind === "agent" ? !promptFollowsDefault(entity, base) : Boolean(base.trim());
      const tags = [
        isPromptCardDirty(entity.id) ? `<span class="prompt-tag is-dirty">${esc(t("prompts.unsaved"))}</span>` : "",
        own ? `<span class="prompt-tag">${esc(promptStatusText(entity, base))}</span>` : "",
        promptEditorText(entity, placed, "canvas").trim() ? `<span class="prompt-tag">${esc(t("prompts.canvasTag"))}</span>` : "",
      ].join("");
      return `<button type="button" class="prompt-list-item" data-prompt-card="${esc(entity.id)}" ${entity.id === promptEditorState.cardId ? 'aria-current="true"' : ""}>
        <span class="prompt-list-name">${esc(entity.name)}</span>${tags ? `<span class="prompt-list-tags">${tags}</span>` : ""}
      </button>`;
    }).join("")}`).join("");
}

function promptEditorFieldsHtml(entity, placed) {
  const readOnly = isCanvasReadOnly() ? "readonly" : "";
  const isAgent = entity.kind === "agent";
  return `
    <section class="prompt-field is-base">
      <div class="prompt-field-head">
        <label class="prompt-field-title" for="inp-base-prompt">${esc(t("prompts.general"))}</label>
        ${isAgent && !readOnly ? `<select id="sel-prompt-preset" class="select" aria-label="${esc(t("inspAgent.presetTitle"))}" title="${esc(t("inspAgent.presetTitle"))}">
          <option value="">${esc(t("inspAgent.presetPlaceholder"))}</option>
          <option value="brain">Brain</option>
          <option value="executor">${esc(t("inspAgent.presetExecutor"))}</option>
          <option value="reviewer">${esc(t("inspAgent.presetReviewer"))}</option>
        </select>
        <button type="button" id="btn-prompt-default" class="btn btn-secondary btn-xs">${esc(t("prompts.restoreDefault"))}</button>` : ""}
      </div>
      <div class="muted text-xs">${esc(t(`prompts.generalHint.${entity.kind}`))}</div>
      <textarea id="inp-base-prompt" class="textarea" spellcheck="false" ${readOnly} placeholder="${esc(t(isAgent ? "inspAgent.basePromptPlaceholder" : entity.kind === "project" ? "inspCard.projectPromptPlaceholder" : "inspCard.envPromptPlaceholder"))}">${esc(promptEditorText(entity, placed, "base"))}</textarea>
    </section>
    <section class="prompt-field is-canvas">
      <div class="prompt-field-head"><label class="prompt-field-title" for="inp-override-prompt">${esc(t("prompts.canvasOnly"))}</label></div>
      <div class="muted text-xs">${esc(t(placed ? "prompts.canvasHint" : "prompts.notPlaced", { canvas: getActiveCanvas()?.name || "" }))}</div>
      <textarea id="inp-override-prompt" class="textarea" spellcheck="false" ${placed ? readOnly : "disabled"} placeholder="${esc(t("inspAgent.overridePromptPlaceholder"))}">${esc(promptEditorText(entity, placed, "canvas"))}</textarea>
    </section>`;
}

/** Redraws the whole page; typing only calls `renderPromptEditorState`, so the text area keeps its caret. */
function renderPromptEditor() {
  if (!promptEditorState.open) return;
  const entity = getAllInventoryMap().get(promptEditorState.cardId);
  if (!entity) {
    const next = promptEditorCards()[0]?.cards[0];
    if (!next) return;
    promptEditorState.cardId = next.id;
    renderPromptEditor();
    loadPromptPreview();
    return;
  }
  document.getElementById("prompt-editor-fields").innerHTML = promptEditorFieldsHtml(entity, promptEditorPlaced(entity.id));
  const bindField = (id, field) => {
    const el = document.getElementById(id);
    el?.addEventListener("input", (event) => {
      setPromptDraft(entity, promptEditorPlaced(entity.id), field, event.target.value);
      renderPromptEditorState();
    });
  };
  bindField("inp-base-prompt", "base");
  bindField("inp-override-prompt", "canvas");
  const usePreset = (role) => {
    setPromptDraft(entity, promptEditorPlaced(entity.id), "base", defaultAgentPrompt(role, entity.provider?.type));
    renderPromptEditor();
  };
  document.getElementById("sel-prompt-preset")?.addEventListener("change", (event) => event.target.value && usePreset(event.target.value));
  document.getElementById("btn-prompt-default")?.addEventListener("click", () => usePreset(promptCardRole(entity)));
  renderPromptEditorState();
  renderPromptPreview();
}

/** Everything around the text areas: the card list's marks, the footer and the note over the preview. */
function renderPromptEditorState() {
  const entity = getAllInventoryMap().get(promptEditorState.cardId);
  if (!promptEditorState.open || !entity) return;
  const readOnly = isCanvasReadOnly();
  document.getElementById("prompt-editor-list").innerHTML = promptEditorListHtml();
  const dirtyCards = new Set([...promptEditorState.drafts.keys()].map((key) => key.slice(0, key.lastIndexOf("|"))));
  const overwritten = promptEditorOverwrites();
  const note = document.getElementById("prompt-editor-note");
  note.className = `text-xs prompt-editor-note${promptEditorState.error ? " is-error" : dirtyCards.size ? " is-dirty" : ""}`;
  note.textContent = promptEditorState.error
    || (readOnly ? t("core.canvasReadOnlyPhone")
      : overwritten.length ? t("prompts.changedElsewhere", { names: overwritten.join(t("common.listSep")) })
      : dirtyCards.size ? t("prompts.unsavedCount", { count: dirtyCards.size }) : t("prompts.allSaved"));
  const save = document.getElementById("btn-save-prompts");
  save.disabled = readOnly || promptEditorState.saving || !dirtyCards.size;
  save.textContent = t(promptEditorState.saving ? "prompts.saving" : "prompts.save");
  const discard = document.getElementById("btn-discard-prompt");
  discard.disabled = promptEditorState.saving;
  discard.classList.toggle("hidden", !isPromptCardDirty(entity.id));
  document.getElementById("prompt-preview-stale").classList.toggle("hidden", !dirtyCards.size);
}

/** Names of the cards whose saved text changed after their draft was started (another tab, another operator). */
function promptEditorOverwrites() {
  const inventory = getAllInventoryMap();
  const names = new Set();
  for (const [key, draft] of promptEditorState.drafts) {
    const cut = key.lastIndexOf("|");
    const entity = inventory.get(key.slice(0, cut));
    if (entity && savedPromptText(entity, promptEditorPlaced(entity.id), key.slice(cut + 1)) !== draft.from) names.add(entity.name);
  }
  return [...names];
}

/** A copy of the canvas state with the drafts in it. An Agent whose text is its role's default stores "" (B114). */
function stateWithPromptDrafts() {
  const state = JSON.parse(JSON.stringify({ ...appState.data, _computed: undefined }));
  const canvas = state.canvases.find((item) => item.id === getActiveCanvas().id);
  const entities = [...state.inventory.agents, ...state.inventory.projects, ...state.inventory.envs];
  for (const [key, { text }] of promptEditorState.drafts) {
    const cut = key.lastIndexOf("|");
    const cardId = key.slice(0, cut);
    const entity = entities.find((item) => item.id === cardId);
    const placed = canvas.cards.find((item) => item.entity_id === cardId);
    if (!entity) continue;
    if (key.slice(cut + 1) === "canvas") {
      if (placed) placed.canvas_prompt_override = text;
    } else {
      const role = promptCardRole(entity);
      entity.base_prompt = entity.kind === "agent" && matchingPromptRole(text, role) === role ? "" : text;
    }
  }
  return state;
}

async function savePromptEditor() {
  if (promptEditorState.saving || !promptEditorState.drafts.size || isCanvasReadOnly()) return;
  const sent = new Map(promptEditorState.drafts);
  Object.assign(promptEditorState, { saving: true, error: "" });
  renderPromptEditorState();
  try {
    await saveNow(stateWithPromptDrafts());
    // What was typed while the save was on its way stays a draft, now of the saved text.
    for (const [key, draft] of sent) {
      const now = promptEditorState.drafts.get(key);
      if (now?.text === draft.text) promptEditorState.drafts.delete(key);
      else if (now) now.from = draft.text;
    }
    renderAll({ forceInspector: true }); // the save replaced the state: the panel's handlers must hold the new one
    showToast(t("prompts.saved"), "success");
    loadPromptPreview();
  } catch (err) {
    promptEditorState.error = t("core.saveFailed", { message: err.message });
  } finally {
    promptEditorState.saving = false;
    const entity = getAllInventoryMap().get(promptEditorState.cardId);
    const shown = document.getElementById("inp-base-prompt")?.value;
    // An Agent saved with an empty text follows its role again: show the role's text.
    if (entity && shown !== promptEditorText(entity, promptEditorPlaced(entity.id), "base")) renderPromptEditor();
    else renderPromptEditorState();
  }
}

async function loadPromptPreview() {
  const entity = getAllInventoryMap().get(promptEditorState.cardId);
  if (!promptEditorState.open || !entity) return;
  const receivers = promptReceivers(entity);
  const receiver = receivers.find((agent) => agent.id === promptEditorState.receiverId) || receivers[0] || null;
  const seq = promptEditorState.preview.seq + 1;
  const preview = { agentId: receiver?.id || null, status: receiver ? "loading" : "none", text: "", error: "", seq };
  promptEditorState.preview = preview;
  renderPromptPreview();
  if (!receiver) return;
  try {
    await flushCanvasSave();
    const res = await apiFetch("/api/prompts/preview", {
      method: "POST", body: JSON.stringify({ canvas_id: getActiveCanvas().id, agent_ids: [receiver.id] }),
    });
    Object.assign(preview, { status: "ready", text: res.previews[0]?.compiled_markdown || "" });
  } catch (err) {
    Object.assign(preview, { status: "error", error: err.message });
  }
  if (promptEditorState.preview.seq === seq) renderPromptPreview();
}

/** The compiled block with the open card's own text marked, so it can be found in a long block. An Agent's default
 *  role text is not marked: it is most of the block and nobody here wrote it. */
function promptPreviewHtml(entity, text) {
  const placed = promptEditorPlaced(entity.id);
  const base = savedPromptText(entity, placed, "base");
  const own = [promptFollowsDefault(entity, base) ? "" : base, savedPromptText(entity, placed, "canvas")]
    .map((value) => value.trim().split(/\r?\n/).map((line) => line.trim())).filter((lines) => lines[0]);
  const lines = text.split("\n");
  const marked = new Set();
  for (const wanted of own) {
    const start = lines.findIndex((_, i) => wanted.every((line, k) => lines[i + k]?.trim() === line));
    if (start >= 0) wanted.forEach((_, k) => marked.add(start + k));
  }
  // One block per run of marked lines; the block's own edges stand for the line breaks around it.
  let html = "";
  for (let i = 0; i < lines.length;) {
    const own = marked.has(i);
    const start = i;
    while (i < lines.length && marked.has(i) === own) i += 1;
    const part = esc(lines.slice(start, i).join("\n"));
    html += own ? `<mark class="prompt-own">${part}</mark>` : part;
  }
  return html;
}

function renderPromptPreview() {
  const entity = getAllInventoryMap().get(promptEditorState.cardId);
  const body = document.getElementById("prompt-preview-body");
  const picker = document.getElementById("prompt-preview-receiver");
  if (!body || !picker || !entity) return;
  const { agentId, status, text, error } = promptEditorState.preview;
  const receivers = promptReceivers(entity);
  picker.innerHTML = entity.kind === "agent" || !receivers.length ? "" : `
    <select id="sel-prompt-receiver" class="select" aria-label="${esc(t("prompts.receiver"))}">
      ${receivers.map((agent) => `<option value="${esc(agent.id)}" ${agent.id === agentId ? "selected" : ""}>${esc(t("prompts.receiverOpt", { name: agent.name }))}</option>`).join("")}
    </select>`;
  document.getElementById("sel-prompt-receiver")?.addEventListener("change", (event) => {
    promptEditorState.receiverId = event.target.value;
    loadPromptPreview();
  });
  const receiver = getAllInventoryMap().get(agentId);
  document.getElementById("prompt-preview-delivery").textContent = receiver ? topologyDeliveryText(receiver) : "";
  if (status === "ready") {
    body.innerHTML = `<pre class="code-view" tabindex="0">${promptPreviewHtml(entity, text)}</pre>`;
    const pre = body.querySelector("pre");
    const first = pre?.querySelector(".prompt-own");
    if (first) pre.scrollTop = first.offsetTop - pre.offsetTop - 40;
  } else if (status === "error") body.innerHTML = `<div class="text-xs post-merge-error" role="alert">${esc(t("inspAgent.compileFailed", { message: error }))}</div>`;
  else body.innerHTML = `<div class="muted text-xs" role="status">${esc(t(status === "none" ? "prompts.noReceiver" : "inspAgent.compiling"))}</div>`;
}

/** The canvas was read again (a save elsewhere, a reload after a conflict): show it, unless a text area has the caret. */
function refreshPromptEditor() {
  if (!promptEditorState.open || promptEditorState.saving) return;
  const active = document.activeElement;
  if (active && document.getElementById("prompt-editor-fields")?.contains(active)) renderPromptEditorState();
  else renderPromptEditor();
}

function bindPromptEditor() {
  if (promptEditorState.bound) return;
  promptEditorState.bound = true;
  document.getElementById("prompt-editor-list")?.addEventListener("click", (event) => {
    const id = event.target.closest?.("[data-prompt-card]")?.dataset.promptCard;
    if (!id || id === promptEditorState.cardId) return;
    Object.assign(promptEditorState, { cardId: id, receiverId: null });
    renderPromptEditor();
    loadPromptPreview();
  });
  document.getElementById("btn-close-prompt-editor")?.addEventListener("click", closePromptEditor);
  document.getElementById("btn-save-prompts")?.addEventListener("click", savePromptEditor);
  document.getElementById("btn-discard-prompt")?.addEventListener("click", () => {
    PROMPT_FIELDS.forEach((field) => promptEditorState.drafts.delete(promptDraftKey(promptEditorState.cardId, field)));
    promptEditorState.error = "";
    renderPromptEditor();
  });
  document.addEventListener("keydown", (event) => {
    if (!promptEditorState.open) return;
    if (event.key === "Escape" && !event.isComposing) closePromptEditor();
    else if (event.key.toLowerCase() === "s" && (event.ctrlKey || event.metaKey)) {
      event.preventDefault();
      savePromptEditor();
    }
  });
  window.addEventListener("beforeunload", (event) => {
    if (promptEditorState.open && promptEditorState.drafts.size) event.preventDefault();
  });
}
