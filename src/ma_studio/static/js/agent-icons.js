/* Topology Studio · Shared agent product icons. Classic script sharing the global scope; load order is set in index.html. */

/**
 * Single map of ORIGINAL neutral geometric glyphs keyed by normalized provider type.
 * Colors come exclusively from CSS variables defined in styles.css (dark & light themes).
 * To swap in approved marks later, only this map needs to change.
 */
const AGENT_ICON_GLYPHS = {
  claude_code: {
    label: "Claude Code",
    cls: "agent-icon-claude",
    svg: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M8 2.5v11M2.5 8h11M4.2 4.2l7.6 7.6M11.8 4.2l-7.6 7.6"/></svg>',
  },
  codex: {
    label: "Codex",
    cls: "agent-icon-codex",
    svg: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="5.5 4.5 2.5 8 5.5 11.5"/><polyline points="10.5 4.5 13.5 8 10.5 11.5"/><line x1="9" y1="3.5" x2="7" y2="12.5"/></svg>',
  },
  agy: {
    label: "AGY",
    cls: "agent-icon-agy",
    svg: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polygon points="8 2.5 13 12.5 8 10 3 12.5"/></svg>',
  },
  dsh: {
    label: "DeepSeek Harness",
    cls: "agent-icon-dsh",
    svg: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2.5 5.3c1.8-1.7 3.7-1.7 5.5 0s3.7 1.7 5.5 0"/><path d="M8 8.2v5.3M5.7 11.3 8 13.6l2.3-2.3"/></svg>',
  },
  opencode: {
    label: "OpenCode",
    cls: "agent-icon-opencode",
    svg: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="3" width="10" height="10" rx="2"/><rect x="6" y="6" width="4" height="4" rx="0.8" fill="currentColor" stroke="none"/></svg>',
  },
  workbuddy: {
    label: "WorkBuddy",
    cls: "agent-icon-workbuddy",
    svg: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="5.4" cy="5" r="1.8"/><circle cx="10.6" cy="5" r="1.8"/><path d="M2.2 12.5c0-2.3 1.3-3.7 3.2-3.7 1.1 0 2 .5 2.6 1.3.6-.8 1.5-1.3 2.6-1.3 1.9 0 3.2 1.4 3.2 3.7"/></svg>',
  },
  acp: {
    label: "ACP",
    cls: "agent-icon-acp",
    svg: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="4.5" cy="8" r="2"/><circle cx="11.5" cy="4.5" r="2"/><circle cx="11.5" cy="11.5" r="2"/><line x1="6.3" y1="7.1" x2="9.7" y2="5.4"/><line x1="6.3" y1="8.9" x2="9.7" y2="10.6"/></svg>',
  },
  cursor: {
    label: "Cursor",
    cls: "agent-icon-cursor",
    svg: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polygon points="3.5 3 12.5 7.5 8.2 8.8 6.8 13"/></svg>',
  },
  aider: {
    label: "Aider",
    cls: "agent-icon-aider",
    svg: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 12.5L8 3.5l4 9"/><line x1="5.4" y1="9.5" x2="10.6" y2="9.5"/></svg>',
  },
  openhands: {
    label: "OpenHands",
    cls: "agent-icon-openhands",
    svg: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="8" cy="8" r="4.8"/><circle cx="8" cy="8" r="1.6" fill="currentColor" stroke="none"/></svg>',
  },
  openai_api: {
    label: "OpenAI API",
    cls: "agent-icon-openai",
    svg: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polygon points="8 2.5 12.8 5.25 12.8 10.75 8 13.5 3.2 10.75 3.2 5.25"/></svg>',
  },
  generic_mcp: {
    label: "Generic MCP",
    cls: "agent-icon-mcp",
    svg: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M5.5 3.5v3M10.5 3.5v3M4 6.5h8v1.5a4 4 0 0 1-8 0V6.5zM8 12v1.5"/></svg>',
  },
  mock: {
    label: "Mock",
    cls: "agent-icon-mock",
    svg: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="3" width="10" height="10" rx="2" stroke-dasharray="2.4 2"/></svg>',
  },
  custom_cli: {
    label: "Custom CLI",
    cls: "agent-icon-custom",
    svg: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="3.5 5 6.8 8 3.5 11"/><line x1="8.2" y1="11" x2="12.5" y2="11"/></svg>',
  },
};

function _agentIconEsc(value) {
  if (typeof esc === "function") return esc(value);
  return String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

/** Whether an ACP agent's names or command contain one of the words. */
function _mentions(source, ...words) {
  const has = (text) => words.some((word) => String(text).toLowerCase().includes(word));
  if (!source) return false;
  if (typeof source === "string") return has(source);
  if (typeof source !== "object") return false;
  const parts = [
    source.id,
    source.agent_id,
    source.brain_id,
    source.recommended_agent_id,
    source.name,
    source.binary,
    source.command_template,
    source.detail,
    Array.isArray(source.command) ? source.command.join(" ") : source.command,
    source.provider?.command,
    source.provider?.binary,
    source.provider?.model_hint,
  ];
  return parts.some((p) => p && has(p));
}

function _normalizeAgentIconKey(type, opts = {}) {
  const raw = String(type || "").trim().toLowerCase();
  if (raw === "opencode" || raw === "workbuddy") return raw;
  if (raw === "acp") {
    const sources = [opts.hint, opts.agent, opts.liveWorker];
    if (sources.some((source) => _mentions(source, "opencode"))) return "opencode";
    if (sources.some((source) => _mentions(source, "workbuddy", "codebuddy"))) return "workbuddy";
    return "acp";
  }
  if (raw && Object.prototype.hasOwnProperty.call(AGENT_ICON_GLYPHS, raw)) {
    return raw;
  }
  return "custom_cli";
}

function _resolveAgentIconLabel(key, rawType, opts = {}) {
  if (opts && opts.label) return String(opts.label);
  if (key === "opencode" || key === "workbuddy") return AGENT_ICON_GLYPHS[key].label;
  const labels = typeof AGENT_PRODUCT_LABELS !== "undefined" && AGENT_PRODUCT_LABELS ? AGENT_PRODUCT_LABELS : null;
  if (labels && key && labels[key]) return labels[key];
  if (labels && rawType && labels[rawType]) return labels[rawType];
  return AGENT_ICON_GLYPHS[key]?.label || String(rawType || "Custom CLI");
}

function agentIconHtml(type, opts = {}) {
  const options = opts && typeof opts === "object" ? opts : {};
  const key = _normalizeAgentIconKey(type, options);
  const entry = AGENT_ICON_GLYPHS[key] || AGENT_ICON_GLYPHS.custom_cli;
  const label = _resolveAgentIconLabel(key, type, options);
  const extraClass = options.className ? ` ${String(options.className).trim()}` : "";
  const size = Number(options.size);
  const styleAttr = Number.isFinite(size) && size > 0 ? ` style="width:${size}px;height:${size}px"` : "";
  return `<span class="agent-icon ${entry.cls}${extraClass}" aria-hidden="true" title="${_agentIconEsc(label)}" data-agent-icon="${_agentIconEsc(key)}"${styleAttr}>${entry.svg}</span>`;
}

function _lookupAgentAndWorkerById(id) {
  const key = String(id || "").trim();
  if (!key) return { agent: null, liveWorker: null };
  let agent = null;
  let liveWorker = null;
  try {
    const state = typeof appState !== "undefined" ? appState : null;
    const agents = state?.data?.inventory?.agents;
    if (Array.isArray(agents)) {
      agent = agents.find((a) => a && (a.id === key || a.brain_id === key)) || null;
    }
    const workers = state?.live?.workers;
    if (Array.isArray(workers)) {
      liveWorker = workers.find((w) => w && w.agent_id === key) || null;
    }
    if (!liveWorker && Array.isArray(state?.nodeHub?.nodes)) {
      for (const node of state.nodeHub.nodes) {
        const ex = (node?.executors || []).find((e) => e && e.agent_id === key)
          || (node?.configured_executors || []).find((e) => e && e.agent_id === key);
        if (ex) {
          liveWorker = ex;
          break;
        }
      }
    }
    if (!agent && !liveWorker && Array.isArray(state?.live?.brains)) {
      const brain = state.live.brains.find((b) => b && (b.brain_id === key || b.agent_id === key));
      if (brain) {
        if (brain.agent_id && Array.isArray(agents)) {
          agent = agents.find((a) => a && a.id === brain.agent_id) || null;
        }
        if (!agent) {
          const pType = brain.provider_type || brain.executor_type || brain.driver_type || "";
          agent = { id: brain.brain_id, name: brain.name || brain.brain_id, provider: { type: pType }, command: brain.command };
        }
      }
    }
  } catch {
    /* ignore lookup errors on partial appState */
  }
  return { agent, liveWorker };
}

function agentIconForAgent(agent, liveWorker = null, opts = {}) {
  try {
    let resolvedAgent = agent;
    let resolvedWorker = liveWorker;

    if (typeof agent === "string") {
      const found = _lookupAgentAndWorkerById(agent);
      resolvedAgent = found.agent || { id: agent };
      resolvedWorker = liveWorker || found.liveWorker;
    } else if (agent && typeof agent === "object" && !agent.provider && agent.executor_type) {
      resolvedWorker = liveWorker || agent;
    }

    const rawType = typeof resolveAgentProviderType === "function"
      ? resolveAgentProviderType(resolvedAgent || null, resolvedWorker || null)
      : (resolvedAgent?.provider?.type || resolvedWorker?.executor_type || "custom_cli");

    const options = opts && typeof opts === "object" ? opts : {};
    return agentIconHtml(rawType, {
      ...options,
      agent: resolvedAgent,
      liveWorker: resolvedWorker,
    });
  } catch {
    return agentIconHtml("custom_cli", opts);
  }
}
