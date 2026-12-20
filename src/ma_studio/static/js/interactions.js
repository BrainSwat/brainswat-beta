/* Topology Studio · Canvas pan, zoom, drag, connect. Classic script sharing the global scope; load order is set in index.html. */

/* ---------------- Canvas Interactions ---------------- */

/** The canvas after fingers moved from `from` to `to` (one or two {x, y} each, inside the viewport): what was under
 * them stays under them. Pure. */
function touchCanvasView(view, from, to) {
  const middle = (points) => ({ x: (points[0].x + points[points.length - 1].x) / 2, y: (points[0].y + points[points.length - 1].y) / 2 });
  const spread = (points) => Math.hypot(points[0].x - points[points.length - 1].x, points[0].y - points[points.length - 1].y);
  const [a, b] = [middle(from), middle(to)];
  const ratio = from.length > 1 && spread(from) > 0 ? spread(to) / spread(from) : 1;
  const zoom = Math.min(1.6, Math.max(Math.min(0.2, view.zoom), view.zoom * ratio));
  const scale = zoom / view.zoom;
  return { zoom, pan: { x: b.x - (a.x - view.pan.x) * scale, y: b.y - (a.y - view.pan.y) * scale } };
}

/** One finger moves the canvas, two zoom it. On a phone a tap on a card opens its settings: read from the finger
 * itself, because right after a swipe browsers leave out the mouse events they make from a tap. */
function setupCanvasTouch(viewport) {
  const fingers = new Map();
  let tap = null;
  const at = (e) => {
    const rect = viewport.getBoundingClientRect();
    return { x: e.clientX - rect.left, y: e.clientY - rect.top };
  };
  viewport.addEventListener("pointerdown", (e) => {
    if (e.pointerType !== "touch" || fingers.size > 1) return;
    fingers.set(e.pointerId, at(e));
    const card = e.target.closest?.("[data-chip-task], .agent-account-trigger") ? null : e.target.closest?.(".graph-node[data-entity-id]");
    tap = fingers.size === 1 && card && isCanvasLayoutLocked() ? { x: e.clientX, y: e.clientY, id: card.dataset.entityId } : null;
  });
  window.addEventListener("pointermove", (e) => {
    if (!fingers.has(e.pointerId)) return;
    if (tap && Math.hypot(e.clientX - tap.x, e.clientY - tap.y) < 8) return;
    tap = null;
    const from = [...fingers.values()];
    fingers.set(e.pointerId, at(e));
    const view = touchCanvasView(appState, from, [...fingers.values()]);
    appState.zoom = view.zoom;
    Object.assign(appState.pan, view.pan);
    applyStageTransform();
  });
  for (const end of ["pointerup", "pointercancel"]) window.addEventListener(end, (e) => fingers.delete(e.pointerId));
  viewport.addEventListener("pointercancel", () => { tap = null; });
  viewport.addEventListener("touchend", (e) => {
    if (!tap) return;
    e.preventDefault(); // no mouse events on top: they would reach the panel that opens
    openPhoneInspector(tap.id);
    tap = null;
  }, { passive: false });
}

function setupCanvasInteractions() {
  const viewport = document.getElementById("canvas-viewport");
  setupCanvasTouch(viewport);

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
