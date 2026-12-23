/* Topology Studio · Inspector entry point and task inspector. Classic script sharing the global scope; load order is set in index.html. */

/* ---------------- Inspector UI State Preservation ---------------- */

function _inspectorCssEscape(val) {
  const s = String(val);
  if (typeof CSS !== "undefined" && typeof CSS.escape === "function") return CSS.escape(s);
  return s.replace(/["\\]/g, "\\$&");
}

function _getInspectorSelectionKey() {
  const canvasId = getActiveCanvas()?.id || "";
  const sel = appState.selection;
  if (!sel || sel.type === "task") {
    return `${canvasId}|${appState.viewLayer === "infra" ? "infra_overview" : "empty"}`;
  }
  if (sel.type === "infra_host") return `infra_host:${sel.hostKey || sel.nodeId || ""}`;
  if (sel.type === "infra_edge") return `infra_edge:${sel.envId || ""}:${sel.workerNodeId || ""}`;
  if (sel.type === "edge") return `${canvasId}|edge:${sel.id || ""}`;
  return `${canvasId}|${sel.type || "card"}:${sel.id || ""}`;
}

function _inspectorDetailsKey(el, index) {
  if (el?.id) return `#${el.id}`;
  const dkey = el?.dataset?.dkey || el?.dataset?.detailsKey;
  if (dkey) return `data:${dkey}`;
  return `idx:${index}`;
}

function _captureInspectorUiState(bodyEl) {
  const openDetails = new Set();
  const detailsList =
    typeof bodyEl.querySelectorAll === "function" ? Array.from(bodyEl.querySelectorAll("details")) : [];
  detailsList.forEach((d, idx) => {
    if (d.open) openDetails.add(_inspectorDetailsKey(d, idx));
  });

  let focus = null;
  const active = typeof document !== "undefined" ? document.activeElement : null;
  if (active && typeof bodyEl.contains === "function" && bodyEl.contains(active) && active !== bodyEl) {
    const tagName = (active.tagName || "").toUpperCase();
    const inputType = String(active.type || "").toLowerCase();
    const form = active.form || (typeof active.closest === "function" ? active.closest("form") : null);
    const formId = form?.id || "";
    const name = typeof active.getAttribute === "function" ? (active.getAttribute("name") || "") : (active.name || "");
    let nameIndex = 0;
    if (name && form && typeof form.querySelectorAll === "function") {
      const sameName = Array.from(form.querySelectorAll(`[name="${_inspectorCssEscape(name)}"]`));
      const foundIdx = sameName.indexOf(active);
      if (foundIdx >= 0) nameIndex = foundIdx;
    }
    let summaryDetailsKey = "";
    if (tagName === "SUMMARY" && active.parentElement?.tagName?.toUpperCase() === "DETAILS") {
      const dIdx = detailsList.indexOf(active.parentElement);
      summaryDetailsKey = _inspectorDetailsKey(active.parentElement, dIdx >= 0 ? dIdx : 0);
    }
    let selectionStart = null;
    let selectionEnd = null;
    let selectionDirection = null;
    try {
      if (typeof active.selectionStart === "number") {
        selectionStart = active.selectionStart;
        selectionEnd = typeof active.selectionEnd === "number" ? active.selectionEnd : selectionStart;
        selectionDirection = active.selectionDirection || null;
      }
    } catch {
      /* non-text input */
    }
    const isTextLike =
      tagName === "TEXTAREA" ||
      (tagName === "INPUT" && !["checkbox", "radio", "button", "submit", "reset", "file", "image"].includes(inputType));
    const hasDirtyValue = Boolean(
      isTextLike &&
        typeof active.value === "string" &&
        ((typeof active.defaultValue === "string" && active.value !== active.defaultValue) ||
          active.dataset?.userEdited === "1")
    );
    focus = {
      element: active,
      id: active.id || "",
      tagName,
      formId,
      name,
      nameIndex,
      key: typeof _fieldKey === "function" && (active.id || active.attributes) ? _fieldKey(active) : null,
      summaryDetailsKey,
      selectionStart,
      selectionEnd,
      selectionDirection,
      isTextLike,
      hasDirtyValue,
      value: isTextLike ? active.value : undefined,
    };
  }

  return {
    openDetails,
    focus,
    scrollTop: typeof bodyEl.scrollTop === "number" ? bodyEl.scrollTop : null,
  };
}

function _findRestoredFocusTarget(bodyEl, focus) {
  if (!focus) return null;
  if (
    focus.element &&
    focus.element.isConnected &&
    typeof bodyEl.contains === "function" &&
    bodyEl.contains(focus.element)
  ) {
    return focus.element;
  }
  if (focus.id) {
    const byId = typeof document !== "undefined" ? document.getElementById(focus.id) : null;
    if (byId && (typeof bodyEl.contains !== "function" || bodyEl.contains(byId))) return byId;
    if (typeof bodyEl.querySelector === "function") {
      const q = bodyEl.querySelector(`#${_inspectorCssEscape(focus.id)}`);
      if (q) return q;
    }
  }
  if (focus.summaryDetailsKey && typeof bodyEl.querySelectorAll === "function") {
    const detailsList = Array.from(bodyEl.querySelectorAll("details"));
    for (let i = 0; i < detailsList.length; i += 1) {
      if (_inspectorDetailsKey(detailsList[i], i) === focus.summaryDetailsKey) {
        const sum = typeof detailsList[i].querySelector === "function" ? detailsList[i].querySelector("summary") : null;
        if (sum) return sum;
      }
    }
  }
  if (focus.formId && focus.name && typeof bodyEl.querySelector === "function") {
    const form = bodyEl.querySelector(`#${_inspectorCssEscape(focus.formId)}`);
    if (form && typeof form.querySelectorAll === "function") {
      const matches = form.querySelectorAll(`[name="${_inspectorCssEscape(focus.name)}"]`);
      if (matches[focus.nameIndex]) return matches[focus.nameIndex];
      if (matches[0]) return matches[0];
    }
  }
  if (focus.key && typeof _fieldKey === "function" && typeof bodyEl.querySelectorAll === "function") {
    const candidates = bodyEl.querySelectorAll("input, textarea, select, button");
    for (const el of candidates) {
      if ((el.id || el.attributes) && _fieldKey(el) === focus.key) return el;
    }
  }
  if (focus.name && typeof bodyEl.querySelector === "function") {
    const q = bodyEl.querySelector(`[name="${_inspectorCssEscape(focus.name)}"]`);
    if (q) return q;
  }
  return null;
}

function _restoreInspectorUiState(bodyEl, uiState) {
  if (!bodyEl || !uiState) return;
  if (uiState.openDetails && uiState.openDetails.size && typeof bodyEl.querySelectorAll === "function") {
    Array.from(bodyEl.querySelectorAll("details")).forEach((d, idx) => {
      if (uiState.openDetails.has(_inspectorDetailsKey(d, idx))) {
        d.open = true;
      }
    });
  }
  const nextEl = _findRestoredFocusTarget(bodyEl, uiState.focus);
  if (nextEl) {
    if (uiState.focus.hasDirtyValue && uiState.focus.isTextLike && nextEl.value !== uiState.focus.value) {
      nextEl.value = uiState.focus.value;
    }
    if (typeof nextEl.focus === "function") {
      try {
        nextEl.focus({ preventScroll: true });
      } catch {
        nextEl.focus();
      }
    }
    if (uiState.focus.selectionStart !== null && typeof nextEl.setSelectionRange === "function") {
      try {
        nextEl.setSelectionRange(
          uiState.focus.selectionStart,
          uiState.focus.selectionEnd,
          uiState.focus.selectionDirection || undefined
        );
      } catch {
        /* non-text input */
      }
    }
  }
  if (typeof uiState.scrollTop === "number" && uiState.scrollTop > 0) {
    bodyEl.scrollTop = uiState.scrollTop;
  }
}

/* ---------------- Inspector Rendering ---------------- */

function renderInspector() {
  const titleEl = document.getElementById("inspector-title");
  const bodyEl = document.getElementById("inspector-body");
  if (!titleEl || !bodyEl) return;

  const nextSelectionKey = _getInspectorSelectionKey();
  const prevSelectionKey = bodyEl.dataset?.inspectorSelectionKey || "";
  const sameSelection = Boolean(nextSelectionKey && prevSelectionKey === nextSelectionKey);
  const uiState = sameSelection ? _captureInspectorUiState(bodyEl) : null;
  if (!sameSelection && appState.live) appState.live.upstreamView = null; // F67: opening a project asks its upstream anew

  _renderInspectorBody(titleEl, bodyEl);
  if (appState.selection?.type !== "card" && typeof closePhoneInspector === "function") closePhoneInspector();

  const finalSelectionKey = _getInspectorSelectionKey();
  if (bodyEl.dataset) bodyEl.dataset.inspectorSelectionKey = finalSelectionKey;
  if (uiState && finalSelectionKey === nextSelectionKey) {
    _restoreInspectorUiState(bodyEl, uiState);
  }
}

function _renderInspectorBody(titleEl, bodyEl) {
  const canvas = getActiveCanvas();
  const invMap = getAllInventoryMap();

  if (appState.selection?.type === "infra_host") {
    renderInfraHostInspector(titleEl, bodyEl, appState.selection);
    return;
  }
  if (appState.selection?.type === "infra_edge") {
    renderInfraEdgeInspector(titleEl, bodyEl, appState.selection);
    return;
  }

  if (!appState.selection || appState.selection.type === "task") {
    if (appState.viewLayer === "infra") {
      renderInfraOverviewInspector(titleEl, bodyEl);
      return;
    }
    titleEl.textContent = t("build.inspectorTitle");
    bodyEl.innerHTML = `
      <div id="inspector-empty-state" class="inspector-empty-state">
        <div>${esc(t("insp.emptyMain"))}</div>
        <div class="muted text-xs">${esc(t("insp.emptySub"))}</div>
        <button id="btn-inspector-canvas-settings" type="button" class="btn btn-secondary btn-sm">${esc(t("insp.openCanvasSettings"))}</button>
      </div>
    `;
    document.getElementById("btn-inspector-canvas-settings")?.addEventListener("click", () => {
      if (typeof openCanvasSettingsModal === "function") openCanvasSettingsModal();
    });
    return;
  }

  if (appState.selection.type === "edge") {
    const edge = canvas.edges.find((e) => e.id === appState.selection.id);
    if (!edge) {
      appState.selection = null;
      renderInspector();
      return;
    }
    const sourceEntity = invMap.get(edge.source);
    const targetEntity = invMap.get(edge.target);
    const { options: allowedPerms, pairLabel } = getAllowedEdgePermissions(sourceEntity, targetEntity);
    const hasCurrentPerm = allowedPerms.some((o) => o.value === edge.permission);
    // An edge between a project and an environment, saved by an older version: it has no effect and nothing to
    // change it to, so it shows what is stored and says so.
    const inertEdge = isProjectEnvPair(sourceEntity, targetEntity);
    const showInspectNote =
      [sourceEntity?.kind, targetEntity?.kind].sort().join("+") === "agent+env" &&
      edge.permission === "inspect-only";
    const permOptions = inertEdge
      ? [{ value: edge.permission, label: edge.permission }]
      : hasCurrentPerm
      ? allowedPerms
      : [{ value: edge.permission, label: t("insp.permCurrentReplace", { perm: edge.permission }) }, ...allowedPerms];
    titleEl.textContent = t("insp.edgeTitle", { pair: pairLabel });
    bodyEl.innerHTML = `
      <div class="inspector-summary">
        <div class="inspector-summary-head">
          <div class="inspector-summary-name">
            ${esc(sourceEntity?.name || edge.source)} ${edge.direction === "directed" ? "→" : "↔"} ${esc(targetEntity?.name || edge.target)}
          </div>
          <div class="inspector-summary-meta">${esc(pairLabel)}</div>
        </div>
        <div class="form-group">
          <label class="form-label" for="inp-edge-dir">${esc(t("insp.edgeDirLabel"))}</label>
          <select id="inp-edge-dir" class="select">
            <option value="bidirectional" ${edge.direction === "bidirectional" ? "selected" : ""}>${esc(t("insp.edgeDirBidi"))}</option>
            <option value="directed" ${edge.direction === "directed" ? "selected" : ""}>${esc(t("insp.edgeDirDirected"))}</option>
          </select>
        </div>
        <div class="form-group">
          <label class="form-label" for="inp-edge-perm">${esc(t("insp.edgePermLabel"))}</label>
          <select id="inp-edge-perm" class="select">
            ${permOptions.map(
              (o) => `<option value="${o.value}" ${edge.permission === o.value ? "selected" : ""}>${esc(o.label)}</option>`
            ).join("")}
          </select>
          ${showInspectNote ? `<div class="muted text-xs" id="edge-inspect-note" role="status">${esc(t("insp.edgeInspectNote"))}</div>` : ""}
        </div>
        ${inertEdge ? `<div class="muted text-xs" id="edge-inert-note" role="status">${esc(t("insp.projectEnvEdgeInert"))}</div>` : ""}
        <div class="inspector-summary-actions">
          <button id="btn-delete-edge" type="button" class="btn btn-danger btn-sm">${esc(t("insp.deleteEdge"))}</button>
        </div>
      </div>

      <details id="inspector-advanced-config" class="inspector-advanced">
        <summary class="inspector-advanced-summary">${esc(t("insp.advancedConfig"))}</summary>
        <div class="inspector-advanced-body">
          <div class="form-group">
            <label class="form-label" for="inp-edge-note">${esc(t("insp.edgeNoteLabel"))}</label>
            <textarea id="inp-edge-note" class="textarea" style="min-height:68px">${esc(edge.note || "")}</textarea>
          </div>
          <div class="action-row">
            <button id="btn-swap-edge" type="button" class="btn btn-secondary btn-sm">${esc(t("insp.swapEdgeDir"))}</button>
          </div>
        </div>
      </details>
    `;
    document.getElementById("inp-edge-dir").addEventListener("change", (e) => {
      edge.direction = e.target.value;
      scheduleSave();
      renderCanvas();
      renderInspector();
    });
    document.getElementById("inp-edge-perm").addEventListener("change", (e) => {
      edge.permission = e.target.value;
      scheduleSave();
      renderCanvas();
      renderInspector();
    });
    bindTextInput("inp-edge-note", (v) => {
      edge.note = v;
    }, { redraw: false });
    document.getElementById("btn-swap-edge").addEventListener("click", () => {
      const tmp = edge.source;
      edge.source = edge.target;
      edge.target = tmp;
      scheduleSave();
      renderCanvas();
      renderInspector();
    });
    document.getElementById("btn-delete-edge").addEventListener("click", () => {
      canvas.edges = canvas.edges.filter((e) => e.id !== edge.id);
      appState.selection = null;
      scheduleSave();
      renderAll();
    });
    return;
  }

  // Card inspector for canvas placements and infrastructure entities
  const entity = invMap.get(appState.selection.id);
  let placed = canvas.cards.find((card) => card.entity_id === appState.selection.id);
  if (!entity) {
    appState.selection = null;
    renderInspector();
    return;
  }
  if (!placed) {
    if (appState.viewLayer === "infra") {
      placed = { entity_id: entity.id, kind: entity.kind, canvas_prompt_override: "", _virtual: true };
    } else {
      appState.selection = null;
      renderInspector();
      return;
    }
  }
  if (entity.kind === "agent") renderAgentInspector(titleEl, bodyEl, entity, placed, canvas);
  else if (entity.kind === "project") renderProjectInspector(titleEl, bodyEl, entity, placed, canvas);
  else renderEnvInspector(titleEl, bodyEl, entity, placed, canvas);
}
