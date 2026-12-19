/* Topology Studio · Canvas pan, zoom, drag, connect. Classic script sharing the global scope; load order is set in index.html. */

/* ---------------- Canvas Interactions ---------------- */

function setupCanvasInteractions() {
  const viewport = document.getElementById("canvas-viewport");

  viewport.addEventListener("mousedown", (e) => {
    if (e.target === viewport || e.target.id === "canvas-stage" || e.target.id === "edge-svg") {
      appState.selection = null;
      renderCanvas();
      renderInspector();
      appState.panning = {
        startX: e.clientX,
        startY: e.clientY,
        origPanX: appState.pan.x,
        origPanY: appState.pan.y,
      };
      viewport.classList.add("panning");
    }
  });

  window.addEventListener("mousemove", (e) => {
    if (appState.draggingCard) {
      const d = appState.draggingCard;
      const dx = (e.clientX - d.startMouseX) / appState.zoom;
      const dy = (e.clientY - d.startMouseY) / appState.zoom;
      if (Math.abs(dx) > 2 || Math.abs(dy) > 2) d.moved = true;
      if (d.isInfra) {
        const pos = getInfraNodePos(d.nodeId, d.origX, d.origY);
        pos.x = Math.max(10, Math.round(d.origX + dx));
        pos.y = Math.max(10, Math.round(d.origY + dy));
        const nodeEl = document.querySelector(`.graph-node[data-infra-id="${CSS.escape(d.nodeId)}"]`);
        if (nodeEl) {
          nodeEl.style.left = `${pos.x}px`;
          nodeEl.style.top = `${pos.y}px`;
        }
        renderInfraEdges();
        return;
      }
      const canvas = getActiveCanvas();
      const placed = canvas.cards.find((card) => card.entity_id === d.entityId);
      if (placed) {
        placed.x = Math.max(10, Math.round(d.origX + dx));
        placed.y = Math.max(10, Math.round(d.origY + dy));
        const cardEl = document.querySelector(`.graph-node[data-entity-id="${CSS.escape(d.entityId)}"]`);
        if (cardEl) {
          cardEl.style.left = `${placed.x}px`;
          cardEl.style.top = `${placed.y}px`;
        }
        renderEdges();
      }
      return;
    }

    if (appState.panning) {
      appState.pan.x = appState.panning.origPanX + (e.clientX - appState.panning.startX);
      appState.pan.y = appState.panning.origPanY + (e.clientY - appState.panning.startY);
      applyStageTransform();
      return;
    }

    if (appState.connecting) {
      const rect = viewport.getBoundingClientRect();
      const currX = (e.clientX - rect.left - appState.pan.x) / appState.zoom;
      const currY = (e.clientY - rect.top - appState.pan.y) / appState.zoom;
      const { sx, sy } = appState.connecting;
      const ctrl = Math.max(50, Math.abs(currX - sx) * 0.45);
      const temp = document.getElementById("temp-edge");
      temp.classList.remove("hidden");
      temp.setAttribute("d", `M ${sx} ${sy} C ${sx + ctrl} ${sy}, ${currX - ctrl} ${currY}, ${currX} ${currY}`);
    }
  });

  window.addEventListener("mouseup", () => {
    if (appState.draggingCard) {
      if (appState.draggingCard.moved) scheduleSave();
      appState.draggingCard = null;
    }
    if (appState.panning) {
      appState.panning = null;
      viewport.classList.remove("panning");
    }
    if (appState.connecting) {
      appState.connecting = null;
      document.getElementById("temp-edge").classList.add("hidden");
    }
  });

  viewport.addEventListener(
    "wheel",
    (e) => {
      e.preventDefault();
      const delta = e.deltaY < 0 ? 0.08 : -0.08;
      appState.zoom = Math.min(1.6, Math.max(0.45, Number((appState.zoom + delta).toFixed(2))));
      applyStageTransform();
    },
    { passive: false }
  );
}
