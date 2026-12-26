/* Topology Studio · F54 chat run center (docs/14): the conversation list, the conversation feed, and the composer
 * with its pickers. Classic script sharing the global scope; loaded after run-mode.js and before bootstrap.js.
 * The composer is static markup in index.html, so refreshes never touch what the operator is typing; feeds are
 * fetched incrementally (`after_seq`) and every card is a Broker message or event (P1). */

const CHAT_SYNC_MIN_MS = 1000;
// F55: the running turn's steps shown in the "Brain 正在：…" line, each cut to this many characters.
const CHAT_LIVE_STEPS = 3;
const CHAT_LIVE_STEP_CHARS = 60;
// F63: running tasks the pinned strip lists before its "N more" toggle.
const CHAT_LIVE_TASKS = 2;
const CHAT_FEED_PAGES = 20;
// Cards the Broker merges within one response; a later page may continue the same card.
const CHAT_MERGED_KINDS = new Set(["tasks_dispatched", "accepted", "explored", "cancelled", "plan_proposed"]);
// Cards that stay standalone in the conversation feed (messages, Brain reports, PR outcomes).
const CHAT_STANDALONE_KINDS = new Set([
  "operator_message",
  "brain_reply",
  "milestone_report",
  "pr_opened",
  "pr_failed",
]);
// Progress/lifecycle cards of a run that fold into one in-place run card at the run's first card position.
const CHAT_RUN_CARD_KINDS = new Set([
  "run_started",
  "plan_proposed",
  "tasks_dispatched",
  "accepted",
  "explored",
  "cancelled",
  "review_ready",
  "sent_back",
  "plan_rejected",
  "escalated",
  "scope_override",
  "needs_decision",
  "merge_conflict",
  "permission_granted",
  "attempt_failed",
  "task_failed",
  "paused",
  "resumed",
  "reopened",
  "closing_check",
  "closing_check_failed",
  "run_completed",
  "run_aborted",
]);
// Existing threshold from docs/13 §3.1 and docs/14 §3.1: more than 8 tasks defaults to the DAG view.
const CHAT_DAG_THRESHOLD = 8;
const CHAT_GROUPS = ["active", "chat", "done"];
const CHAT_NEW = "new";

const chatState = {
  projectId: null,
  canvasId: null, // F61 ⑥: the selected canvas; the list holds its conversations only
  list: [],
  listLoaded: false,
  listError: null,
  feedError: null,
  includeArchived: false,
  selectedId: null,
  autoSelected: false,
  settingsOpen: false,
  feeds: new Map(),
  newBrainId: "",
  newAutonomy: "semi",
  activeTab: "chat", // "chat" | "runs"
  selectedRunId: null,
  runViewByRunId: new Map(), // manual "list" | "dag" override per run ID
  agentsMenuOpen: false,
  drafts: new Map(), // F63: what was typed and not sent, per conversation (and per new-conversation screen); this page only
  draftKey: null, // the draft the input shows now
  liveExpanded: false, // F63: the pinned strip lists every running task instead of the first CHAT_LIVE_TASKS
  syncing: false,
  syncPending: false,
  lastSyncAt: 0,
  sending: false,
  bound: false,
  lastFocusedRunId: null,
  readInFlight: null,
  lag: null, // { projectId, data } from GET …/integration/lag (B88): read on opening a conversation, never polled
  lagSeq: 0,
};

function chatEl(id) {
  return document.getElementById(id);
}

function chatTime(iso) {
  return typeof formatWaitingLocalTime === "function" ? formatWaitingLocalTime(iso) : "";
}

function chatBrainsForProject(projectId) {
  return (appState.live.brains || []).filter(
    (brain) => !brain.revoked_at && Array.isArray(brain.project_ids) && brain.project_ids.includes(projectId),
  );
}

function chatBrainLabel(brainId) {
  const brain = (appState.live.brains || []).find((item) => item.brain_id === brainId);
  return brain?.name || brainId || "—";
}

function chatAgentName(agentId, invMap) {
  return (invMap && invMap.get(agentId)?.name) || agentId || "";
}

function chatAutonomyLabel(autonomy) {
  return (typeof RUN_AUTONOMY_META !== "undefined" && RUN_AUTONOMY_META[autonomy]?.label) || autonomy || "—";
}

function chatProjectDefaultCmd(projectId) {
  const project = (appState.live.projects || []).find((item) => item.project_id === projectId);
  return project?.config?.default_verification_commands?.[0]?.cmd || "";
}

const CHAT_PAUSED = new Set(["PAUSED_CIRCUIT_OPEN", "PAUSED_ENVIRONMENT"]);

/** F61: whether mutating actions in this conversation are disabled because its canvas does not govern the project. */
function chatIsReadOnly(conv) {
  if (!conv) return false;
  if (conv.legacy) {
    return Boolean(conv.canvas_id && conv.governing_canvas_id && conv.canvas_id !== conv.governing_canvas_id);
  }
  return Boolean(conv.read_only);
}

/** Whether a feed card folds into its run's single in-place run card rather than staying standalone. */
function chatCardFoldsIntoRun(card) {
  return Boolean(card && card.run_id && CHAT_RUN_CARD_KINDS.has(card.kind));
}

/** Default task view in the Runs tab: DAG when a run has more than CHAT_DAG_THRESHOLD tasks, list otherwise. */
function chatDefaultRunDetailView(run) {
  return (run?.tasks?.length || 0) > CHAT_DAG_THRESHOLD ? "dag" : "list";
}

/** Whether the operator reviews this run's work: in the suggest level, and always in a run without a Brain. */
function chatOperatorReviews(feed) {
  return feed?.state?.run?.autonomy === "suggest" || !feed?.conversation?.brain_id;
}

/** A link to the pull request on GitHub, opened in a new tab; only https links are shown at all (F45). */
function chatPrLink(url, label) {
  return /^https:\/\//.test(String(url || ""))
    ? `<a class="btn btn-secondary btn-xs" href="${esc(url)}" target="_blank" rel="noopener noreferrer">${esc(label)}</a>`
    : "";
}

/** Why opening a PR failed, in plain words; the Broker's own short reason follows it. */
function chatPrFailureText(card) {
  const why = prOutcomeText(card.outcome);
  return card.reason ? `${why}\n${card.reason}` : why;
}

/**
 * A card's buttons, shown only while what it reports still waits: read from the conversation's current state, so a
 * plan already approved or a task already merged shows none. Each button calls an existing route (P2). Pure.
 */
function chatCardActionsHtml(card, feed) {
  const state = feed?.state || {};
  const readOnly = chatIsReadOnly(feed?.conversation);
  const dis = readOnly ? " disabled" : "";
  const ids = (list) => new Set((list || []).map((tk) => tk.task_id));
  const btn = (cls, attrs, label, mutating = true) =>
    `<button type="button" class="btn ${cls} btn-xs" ${attrs}${mutating ? dis : ""}>${esc(label)}</button>`;
  const openAttrs = (tk) => `data-chat-task="${esc(tk.task_id)}" data-chat-run="${esc(card.run_id || "")}"`;
  const task = card.task;
  const review = task ? (state.in_review || []).find((tk) => tk.task_id === task.task_id) : null;
  const inReview = Boolean(review);
  const deciding = Boolean(task) && ids(state.needs_decision).has(task.task_id);
  const buttons = [];
  switch (card.kind) {
    case "plan_proposed": {
      const waiting = ids(state.awaiting_approval);
      const pending = (card.tasks || []).map((tk) => tk.task_id).filter((id) => waiting.has(id));
      if (pending.length) {
        buttons.push(btn("btn-success", `data-chat-approve="${esc(card.run_id)}" data-chat-task-ids="${esc(pending.join(","))}"`, t("chat.action.approve", { count: pending.length })));
        buttons.push(btn("btn-secondary", `data-chat-reject-plan="${esc(card.run_id)}"`, t("chat.action.rejectPlan")));
      }
      break;
    }
    case "review_ready":
    case "escalated":
      if (inReview && (card.kind === "escalated" || review.needs_operator || chatOperatorReviews(feed))) {
        buttons.push(btn("btn-success", `data-chat-accept="${esc(task.task_id)}"`, t(task.explore ? "explore.btnAccept" : "chat.action.accept")));
        buttons.push(btn("btn-secondary", `data-chat-reject-task="${esc(task.task_id)}"`, t("chat.action.reject")));
      }
      if (inReview) buttons.push(btn("btn-ghost", openAttrs(task), t("chat.action.viewChanges"), false));
      else if (deciding) buttons.push(btn("btn-primary", openAttrs(task), t("chat.action.openTask"), false));
      break;
    case "needs_decision":
    case "merge_conflict":
    case "task_failed":
      if (task) buttons.push(btn(deciding ? "btn-primary" : "btn-secondary", openAttrs(task), t("chat.action.openTask"), false));
      break;
    case "paused":
      if (state.run && state.run.run_id === card.run_id && CHAT_PAUSED.has(state.run.status)) {
        buttons.push(btn("btn-primary", `data-chat-resume="${esc(card.run_id)}"`, t("chat.action.resume")));
      }
      break;
    case "run_completed": {
      // B135: the newest finished run of a conversation with nothing running offers the one delivery action.
      const latest = (feed?.cards || []).filter((item) => item.kind === "run_completed").pop();
      if (latest && latest.seq === card.seq && !feed?.conversation?.active_run_id) {
        buttons.push(chatDeliverHtml(feed, card.run_id, readOnly, "btn-primary", `chat-deliver-tip-c${card.seq}`));
      } else if (deliveryPrStatusHtml(state.pull_requests?.[card.run_id])) {
        buttons.push(deliveryPrStatusHtml(state.pull_requests?.[card.run_id]));
      }
      break;
    }
    case "pr_opened":
      if (card.pr_url) buttons.push(chatPrLink(card.pr_url, t("chat.action.viewPr", { number: card.pr_number })));
      break;
    default:
      break;
  }
  return buttons.length ? `<div class="chat-actions">${buttons.join("")}</div>` : "";
}

/** Append a page of cards; a card the Broker merged may continue across pages (same kind and run). */
function mergeChatCards(existing, incoming) {
  const cards = existing.slice();
  for (const card of incoming || []) {
    const last = cards[cards.length - 1];
    if (last && CHAT_MERGED_KINDS.has(card.kind) && last.kind === card.kind && last.run_id === card.run_id) {
      const seen = new Set((last.tasks || []).map((tk) => tk.task_id));
      cards[cards.length - 1] = {
        ...last,
        seq: card.seq,
        tasks: [...(last.tasks || []), ...(card.tasks || []).filter((tk) => !seen.has(tk.task_id))],
        auto_merged: Boolean(last.auto_merged || card.auto_merged),
      };
    } else {
      cards.push(card);
    }
  }
  return cards;
}

/** Whether a Brain proposal can start a run now: recomputed from the current conversation, never cached. */
function chatProposalStartable(card, feed) {
  const proposal = card?.proposal;
  const conv = feed?.conversation;
  if (!proposal || proposal.run_id || !conv || conv.legacy || conv.read_only || conv.archived_at || conv.active_run_id) return false;
  return !(feed.cards || []).some((item) => item.kind === "run_started" && item.from_message_id === card.message_id);
}

const CHAT_DEFAULT_TITLE = "New conversation"; // the Broker's title until a first message or run names it

function chatConvTitle(conv) {
  return !conv?.title || conv.title === CHAT_DEFAULT_TITLE ? t("chat.newTitle") : conv.title;
}

/** A run outside conversations: one dispatched straight to an agent has no Brain; the rest predate conversations. */
function chatLegacyLabel(conv) {
  if (!conv.brain_id) return t("chat.directTag");
  // Only a finished run is an "earlier" one; an open run that was started outside a conversation is named as such.
  return t(conv.active_run_id ? "chat.outsideTag" : "chat.legacyTag");
}

function chatGroupLabel(state) {
  return t(`chat.group.${state}`);
}

function chatListItemHtml(conv, selected) {
  const brainIcon = !conv.legacy && conv.brain_id && typeof agentIconForAgent === "function"
    ? agentIconForAgent(conv.brain_id)
    : "";
  const firstPart = conv.legacy ? esc(chatLegacyLabel(conv)) : `${brainIcon}${esc(chatBrainLabel(conv.brain_id))}`;
  const timePart = esc(chatTime(conv.last_activity_at));
  const metaHtml = [firstPart, timePart].filter(Boolean).join(" · ");
  return `
    <button type="button" class="chat-list-item ${selected ? "selected" : ""} ${conv.archived_at ? "is-archived" : ""}" data-chat-id="${esc(conv.conversation_id)}" title="${esc(chatConvTitle(conv))}">
      <span class="chat-list-item-head">
        <span class="chat-list-item-title">${esc(chatConvTitle(conv))}</span>
        ${conv.unread ? `<span class="inbox-count-badge" title="${esc(t("chat.unreadTitle", { count: conv.unread }))}">${esc(conv.unread)}</span>` : ""}
      </span>
      <span class="chat-list-item-meta">${metaHtml}${conv.archived_at ? ` · ${esc(t("chat.archivedTag"))}` : ""}</span>
    </button>`;
}

/** The conversation list: in progress, plain chats and finished ones, each by latest activity (the Broker's order). */
function chatListHtml(list, { selectedId = null, includeArchived = false, connected = true } = {}) {
  const items = Array.isArray(list) ? list : [];
  if (!items.length) {
    return `<div class="muted text-xs chat-list-empty">${esc(connected ? t("chat.listEmpty") : t("run.listEmptyOffline"))}</div>${chatArchivedToggleHtml(includeArchived)}`;
  }
  const groups = CHAT_GROUPS.map((state) => {
    const members = items.filter((conv) => conv.state === state);
    if (!members.length) return "";
    const archivable = state === "done" ? members.filter((conv) => !conv.archived_at && !conv.unread).length : 0;
    return `
      <div class="chat-list-group">
        <div class="chat-list-group-head">
          <span>${esc(chatGroupLabel(state))} <span class="muted">${members.length}</span></span>
          ${archivable ? `<button type="button" class="btn btn-ghost btn-xs" data-chat-archive-done="${archivable}" title="${esc(t("chat.archiveDoneTitle"))}" aria-label="${esc(t("chat.archiveDoneBtn"))}">${uiIcon("archive")}</button>` : ""}
        </div>
        ${members.map((conv) => chatListItemHtml(conv, conv.conversation_id === selectedId)).join("")}
      </div>`;
  }).join("");
  return groups + chatArchivedToggleHtml(includeArchived);
}

function chatArchivedToggleHtml(includeArchived) {
  return `<label class="chat-archived-toggle text-xs"><input type="checkbox" data-chat-show-archived ${includeArchived ? "checked" : ""}> ${esc(t("chat.showArchived"))}</label>`;
}

function chatTaskLinesHtml(tasks, runId, invMap) {
  return `<div class="chat-task-lines">${(tasks || []).map((tk) => {
    const agentObj = tk.target_agent && invMap ? invMap.get(tk.target_agent) : null;
    const iconHtml = tk.target_agent && typeof agentIconForAgent === "function"
      ? agentIconForAgent(agentObj || tk.target_agent)
      : "";
    return `
      <button type="button" class="chat-task-line" data-chat-task="${esc(tk.task_id)}" data-chat-run="${esc(runId || "")}">
        <span class="chat-task-title">${esc(tk.title || tk.task_id)}</span>
        ${explorePillHtml(tk)}
        ${taskEffortPillHtml(tk)}
        <span class="chat-task-agent">${iconHtml}${esc(chatAgentName(tk.target_agent, invMap))}</span>
      </button>`;
  }).join("")}</div>`;
}

function chatEventShellHtml(card, title, body = "", tone = "neutral") {
  const name = card.task?.task_id && esc(card.task.title || card.task.task_id);
  const titleHtml = name
    ? esc(title).replace(name, () => `<button type="button" class="chat-ref" data-chat-task="${esc(card.task.task_id)}" data-chat-run="${esc(card.run_id || "")}" title="${esc(t("chat.openTask"))}">${name}</button>`)
    : esc(title);
  return `
    <div class="chat-event tone-${tone}" data-chat-seq="${esc(card.seq)}">
      <div class="chat-event-head"><span class="chat-event-title">${titleHtml}</span><span class="chat-meta">${esc(chatTime(card.at))}</span></div>
      ${body}
    </div>`;
}

function chatChoicesText(card, invMap) {
  const agents = Array.isArray(card.allowed_agents) && card.allowed_agents.length
    ? card.allowed_agents.map((id) => chatAgentName(id, invMap)).join(t("chat.listSep"))
    : t("chat.agentsAll");
  const verify = card.verification?.[0]?.cmd || t("chat.verifyDefault");
  return t("chat.startedMeta", { autonomy: chatAutonomyLabel(card.autonomy), agents, verify });
}

function chatDigestText(digest) {
  if (!digest) return "";
  const checks = Array.isArray(digest.checks) ? digest.checks : [];
  const passed = checks.filter((check) => check.passed).length;
  const parts = [];
  if (checks.length) parts.push(t("chat.checksPassed", { passed, total: checks.length }));
  const files = digest.diff_stats?.files_changed ?? digest.diff_stats?.files;
  if (files != null) parts.push(t("chat.filesChanged", { count: files }));
  const outside = scopeOutsideText(digest.scope_outside_count, digest.scope_outside_files);
  if (outside) parts.push(outside);
  if (digest.summary) parts.push(digest.summary);
  return parts.join(" · ");
}

/** How a run ended, in plain words: its tasks' outcome, a closing check it finished without, who stopped it and why. */
function chatRunEndText(card) {
  const counts = card.counts || {};
  const parts = [];
  if (counts.accepted) parts.push(t("chat.runEnd.accepted", { count: counts.accepted }));
  if (counts.explored) parts.push(t("explore.count", { count: counts.explored }));
  if (counts.failed) parts.push(t("chat.runEnd.failed", { count: counts.failed }));
  if (counts.cancelled) parts.push(t("chat.runEnd.cancelled", { count: counts.cancelled }));
  const lines = [parts.length ? parts.join(" · ") : t("chat.runEnd.noTasks")];
  const check = card.closing_check;
  if (check) {
    const reason = check.reason || "—";
    if (!check.finished_by) lines.push(t("chat.runEnd.checkNotRun", { reason }));
    else lines.push(t(check.finished_by === "operator" ? "chat.runEnd.checkFailedByYou" : "chat.runEnd.checkFailedByBrain", { reason }));
  }
  if (card.check_skipped) lines.push(t("chat.runEnd.checkSkipped"));
  // The operator knows why they stopped a run; a Brain's reason is news.
  if (card.kind === "run_aborted" && card.by && card.by !== "operator" && card.reason) {
    lines.push(t("chat.runEnd.brainStopped", { reason: card.reason }));
  }
  return lines.join("\n");
}

/** B172: why a closing check fell back to another Worker, translated from its reason code. Pure. */
function chatClosingCheckFallbackText(card) {
  if (!card?.preferred_node_id || !card?.fallback_reason) return "";
  const reasonKey = {
    offline: "chat.closingFallback.offline",
    retired: "chat.closingFallback.retired",
    missing: "chat.closingFallback.missing",
    prepare_unsupported: "chat.closingFallback.prepareUnsupported",
  }[card.fallback_reason] || "chat.closingFallback.other";
  return t("chat.card.closingCheckFallback", {
    preferred: card.preferred_node_id,
    reason: t(reasonKey),
    actual: card.node_id || "—",
  });
}

/** One feed card as HTML. `ctx`: { feed, invMap }. Pure: the same card and context give the same markup. */
function chatCardHtml(card, ctx = {}) {
  const invMap = ctx.invMap || null;
  const taskTitle = card.task?.title || card.task?.task_id || "";
  const n = (card.tasks || []).length;
  const actions = chatCardActionsHtml(card, ctx.feed);
  const chatEventHtml = (_card, title, body = "", tone = "neutral") => chatEventShellHtml(card, title, body + actions, tone);
  switch (card.kind) {
    case "operator_message":
      return `
        <div class="chat-msg chat-msg-operator" data-chat-seq="${esc(card.seq)}">
          <div class="chat-msg-body">${esc([card.text, ...(card.attached || []).map((file) => file.name)].filter(Boolean).join("\n"))}</div>
          <div class="chat-meta">${esc(t("chat.you"))} · ${esc(chatTime(card.at))}</div>
        </div>`;
    case "brain_reply": {
      const proposal = card.proposal;
      let proposalHtml = "";
      if (proposal) {
        const startable = chatProposalStartable(card, ctx.feed);
        const started = proposal.run_id || (ctx.feed?.cards || []).some((item) => item.kind === "run_started" && item.from_message_id === card.message_id);
        proposalHtml = `
          <div class="chat-proposal">
            <div class="chat-proposal-title">${esc(t("chat.proposalTitle", { title: proposal.title || "" }))}</div>
            <div class="chat-proposal-goal">${esc(proposal.goal || "")}</div>
            ${startable
              ? `<button type="button" class="btn btn-primary btn-xs" data-chat-start-proposal="${esc(card.message_id)}">${esc(t("chat.startBtn"))}</button>`
              : `<span class="muted text-xs">${esc(started ? t("chat.proposalStarted") : t("chat.proposalBlocked"))}</span>`}
          </div>`;
      }
      if (card.turn?.after_reply) {
        // F55: the Brain already answered in this turn; what it said last folds in with the turn's steps.
        return `
        <div class="chat-turn-row" data-chat-seq="${esc(card.seq)}">
          ${chatTurnStepsHtml(card.turn, card.text)}
        </div>`;
      }
      const replyBrainId = card.brain_id || ctx.feed?.conversation?.brain_id || "";
      const brainIcon = replyBrainId && typeof agentIconForAgent === "function" ? agentIconForAgent(replyBrainId) : "";
      return `
        <div class="chat-msg chat-msg-brain ${card.notify_only ? "is-notice" : ""}" data-chat-seq="${esc(card.seq)}">
          <div class="chat-meta">${brainIcon}${esc(t("chat.brain"))} · ${esc(chatTime(card.at))}</div>
          <div class="chat-msg-body md-body">${typeof renderMarkdown === "function" ? renderMarkdown(card.text) : esc(card.text)}</div>
          ${card.truncated ? `<div class="muted text-xs">${esc(t("chat.truncated"))}</div>` : ""}
          ${proposalHtml}
          ${card.turn?.steps?.length ? chatTurnStepsHtml(card.turn) : ""}
        </div>`;
    }
    case "run_started": {
      const who = card.started_by === "operator" ? t("chat.startedByYou") : t("chat.startedByBrain");
      return chatEventHtml(card, t("chat.card.runStarted", { who, title: card.title || "" }), `
        <div class="chat-event-body">${esc(chatChoicesText(card, invMap))}</div>
        ${card.goal ? `<details class="chat-event-goal"><summary>${esc(t("chat.goal"))}</summary><div>${esc(card.goal)}</div></details>` : ""}
        <button type="button" class="btn btn-secondary btn-xs" data-chat-overview="${esc(card.run_id || "")}">${esc(t("chat.overviewBtn"))}</button>`, "start");
    }
    case "plan_proposed":
      return chatEventHtml(card, t("chat.card.planProposed", { count: n }), chatTaskLinesHtml(card.tasks, card.run_id, invMap), "signal");
    case "tasks_dispatched":
      return chatEventHtml(card, t("chat.card.dispatched", { count: n }), chatTaskLinesHtml(card.tasks, card.run_id, invMap));
    case "accepted":
      return chatEventHtml(card, t(card.auto_merged ? "chat.card.acceptedAuto" : "chat.card.accepted", { count: n }), chatTaskLinesHtml(card.tasks, card.run_id, invMap), "ok");
    case "explored":
      return chatEventHtml(card, t("explore.chatCard", { count: n }), chatTaskLinesHtml(card.tasks, card.run_id, invMap), "ok");
    case "cancelled":
      return chatEventHtml(card, t("chat.card.cancelled", { count: n }), chatTaskLinesHtml(card.tasks, card.run_id, invMap));
    case "review_ready":
      return chatEventHtml(card, t("chat.card.reviewReady", { title: taskTitle }), `
        <div class="chat-event-body">${esc(chatDigestText(card.digest))}</div>
        ${card.task ? chatTaskLinesHtml([card.task], card.run_id, invMap) : ""}`, "signal");
    case "sent_back":
      return chatEventHtml(card, t("chat.card.sentBack", { title: taskTitle }), `<div class="chat-event-body">${esc(card.feedback || "")}</div>`, "warn");
    case "plan_rejected":
      return chatEventHtml(card, t("chat.card.planRejected"), `<div class="chat-event-body">${esc(card.feedback || "")}</div>`, "warn");
    case "escalated":
      return chatEventHtml(card, t("chat.card.escalated", { title: taskTitle }), `<div class="chat-event-body">${esc((card.reasons || []).join(t("chat.listSep")) || card.summary || "")}</div>`, "signal");
    case "scope_override":
      return chatEventHtml(card, t("chat.card.scopeOverride", { title: taskTitle, count: (card.files || []).length }),
        `<div class="chat-event-body">${esc((card.files || []).join(t("chat.listSep")))}</div>`, "warn");
    case "needs_decision":
      return chatEventHtml(card, t("chat.card.needsDecision", { title: taskTitle }), `<div class="chat-event-body">${esc(card.summary || "")}</div>`, "signal");
    case "merge_conflict":
      return chatEventHtml(card, t("chat.card.mergeConflict", { title: taskTitle }), `<div class="chat-event-body">${esc(card.summary || "")}</div>`, "warn");
    case "permission_granted":
      return chatEventHtml(card, t("chat.card.permissionGranted", { title: taskTitle }));
    case "attempt_failed":
      return chatEventHtml(card, t("chat.card.attemptFailed", { title: taskTitle, n: card.attempt_no || 1 }),
        `<div class="chat-event-body">${esc((card.failed_checks || []).join(t("chat.listSep")))}</div>`, "warn");
    case "task_failed":
      return chatEventHtml(card, t("chat.card.taskFailed", { title: taskTitle }), `<div class="chat-event-body">${esc(card.summary || "")}</div>`, "danger");
    case "paused":
      return chatEventHtml(card, t("chat.card.paused"), `<div class="chat-event-body">${esc(card.summary || "")}</div>`, "warn");
    case "resumed":
      return chatEventHtml(card, t("chat.card.resumed"));
    case "reopened":
      return chatEventHtml(card, t("chat.card.reopened"));
    case "closing_check": {
      const fallback = chatClosingCheckFallbackText(card);
      return chatEventHtml(
        card,
        t("chat.card.closingCheck"),
        fallback ? `<div class="chat-event-body">${esc(fallback)}</div>` : "",
      );
    }
    case "closing_check_failed": {
      const names = (card.failed_checks || []).map((check) => check.name).filter(Boolean).join(t("chat.listSep"));
      return chatEventHtml(card, t("chat.card.closingCheckFailed", { names: names || "—" }), "", "danger");
    }
    case "run_completed":
      return chatEventHtml(card, t("chat.card.runCompleted"), `<div class="chat-event-body">${esc(chatRunEndText(card))}</div>`, card.closing_check || card.counts?.failed ? "warn" : "ok");
    case "run_aborted":
      return chatEventHtml(card, t("chat.card.runAborted"), `<div class="chat-event-body">${esc(chatRunEndText(card))}</div>`);
    case "pr_opened":
      return chatEventHtml(card, t(card.updated ? "chat.card.prUpdated" : "chat.card.prOpened", { number: card.pr_number ?? "" }),
        card.head_branch && card.base_branch ? `<div class="chat-event-body">${esc(`${card.head_branch} → ${card.base_branch}`)}</div>` : "", "ok");
    case "pr_failed":
      return chatEventHtml(card, t("chat.card.prFailed"), `<div class="chat-event-body">${esc(chatPrFailureText(card))}</div>`, "warn");
    case "milestone_report":
      // The Brain's report on the run (B106), rendered as Markdown like its replies.
      return chatEventHtml(card, t("chat.card.milestoneReport", { title: card.title || "" }), `<div class="chat-msg-body md-body">${typeof renderMarkdown === "function" ? renderMarkdown(card.text || "") : esc(card.text || "")}</div>`);
    default:
      return chatEventHtml(card, card.summary || card.kind || "");
  }
}

/** F55: the steps of a managed turn, folded ("思考过程"); `lastWords` is the turn's last message when the Brain had
 * already answered with a reply in that turn. */
function chatTurnStepsHtml(turn, lastWords = "") {
  const steps = turn.steps || [];
  const count = Math.max(turn.count || 0, steps.length);
  const tail = count > steps.length ? ` · ${t("chat.turnStepsTail", { shown: steps.length })}` : "";
  return `
    <details class="chat-turn">
      <summary>${esc(t("chat.turnSteps", { count }))}${esc(tail)}</summary>
      ${steps.length ? `<ol class="chat-turn-steps">${steps.map((step) => `<li>${esc(step)}</li>`).join("")}</ol>` : ""}
      ${lastWords ? `<div class="chat-turn-last"><span class="muted">${esc(t("chat.turnLastWords"))}</span><div class="chat-turn-last-body md-body">${typeof renderMarkdown === "function" ? renderMarkdown(lastWords) : esc(lastWords)}</div></div>` : ""}
    </details>`;
}

/** The Brain's turn as the Broker reports it; while it runs here, its latest steps (F55). */
function chatBrainStatusText(feed) {
  const brain = feed?.state?.brain;
  if (!brain || feed?.conversation?.legacy) return "";
  if (brain.turn_here) {
    const steps = (brain.steps?.steps || []).slice(-CHAT_LIVE_STEPS)
      .map((step) => Array.from(step)) // by code point: never split an emoji
      .map((chars) => (chars.length > CHAT_LIVE_STEP_CHARS ? `${chars.slice(0, CHAT_LIVE_STEP_CHARS - 1).join("")}…` : chars.join("")));
    return steps.length ? t("chat.brainLive", { steps: steps.join(" → ") }) : t("chat.brainThinking");
  }
  const cards = feed.cards || [];
  const last = cards[cards.length - 1];
  if (last?.kind !== "operator_message") return "";
  if (brain.driver_state === "TURN_RUNNING" || brain.driver_state === "STARTING") return t("chat.brainBusyElsewhere");
  return brain.managed ? t("chat.brainWaiting") : t("chat.brainNotManaged");
}

/** The pinned strip's lines for the open run (F63): what waits for the operator in one short line that opens the run
 * (its buttons are on the run card and in the Runs tab), who else is reviewing, and the running tasks, the first
 * CHAT_LIVE_TASKS of them unless `expanded`. Reviews wait for the operator only in the suggest level; otherwise the
 * Brain reviews and risky work comes back as a decision. `shownRunId` is the run the Runs tab shows: for that run the
 * pane itself has all of this, so the strip repeats none of it. Pure. */
function chatPendingHtml(feed, { expanded = false, shownRunId = null } = {}) {
  const state = feed?.state;
  if (!state?.run || state.run.run_id === shownRunId) return "";
  const parts = [];
  const operatorReviews = chatOperatorReviews(feed);
  // Escalated tasks (needs_operator) wait for the operator at every level; the rest wait for whoever reviews.
  const reviews = state.in_review || [];
  const mine = reviews.filter((tk) => operatorReviews || tk.needs_operator).length;
  const brains = reviews.length - mine;
  if (state.awaiting_approval?.length) parts.push(t("chat.pending.approval", { count: state.awaiting_approval.length }));
  if (mine) parts.push(t("chat.pending.review", { count: mine }));
  if (state.needs_decision?.length) parts.push(t("chat.pending.decision", { count: state.needs_decision.length }));
  const brainReviews = brains
    ? `<div class="chat-brain-status">${esc(t("chat.brainReviewing", { count: brains }))}</div>`
    : "";
  const all = state.running || [];
  const hidden = all.length > CHAT_LIVE_TASKS ? all.length - CHAT_LIVE_TASKS : 0;
  const running = (hidden && !expanded ? all.slice(0, CHAT_LIVE_TASKS) : all).map((tk) => `
      <button type="button" class="chat-task-line" data-chat-task="${esc(tk.task_id)}" data-chat-run="${esc(state.run.run_id)}">
        <span class="task-status-dot ts-dot-RUNNING" aria-hidden="true"></span>
        <span class="chat-task-title">${esc(tk.title || tk.task_id)}</span>
        ${explorePillHtml(tk)}
        ${taskEffortPillHtml(tk)}
        <span class="chat-task-agent">${esc(tk.progress?.summary || tk.progress?.text || statusText(tk.status))}</span>
      </button>`).join("");
  const more = hidden
    ? `<button type="button" class="btn btn-ghost btn-xs chat-live-more" data-chat-live-more aria-expanded="${expanded ? "true" : "false"}">${esc(expanded ? t("chat.liveLess") : t("chat.liveMore", { count: hidden }))}</button>`
    : "";
  if (!parts.length && !running) return brainReviews;
  return `${brainReviews}
    <div class="chat-live-card">
      ${parts.length ? `<div class="chat-live-pending"><strong>${esc(t("chat.pending.title"))}</strong> ${esc(parts.join(t("chat.listSep")))}
        <button type="button" class="btn btn-secondary btn-xs" data-chat-open-run="${esc(state.run.run_id)}">${esc(t("chat.viewRunBtn"))}</button></div>` : ""}
      ${running ? `<div class="chat-task-lines">${running}</div>${more}` : ""}
    </div>`;
}

/** The whole pinned strip between the feed and the composer (F63): the Brain's live line, then the open run's lines.
 * "" when nothing is live, so the strip takes no space. Pure. */
function chatLiveHtml(feed, opts = {}) {
  if (!feed) return "";
  const status = chatBrainStatusText(feed);
  const stopped = feed.conversation?.legacy || feed.conversation?.archived_at ? null : feed.state?.brain?.stopped;
  const brainLine = stopped
    ? `<div class="chat-brain-stopped" role="alert"><span>${esc(t(stopped.limit ? "chat.brainStoppedLimit" : "chat.brainStopped"))}${stopped.reason ? `<span class="chat-brain-stopped-why">${esc(stopped.reason)}</span>` : ""}</span>
        <button type="button" class="btn btn-primary btn-xs" data-chat-restart-brain="${esc(feed.state.brain.brain_id)}">${esc(t("chat.restartBrainBtn"))}</button></div>`
    : status
    ? `<div class="chat-brain-status"><span class="chat-brain-dot" aria-hidden="true"></span><span class="chat-brain-text">${esc(status)}</span></div>`
    : "";
  return `${brainLine}${chatPendingHtml(feed, opts)}`.trim();
}

function chatSelectedConversation() {
  const id = chatState.selectedId;
  if (!id || id === CHAT_NEW) return null;
  return chatState.feeds.get(id)?.conversation || chatState.list.find((conv) => conv.conversation_id === id) || null;
}

/**
 * Group a conversation feed into display entries: standalone cards (messages, Brain milestone reports, PR outcomes)
 * stay in place; progress/lifecycle cards of the same run fold into one run card at that run's first card position.
 */
function buildChatFeedEntries(feed) {
  const entries = [];
  const byRun = new Map();
  for (const card of feed?.cards || []) {
    if (chatCardFoldsIntoRun(card)) {
      let entry = byRun.get(card.run_id);
      if (!entry) {
        entry = { kind: "run_card", run_id: card.run_id, seq: card.seq, at: card.at, lastSeq: card.seq, lastAt: card.at, cards: [] };
        byRun.set(card.run_id, entry);
        entries.push(entry);
      }
      entry.cards.push(card);
      entry.lastSeq = card.seq;
      entry.lastAt = card.at;
    } else {
      entries.push({ kind: "card", card });
    }
  }
  return entries;
}

/** Find a run's latest terminal card (`run_completed` / `run_aborted`) if it was not reopened afterwards. */
function chatRunEndCard(runCards) {
  for (let i = (runCards || []).length - 1; i >= 0; i -= 1) {
    const kind = runCards[i].kind;
    if (kind === "reopened") return null;
    if (kind === "run_completed" || kind === "run_aborted") return runCards[i];
  }
  return null;
}

/** Fallback run status from real feed events when neither live state nor mappedRuns has the run (e.g. archived). */
function chatRunStatusFromCards(runCards, isActive) {
  for (let i = (runCards || []).length - 1; i >= 0; i -= 1) {
    const kind = runCards[i].kind;
    if (kind === "run_completed") return "COMPLETED";
    if (kind === "run_aborted") return "ABORTED";
    if (kind === "closing_check") return "VERIFYING";
    // A failed closing check puts the run back to work: it is no longer being verified.
    if (kind === "closing_check_failed") return isActive ? "ACTIVE" : "";
    if (kind === "reopened" || kind === "resumed" || kind === "run_started") return isActive ? "ACTIVE" : "";
  }
  return isActive ? "ACTIVE" : "";
}

// A run card names at most this many failed or sent-back tasks; the Runs tab lists them all.
const CHAT_RUN_PROBLEM_LIMIT = 3;
const CHAT_REASON_LIMIT = 120;
// A task that was sent back is being reworked while it waits or runs; after that its newer state speaks for it.
const CHAT_REWORK_STATUSES = new Set(["PENDING_DEPS", "BLOCKED_DEPS", "QUEUED", "LEASED", "RUNNING"]);

// How an attempt ended, where the status table has no name for it.
const CHAT_REPORT_REASONS = new Set(["TIMED_OUT", "LEASE_EXPIRED", "BLOCKED_NEEDS_DECISION"]);

/** Why a task's last attempt failed, from its report status, in plain words; "" for a status without a name here
 * (the card then shows the task's state only, never the raw value). Pure. */
function chatReportStatusReason(status) {
  if (!status || status === "SUCCESS") return "";
  if (CHAT_REPORT_REASONS.has(status)) return t(`chat.runCard.reason.${status}`);
  return (typeof RAW_STATUS_LABELS !== "undefined" && RAW_STATUS_LABELS[status]) || "";
}

/** The first line of a real text, cut to fit a card line; the task drawer has the whole text. Pure. */
function chatReasonLine(text) {
  const first = String(text || "").split("\n").map((line) => line.trim()).find(Boolean) || "";
  return first.length > CHAT_REASON_LIMIT ? `${first.slice(0, CHAT_REASON_LIMIT - 1)}…` : first;
}

/**
 * The run's closing check as it stands now: `{ names }` (the failed commands) while its last closing check is a
 * failure nothing has superseded, else null. An earlier failure followed by a new check or by the run's end is
 * history, and a run finished despite a failed check says so on its end card. Pure.
 */
function chatRunClosingFailure(summary) {
  if (summary.endCard) return null;
  const names = (checks) => (checks || []).map((check) => check?.name).filter(Boolean);
  const check = summary.mapped?.closing_check;
  if (check) return check.status === "FAILED" && !check.finished_by ? { names: names(check.failed_checks) } : null;
  for (let i = summary.cards.length - 1; i >= 0; i -= 1) {
    const card = summary.cards[i];
    if (card.kind === "closing_check_failed") return { names: names(card.failed_checks) };
    if (card.kind === "closing_check" || card.kind === "run_completed" || card.kind === "run_aborted") return null;
  }
  return null;
}

/**
 * The run's tasks that are failed or sent back NOW, oldest first: `{ taskId, title, kind: "failed" | "sent_back",
 * reason }`. A task's state comes from the snapshot when the run is in it, else from the task's latest feed card
 * (a retry or a resubmission adds a newer card). `reason` is real data or "": the checks that did not pass, the
 * attempt's report status, or the first line of the review feedback. Pure.
 */
function chatRunTaskProblems(summary) {
  const latest = new Map();
  for (const card of summary.cards) {
    for (const tk of card.tasks || (card.task ? [card.task] : [])) {
      if (tk?.task_id) latest.set(tk.task_id, { card, title: tk.title });
    }
  }
  const mappedTasks = new Map((summary.mapped?.tasks || []).map((tk) => [tk.id, tk]));
  for (const id of mappedTasks.keys()) {
    if (!latest.has(id)) latest.set(id, { card: null, title: "" });
  }
  const failedNames = (checks) => (checks || [])
    .filter((check) => check && check.passed === false && !check.skipped && check.name)
    .map((check) => check.name);
  const problems = [];
  for (const [taskId, { card, title }] of latest) {
    const mapped = mappedTasks.get(taskId) || null;
    const raw = mapped ? String(mapped.raw_status || "") : null;
    const failed = mapped ? raw.startsWith("FAILED") : card?.kind === "task_failed";
    const sentBack = !failed && card?.kind === "sent_back" && (!mapped || CHAT_REWORK_STATUSES.has(raw));
    if (!failed && !sentBack) continue;
    let reason = "";
    if (failed) {
      const failCard = card?.kind === "task_failed" ? card : null;
      const names = failedNames(mapped?.verification);
      const checks = names.length ? names : (failCard?.failed_checks || []).filter(Boolean);
      const reportStatus = mapped?.report_status || failCard?.report_status || "";
      if (checks.length) reason = t("chat.runCard.checksFailed", { names: checks.join(t("chat.listSep")) });
      else reason = chatReportStatusReason(reportStatus);
    } else {
      reason = chatReasonLine(card.feedback);
    }
    problems.push({ taskId, title: mapped?.title || title || taskId, kind: failed ? "failed" : "sent_back", reason: chatReasonLine(reason) });
  }
  return problems;
}

/** What is wrong with the run now, on its card: the failed closing check and its commands, then one line per failed
 * or sent-back task that opens the task drawer. "" when nothing is wrong. Pure. */
function chatRunProblemsHtml(summary, closingFailure, problems) {
  const lines = [];
  if (closingFailure) {
    const names = closingFailure.names.join(t("chat.listSep"));
    lines.push(`<div class="chat-run-problem-check">${esc(chatReasonLine(names ? t("chat.card.closingCheckFailed", { names }) : t("chat.runCard.closingFailed")))}</div>`);
  }
  for (const item of problems.slice(0, CHAT_RUN_PROBLEM_LIMIT)) {
    const failed = item.kind === "failed";
    lines.push(`
      <button type="button" class="chat-task-line chat-run-problem" data-chat-task="${esc(item.taskId)}" data-chat-run="${esc(summary.runId)}">
        <span class="pill ${failed ? "pill-tone-danger" : "pill-tone-warn"}">${esc(t(failed ? "chat.runCard.taskFailed" : "chat.runCard.taskSentBack"))}</span>
        <span class="chat-run-problem-title">${esc(item.title)}</span>
        ${item.reason ? `<span class="chat-run-problem-reason">${esc(item.reason)}</span>` : ""}
      </button>`);
  }
  if (problems.length > CHAT_RUN_PROBLEM_LIMIT) {
    lines.push(`<div class="chat-run-problem-more muted text-xs">${esc(t("chat.runCard.problemsMore", { count: problems.length - CHAT_RUN_PROBLEM_LIMIT }))}</div>`);
  }
  return lines.length ? `<div class="chat-run-problems">${lines.join("")}</div>` : "";
}

/** Build a single run's real-data summary from live feed state, mappedRuns snapshot, and feed cards. Pure. */
function chatRunSummary(runId, conv, feed, mappedRuns = appState.live.mappedRuns || []) {
  const mapped = (mappedRuns || []).find((run) => run.id === runId) || null;
  const live = feed?.state?.run?.run_id === runId ? feed.state.run : null;
  const runCards = (feed?.cards || []).filter((card) => card.run_id === runId && CHAT_RUN_CARD_KINDS.has(card.kind));
  const startedCard = runCards.find((card) => card.kind === "run_started") || null;
  const endCard = chatRunEndCard(runCards);
  const isActive = Boolean(conv?.active_run_id === runId || live?.run_id === runId);
  const status = live?.status || mapped?.raw_status || mapped?.status || chatRunStatusFromCards(runCards, isActive);
  let counts = null;
  if (live?.task_counts) {
    const total = Object.values(live.task_counts).reduce((sum, n) => sum + n, 0);
    const explored = live.explored || 0;
    counts = { accepted: (live.task_counts.ACCEPTED || 0) - explored, explored, total };
  } else if (mapped && Array.isArray(mapped.tasks)) {
    const done = mapped.tasks.filter((tk) => (tk.raw_status || tk.status) === "ACCEPTED");
    const explored = done.filter((tk) => tk.explore).length;
    counts = { accepted: done.length - explored, explored, total: mapped.tasks.length };
  } else if (endCard?.counts) {
    const accepted = endCard.counts.accepted || 0;
    const explored = endCard.counts.explored || 0;
    const total = accepted + explored + (endCard.counts.failed || 0) + (endCard.counts.cancelled || 0);
    counts = { accepted, explored, total };
  }
  const title = live?.title || mapped?.title || startedCard?.title || runId;
  const startedAt = mapped?.started_at || startedCard?.at || runCards[0]?.at || "";
  return { runId, title, status, counts, startedAt, isActive, mapped, live, startedCard, endCard, cards: runCards };
}

/** "Merged 1/3 · 2 explorations": explorations are in the total but never counted as merged (F69). Pure. */
function chatRunCountsText(counts) {
  if (!(counts.total > 0)) return t("run.noTasks");
  const merged = t("chat.runCard.counts", { accepted: counts.accepted, total: counts.total });
  return counts.explored ? `${merged} · ${t("explore.count", { count: counts.explored })}` : merged;
}

/** All runs belonging to a conversation, ordered newest first (Broker returns `conv.run_ids` oldest first). Pure. */
function chatConversationRuns(conv, feed, mappedRuns = appState.live.mappedRuns || []) {
  if (!conv) return [];
  const ordered = [];
  const seen = new Set();
  const add = (id) => {
    if (!id || seen.has(id)) return;
    seen.add(id);
    ordered.push(id);
  };
  for (const id of conv.run_ids || []) add(id);
  for (const card of feed?.cards || []) {
    if (card.run_id && CHAT_RUN_CARD_KINDS.has(card.kind)) add(card.run_id);
  }
  if (conv.active_run_id) add(conv.active_run_id);
  if (feed?.state?.run?.run_id) add(feed.state.run.run_id);
  return ordered.reverse().map((id) => chatRunSummary(id, conv, feed, mappedRuns));
}

/** Default run selected in the Runs tab: the active (in-progress) run if any, otherwise the newest run. Pure. */
function chatDefaultSelectedRunId(conv, runs) {
  const list = Array.isArray(runs) ? runs : [];
  if (!list.length) return null;
  if (conv?.active_run_id && list.some((r) => r.runId === conv.active_run_id)) return conv.active_run_id;
  const active = list.find((r) => r.isActive);
  if (active) return active.runId;
  return list[0].runId;
}

/** The run the Runs tab shows: the operator's explicit choice while that run is listed, else the default. */
function chatShownRunId(conv, runs) {
  const list = Array.isArray(runs) ? runs : [];
  const chosen = chatState.selectedRunId;
  return chosen && list.some((r) => r.runId === chosen) ? chosen : chatDefaultSelectedRunId(conv, list);
}

/** Run-level operator actions (approval, review, decisions, resume, land, PR) for a run card or the Runs tab. Pure. */
function chatRunOperatorBlock(summary, feed, { readOnly = false, includeApproval = true, includeViewRun = true } = {}) {
  const state = feed?.state || {};
  const conv = feed?.conversation || null;
  const runId = summary.runId;
  const dis = readOnly ? " disabled" : "";
  const btn = (cls, attrs, label, mutating = true) =>
    `<button type="button" class="btn ${cls} btn-xs" ${attrs}${mutating ? dis : ""}>${esc(label)}</button>`;
  const waitLines = [];
  const reviewRows = [];
  const actions = [];

  if (summary.live) {
    const awaiting = state.awaiting_approval || [];
    if (awaiting.length) {
      const growth = state.plan_growth;
      const growthText =
        growth && typeof growth === "object" &&
        Number.isInteger(Number(growth.planned)) && Number(growth.planned) >= 0 &&
        Number.isInteger(Number(growth.added)) && Number(growth.added) >= 0 &&
        Number.isInteger(Number(growth.waiting)) && Number(growth.waiting) >= 0
          ? t("inbox.awaitingApproval.planGrowthReason", {
              planned: Number(growth.planned),
              added: Number(growth.added),
              waiting: Number(growth.waiting),
            })
          : "";
      const approvalLine = t("chat.pending.approval", { count: awaiting.length });
      waitLines.push(growthText ? `${approvalLine} · ${growthText}` : approvalLine);
      if (includeApproval) {
        const ids = awaiting.map((tk) => tk.task_id).join(",");
        actions.push(btn("btn-success", `data-chat-approve="${esc(runId)}" data-chat-task-ids="${esc(ids)}"`, t("chat.action.approve", { count: awaiting.length })));
        actions.push(btn("btn-secondary", `data-chat-reject-plan="${esc(runId)}"`, t("chat.action.rejectPlan")));
      }
    }
    const operatorReviews = chatOperatorReviews(feed);
    const reviews = state.in_review || [];
    const mine = reviews.filter((tk) => operatorReviews || tk.needs_operator);
    const brains = reviews.length - mine.length;
    if (mine.length) {
      waitLines.push(t("chat.pending.review", { count: mine.length }));
      for (const tk of mine) {
        const openAttrs = `data-chat-task="${esc(tk.task_id)}" data-chat-run="${esc(runId)}"`;
        reviewRows.push(`
          <div class="chat-run-card-review-row">
            <span class="chat-run-card-review-title">${esc(tk.title || tk.task_id)}${explorePillHtml(tk)}</span>
            <span class="chat-actions">
              ${btn("btn-success", `data-chat-accept="${esc(tk.task_id)}"`, t(tk.explore ? "explore.btnAccept" : "chat.action.accept"))}
              ${btn("btn-secondary", `data-chat-reject-task="${esc(tk.task_id)}"`, t("chat.action.reject"))}
              ${btn("btn-ghost", openAttrs, t("chat.action.viewChanges"), false)}
            </span>
          </div>`);
      }
    }
    if (brains) {
      reviewRows.push(`<div class="muted text-xs">${esc(t("chat.brainReviewing", { count: brains }))}</div>`);
    }
    const decisions = state.needs_decision || [];
    if (decisions.length) {
      waitLines.push(t("chat.pending.decision", { count: decisions.length }));
      for (const tk of decisions) {
        const openAttrs = `data-chat-task="${esc(tk.task_id)}" data-chat-run="${esc(runId)}"`;
        reviewRows.push(`
          <div class="chat-run-card-review-row">
            <span class="chat-run-card-review-title">${esc(tk.title || tk.task_id)}${explorePillHtml(tk)}</span>
            <span class="chat-actions">${btn("btn-primary", openAttrs, t("chat.action.openTask"), false)}</span>
          </div>`);
      }
    }
    if (CHAT_PAUSED.has(summary.live.status)) {
      const pausedCard = [...summary.cards].reverse().find((c) => c.kind === "paused");
      waitLines.push(pausedCard?.summary ? t("chat.card.pausedWith", { summary: pausedCard.summary }) : t("chat.card.paused"));
      actions.push(btn("btn-primary", `data-chat-resume="${esc(runId)}"`, t("chat.action.resume")));
    }
  } else if (summary.endCard && summary.endCard.kind === "run_completed" && !summary.isActive) {
    // B135: one delivery action, on the newest finished run while nothing else runs; what it does is the
    // Broker's to say. Any run's pull request stays shown as a link once it is open.
    const latestCompleted = (feed?.cards || []).filter((item) => item.kind === "run_completed").pop();
    if (latestCompleted && latestCompleted.run_id === runId && !conv?.active_run_id) {
      actions.push(chatDeliverHtml(feed, runId, readOnly, includeViewRun ? "btn-secondary" : "btn-accent", `chat-deliver-tip-${runId}`));
    } else if (deliveryPrStatusHtml(state.pull_requests?.[runId])) {
      actions.push(deliveryPrStatusHtml(state.pull_requests?.[runId]));
    }
  }

  if (includeViewRun) {
    actions.push(btn("btn-secondary", `data-chat-open-run="${esc(runId)}"`, t("chat.viewRunBtn"), false));
  }
  return { waitLines, reviewRows, actions };
}

/** One consolidated in-place run card in the conversation feed. Pure. */
function chatRunCardHtml(entry, ctx = {}) {
  const feed = ctx.feed || {};
  const conv = feed.conversation || null;
  const mappedRuns = ctx.mappedRuns || appState.live.mappedRuns || [];
  const summary = chatRunSummary(entry.run_id, conv, feed, mappedRuns);
  const readOnly = chatIsReadOnly(conv);
  const { waitLines, reviewRows, actions } = chatRunOperatorBlock(summary, feed, { readOnly, includeApproval: true, includeViewRun: true });
  const runningCount = summary.live ? (feed?.state?.running || []).length : 0;

  // The tone is the run's state now: a failure that a later check, retry or resume has resolved does not colour it.
  const closingFailure = chatRunClosingFailure(summary);
  const problems = chatRunTaskProblems(summary);
  const failedNow = problems.some((item) => item.kind === "failed") || (summary.live?.task_counts?.FAILED_EXHAUSTED || 0) > 0;
  let tone = "neutral";
  if (closingFailure || failedNow || summary.endCard?.counts?.failed) tone = "danger";
  else if (waitLines.length && !CHAT_PAUSED.has(summary.status)) tone = "signal";
  else if (CHAT_PAUSED.has(summary.status) || summary.endCard?.closing_check) tone = "warn";
  else if (summary.status === "COMPLETED") tone = "ok";
  else if (summary.isActive) tone = "start";

  const metaParts = [];
  if (summary.counts) {
    metaParts.push(chatRunCountsText(summary.counts));
  }
  if (runningCount > 0) metaParts.push(t("chat.runCard.running", { count: runningCount }));
  const endText = summary.endCard && !summary.isActive ? chatRunEndText(summary.endCard) : "";
  const latestClosing = summary.status === "VERIFYING"
    ? [...summary.cards].reverse().find((card) => card.kind === "closing_check")
    : null;
  const closingFallback = chatClosingCheckFallbackText(latestClosing);
  const waitHtml = waitLines.length || reviewRows.length
    ? `<div class="chat-run-card-wait">
        ${waitLines.length ? `<div class="chat-run-card-wait-line">${esc(`${t("chat.pending.title")} ${waitLines.join(t("chat.listSep"))}`)}</div>` : ""}
        ${reviewRows.join("")}
      </div>`
    : "";

  return `
    <div class="chat-event chat-run-card tone-${tone}" data-chat-seq="${esc(entry.seq)}" data-chat-run-card="${esc(summary.runId)}">
      <div class="chat-event-head">
        <span class="chat-event-title">${esc(summary.title)}</span>
        <span class="chat-meta">${esc(chatTime(summary.startedAt))}</span>
      </div>
      <div class="chat-run-card-meta">
        ${summary.status ? `<span class="pill" title="${esc(summary.status)}">${esc(statusText(summary.status))}</span>` : ""}
        ${metaParts.length ? `<span>${esc(metaParts.join(" · "))}</span>` : ""}
      </div>
      ${endText ? `<div class="chat-event-body">${esc(endText)}</div>` : ""}
      ${closingFallback ? `<div class="chat-event-body">${esc(closingFallback)}</div>` : ""}
      ${chatRunProblemsHtml(summary, closingFailure, problems)}
      ${waitHtml}
      <div data-outputs-run="${esc(summary.runId)}" data-outputs-stamp="${esc(`${summary.status}|${JSON.stringify(summary.counts || {})}`)}"></div>
      ${actions.length ? `<div class="chat-actions">${actions.join("")}</div>` : ""}
    </div>`;
}

/** Selector buttons for all runs of a conversation in the Runs tab. Pure. */
function chatRunsSelectorHtml(runs, selectedRunId) {
  const list = Array.isArray(runs) ? runs : [];
  if (!list.length) {
    return `<div class="chat-runs-empty">${esc(t("chat.runsEmpty"))}</div>`;
  }
  return list.map((run) => {
    const selected = run.runId === selectedRunId;
    const countPart = run.counts ? chatRunCountsText(run.counts) : "";
    const meta = [countPart, chatTime(run.startedAt)].filter(Boolean).join(" · ");
    return `
      <button type="button" class="chat-run-option ${selected ? "selected" : ""}" data-chat-select-run="${esc(run.runId)}" aria-pressed="${selected ? "true" : "false"}" title="${esc(run.title)}">
        <span class="chat-run-option-head">
          <span class="chat-run-option-title">${esc(run.title)}</span>
          ${run.status ? `<span class="pill">${esc(statusText(run.status))}</span>` : ""}
        </span>
        ${meta ? `<span class="chat-run-option-meta">${esc(meta)}</span>` : ""}
      </button>`;
  }).join("");
}

/** Extra run-level actions shown in the Runs tab (resume, operator review, land, PR), honoring readOnly. Pure. */
function chatRunExtraActionsHtml(summary, feed, { readOnly = false } = {}) {
  if (!summary) return "";
  // Approval banner is already rendered inside renderRunDetailPane when mapped is available; include it when not mapped.
  const { waitLines, reviewRows, actions } = chatRunOperatorBlock(summary, feed, {
    readOnly,
    includeApproval: !summary.mapped,
    includeViewRun: false,
  });
  if (!reviewRows.length && !actions.length) return "";
  return `
    ${waitLines.length && (reviewRows.length || actions.length) ? `<div class="chat-run-card-wait-line">${esc(`${t("chat.pending.title")} ${waitLines.join(t("chat.listSep"))}`)}</div>` : ""}
    ${reviewRows.join("")}
    ${actions.length ? `<div class="chat-actions">${actions.join("")}</div>` : ""}`;
}

function renderChatList() {
  const listEl = chatEl("run-list-body");
  if (!listEl) return;
  listEl.innerHTML = chatState.listError
    ? `<div class="info-card text-xs">${esc(t("chat.listFailed", { message: chatState.listError }))}</div>`
    : chatListHtml(chatState.list, {
        selectedId: chatState.selectedId,
        includeArchived: chatState.includeArchived,
        connected: Boolean(appState.live.connected),
      });
}

/** Back to the list (phones show one or the other). */
function closeChatConversation() {
  chatState.selectedId = null;
  chatState.autoSelected = true;
  renderChatList();
  renderChatMain();
}

function chatBackBtnHtml() {
  const label = esc(t("chat.backBtn"));
  return `<button type="button" class="btn btn-ghost btn-xs btn-square chat-back" data-chat-back title="${label}" aria-label="${label}">${uiIcon("back", 22)}</button>`;
}

function renderChatHead(conv, feed) {
  const head = chatEl("chat-head");
  if (!head) return;
  if (chatState.selectedId === CHAT_NEW) {
    head._html = null;
    head.innerHTML = `
      ${chatBackBtnHtml()}
      <div class="chat-head-title"><h1 class="run-detail-title">${esc(t("chat.newTitle"))}</h1></div>`;
    return;
  }
  if (!conv) {
    head._html = null;
    head.innerHTML = "";
    return;
  }
  const stateLabel = conv.archived_at ? t("chat.archivedTag") : conv.legacy ? chatLegacyLabel(conv) : chatGroupLabel(conv.state);
  const brain = (appState.live.brains || []).find((item) => item.brain_id === conv.brain_id);
  const presence = brain?.managed && brain.driver_state === "CIRCUIT_OPEN" ? t("chat.brainStoppedShort")
    : brain?.managed && brain.quota_resume_at ? t("chat.brainQuotaWait", { time: chatTime(brain.quota_resume_at) }) : brain ? (brain.online || brain.managed ? t("chat.brainOnline") : t("chat.brainOffline")) : "";
  const runId = conv.active_run_id;
  const readOnly = chatIsReadOnly(conv);
  const dis = readOnly ? " disabled" : "";
  // A phone has room for one line: there the actions go behind "more", with their names.
  const phone = isPhoneLayout();
  const iconBtn = (attrs, icon, label) => (phone
    ? `<button type="button" class="btn btn-ghost btn-xs" ${attrs}>${esc(label)}</button>`
    : `<button type="button" class="btn btn-ghost btn-xs btn-square" ${attrs} title="${esc(label)}" aria-label="${esc(label)}">${uiIcon(icon)}</button>`);
  const actions = [];
  if (!conv.legacy && !conv.archived_at) {
    actions.push(`<button type="button" class="btn btn-ghost btn-xs" data-chat-reset-session title="${esc(t("chat.resetSessionTitle"))}"${dis}>${esc(t("chat.resetSessionBtn"))}</button>`);
  }
  if (runId && !conv.archived_at) {
    actions.push(`<button type="button" class="btn btn-secondary btn-xs" data-chat-stop-run="${esc(runId)}">${phone ? "" : uiIcon("stop", 16)}${esc(t("chat.stopRunBtn"))}</button>`);
  }
  if (conv.archived_at) {
    actions.push(iconBtn("data-chat-unarchive", "unarchive", t("chat.unarchiveBtn")));
  } else if (!runId) {
    actions.push(iconBtn("data-chat-archive", "archive", t("chat.archiveBtn")));
  }
  const headBrainIcon = conv.brain_id && typeof agentIconForAgent === "function" ? agentIconForAgent(conv.brain_id) : "";
  const html = `
    ${chatBackBtnHtml()}
    <div class="chat-head-title">
      <h1 class="run-detail-title">${esc(chatConvTitle(conv))}</h1>
      <span class="pill">${esc(stateLabel)}</span>
      ${conv.brain_id ? `<span class="muted text-xs">${headBrainIcon}${esc(t("chat.headMeta", { brain: chatBrainLabel(conv.brain_id), presence, autonomy: chatAutonomyLabel(conv.autonomy) }))}</span>` : ""}
      ${chatRuleTagHtml(conv)}
    </div>
    <div class="chat-head-actions">${phone ? moreMenuHtml(actions) : actions.join("")}</div>`;
  // Every refresh comes through here: an unchanged header keeps its open menu.
  if (head._html === html) return;
  head._html = html;
  head.innerHTML = html;
}

/** F49: which timer rule opened the conversation, as a small label; "" for one the operator opened. */
function chatRuleTagHtml(conv) {
  if (!conv?.rule_id) return "";
  const text = conv.rule_name ? t("chat.ruleTag", { name: conv.rule_name }) : t("chat.ruleTagDeleted");
  return `<span class="pill chat-rule-tag" data-rule-id="${esc(conv.rule_id)}">${esc(text)}</span>`;
}

function renderChatTabs(conv, runs) {
  const tabsEl = chatEl("chat-tabs");
  const scrollEl = chatEl("chat-scroll");
  const composerEl = chatEl("chat-composer");
  const runsPane = chatEl("chat-runs-pane");
  const countEl = chatEl("chat-tab-runs-count");
  const chatBtn = chatEl("btn-chat-tab-chat");
  const runsBtn = chatEl("btn-chat-tab-runs");
  const hasConv = Boolean(conv) && chatState.selectedId !== CHAT_NEW;
  if (!hasConv) chatState.activeTab = "chat";
  const isRuns = hasConv && chatState.activeTab === "runs";
  tabsEl?.classList.toggle("hidden", !hasConv);
  if (countEl) countEl.textContent = String((runs || []).length);
  if (chatBtn) {
    chatBtn.classList.toggle("active", !isRuns);
    chatBtn.setAttribute("aria-selected", !isRuns ? "true" : "false");
  }
  if (runsBtn) {
    runsBtn.classList.toggle("active", isRuns);
    runsBtn.setAttribute("aria-selected", isRuns ? "true" : "false");
  }
  scrollEl?.classList.toggle("hidden", isRuns);
  composerEl?.classList.toggle("hidden", isRuns);
  runsPane?.classList.toggle("hidden", !isRuns);
}

function renderChatRunsPane(conv, feed, runs) {
  const pane = chatEl("chat-runs-pane");
  if (!pane || pane.classList.contains("hidden")) return;
  const noteEl = chatEl("chat-runs-note");
  const selectorEl = chatEl("chat-runs-selector");
  const actionsEl = chatEl("chat-runs-actions");
  const detailEl = chatEl("run-detail-body");
  const readOnly = chatIsReadOnly(conv);

  if (noteEl) {
    const governing = chatGoverningBlock(conv, false);
    const html = governing
      ? `<span>${esc(governing.text)}</span> ${governingSwitchButtonHtml(governing.projectId, governing.canvasId)}`
      : "";
    if (noteEl.dataset.html !== html) {
      noteEl.dataset.html = html;
      noteEl.innerHTML = html;
    }
    noteEl.classList.toggle("hidden", !html);
  }

  const list = Array.isArray(runs) ? runs : [];
  const selectedRunId = chatShownRunId(conv, list);
  // Only an explicit choice is kept: a stored default would stay on a finished run when the next one starts.
  if (selectedRunId !== chatState.selectedRunId) chatState.selectedRunId = null;
  const selected = list.find((r) => r.runId === selectedRunId) || null;

  if (selectorEl) {
    selectorEl.setAttribute("role", "group");
    selectorEl.setAttribute("aria-label", t("chat.runsSelectorAria"));
    selectorEl.innerHTML = chatRunsSelectorHtml(list, selectedRunId);
    selectorEl.classList.toggle("hidden", list.length <= 1);
  }

  if (actionsEl) {
    const extraHtml = selected ? chatRunExtraActionsHtml(selected, feed, { readOnly }) : "";
    actionsEl.innerHTML = extraHtml;
    actionsEl.classList.toggle("hidden", !extraHtml);
  }

  if (!detailEl) return;
  if (!selected) {
    detailEl.innerHTML = "";
    detailEl.classList.add("hidden");
    return;
  }
  detailEl.classList.remove("hidden");
  if (selected.mapped) {
    const view = chatState.runViewByRunId.get(selected.runId) || chatDefaultRunDetailView(selected.mapped);
    const hideTitle = list.length === 1 && selected.mapped.title === chatConvTitle(conv);
    if (typeof renderRunDetailPane === "function") {
      renderRunDetailPane([selected.mapped], selected.mapped, {
        readOnly,
        hideTitle,
        defaultView: view,
        onViewChange: (nextView) => {
          chatState.runViewByRunId.set(selected.runId, nextView);
          renderChatRunsPane(conv, feed, runs);
        },
      });
    }
  } else {
    detailEl.innerHTML = `<div class="muted text-xs">${esc(t("chat.overviewArchived"))}</div>`;
  }
}

function chatFeedRenderKey(feed) {
  const conv = feed?.conversation || {};
  const lang = typeof getLang === "function" ? getLang() : "";
  const state = feed?.state || {};
  const ids = (list) => (list || []).map((tk) => tk.task_id).join(",");
  const waits = [
    state.run?.run_id, state.run?.status, state.run?.autonomy,
    JSON.stringify(state.run?.task_counts || null),
    ids(state.awaiting_approval), ids(state.in_review), ids(state.needs_decision),
    (state.running || []).map((tk) => `${tk.task_id}:${tk.status}`).join(","),
  ].join(";");
  // F45: the PR controls on finished runs follow the project switch and each request's status, not new cards.
  const prs = [state.github_pr ? "on" : state.pull_request_unavailable?.reason || "", ...Object.entries(state.pull_requests || {}).map(([run, pr]) => `${run}:${pr?.status}`)].join(",");
  const mappedSig = (conv.run_ids || []).map((id) => {
    const run = (appState.live.mappedRuns || []).find((r) => r.id === id);
    if (!run) return `${id}:-`;
    const acc = (run.tasks || []).filter((tk) => (tk.raw_status || tk.status) === "ACCEPTED").length;
    return `${id}:${run.raw_status || run.status}:${acc}/${(run.tasks || []).length}`;
  }).join(",");
  return [feed?.nextSeq, (feed?.cards || []).length, conv.active_run_id || "", conv.archived_at || "", conv.read_only ? "ro" : "", lang, waits, prs, mappedSig].join("|");
}

function renderChatFeed(conv, feed) {
  const feedEl = chatEl("chat-feed");
  const scroller = chatEl("chat-scroll");
  if (!feedEl) return;
  if (chatState.selectedId === CHAT_NEW) {
    feedEl.dataset.renderKey = "new";
    feedEl.innerHTML = `<div class="run-empty-state chat-intro"><div class="run-empty-title">${esc(t("chat.newIntroTitle"))}</div><div class="run-empty-desc">${esc(t("chat.newIntroDesc"))}</div></div>`;
    return;
  }
  if (!conv) {
    feedEl.dataset.renderKey = "";
    const hasProject = Boolean(chatState.projectId);
    feedEl.innerHTML = `<div class="run-empty-state"><div class="run-empty-title">${esc(hasProject ? t("chat.pickTitle") : t("run.noProjectTitle"))}</div><div class="run-empty-desc">${esc(hasProject ? t("chat.pickDesc") : t("run.noProjectDesc"))}</div></div>`;
    return;
  }
  if (!feed) {
    const failed = chatState.feedError?.id === conv.conversation_id;
    feedEl.dataset.renderKey = "";
    feedEl.innerHTML = `<div class="muted text-xs">${esc(failed ? t("chat.feedFailed", { message: chatState.feedError.message }) : t("chat.loading"))}</div>`;
    return;
  }
  const key = `${conv.conversation_id}|${chatFeedRenderKey(feed)}`;
  if (feedEl.dataset.renderKey === key) return;
  const atBottom = !scroller || scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 60;
  const previousTop = scroller ? scroller.scrollTop : 0;
  const sameConversation = (feedEl.dataset.renderKey || "").startsWith(`${conv.conversation_id}|`);
  const invMap = typeof getAllInventoryMap === "function" ? getAllInventoryMap() : null;
  const entries = buildChatFeedEntries(feed);
  feedEl.dataset.renderKey = key;
  feedEl.innerHTML = entries.length
    ? entries.map((entry) => (
      entry.kind === "run_card"
        ? chatRunCardHtml(entry, { feed, invMap })
        : chatCardHtml(entry.card, { feed, invMap })
    )).join("")
    : `<div class="muted text-xs chat-feed-empty">${esc(t("chat.feedEmpty"))}</div>`;
  if (scroller) scroller.scrollTop = !sameConversation || atBottom ? scroller.scrollHeight : previousTop;
  if (chatState.projectId && typeof fillRunOutputs === "function") {
    linkChatMentions(feedEl); // tasks now; files once their lists are read
    fillRunOutputs(feedEl, chatState.projectId).then(() => {
      linkChatMentions(feedEl);
      // The lines arrive after the feed was placed; someone reading the newest message stays there.
      if (scroller && (!sameConversation || atBottom)) scroller.scrollTop = scroller.scrollHeight;
    });
  }
}

/** F63: the strip pinned between the feed and the composer, so it stays in view while the operator reads history.
 * On the Runs tab it stays too (the Brain's live line is nowhere else there), without the lines of the run that
 * tab is showing. Rewritten only when it changed, so a refresh never takes the focus off its toggle. */
function renderChatLive(conv, feed, runs = []) {
  const liveEl = chatEl("chat-live");
  if (!liveEl) return;
  const onRuns = Boolean(conv) && chatState.activeTab === "runs";
  if ((feed?.state?.running || []).length <= CHAT_LIVE_TASKS) chatState.liveExpanded = false;
  const html = conv && feed
    ? chatLiveHtml(feed, { expanded: chatState.liveExpanded, shownRunId: onRuns ? chatShownRunId(conv, runs) : null })
    : "";
  if (liveEl.dataset.html === html) return;
  // The strip's height is taken from the feed: a feed that was following its end keeps following it.
  const scroller = chatEl("chat-scroll");
  const atBottom = Boolean(scroller) && scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 60;
  liveEl.dataset.html = html;
  liveEl.innerHTML = html;
  liveEl.classList.toggle("hidden", !html);
  if (atBottom) scroller.scrollTop = scroller.scrollHeight;
}

/** F61 ⑥: why nothing can be sent or started here because of the governing canvas, with the canvas a switch would
 *  make govern; null when that is not the reason. A conversation is read-only when the Broker says so (`read_only`);
 *  a new one cannot be created on a canvas that the Broker's state says does not govern the project. */
function chatGoverningBlock(conv, isNew = chatState.selectedId === CHAT_NEW) {
  if (isNew) {
    const governing = projectGoverningOn(chatState.projectId, chatState.canvasId);
    if (!governing || governing.status === "governing") return null;
    return { projectId: chatState.projectId, canvasId: chatState.canvasId, text: governingNoticeText(governing) + t("gov.newChatBlocked") };
  }
  if (!conv || conv.legacy || !conv.read_only) return null;
  const params = { own: canvasDisplayName(conv.canvas_id), canvas: canvasDisplayName(conv.governing_canvas_id), project: conv.project_id };
  return {
    projectId: conv.project_id,
    canvasId: conv.canvas_id,
    text: t(conv.governing_canvas_id ? "gov.chatReadOnly" : "gov.chatReadOnlyNone", params),
  };
}

/** F63: the key of the draft that belongs to what is open: a conversation, or the new-conversation screen of this
 * project and canvas; null when nothing is open. */
function chatDraftKey() {
  const id = chatState.selectedId;
  if (!id) return null;
  return id === CHAT_NEW ? `${CHAT_NEW}|${chatState.projectId || ""}|${chatState.canvasId || ""}` : id;
}

/** Remember what is typed for the conversation the input shows (called on every keystroke). */
function chatSaveDraft(text) {
  const key = chatState.draftKey;
  if (!key) return;
  if (text) chatState.drafts.set(key, text);
  else chatState.drafts.delete(key);
}

/** Put the open conversation's draft into the input, only when another conversation was opened: a refresh of the
 * same conversation never touches what is being typed. */
function chatShowDraft(input) {
  const key = chatDraftKey();
  if (!input || key === chatState.draftKey) return;
  chatState.draftKey = key;
  input.value = (key && chatState.drafts.get(key)) || "";
}

/** A phone's input starts as one line and grows with its text; a wide screen keeps its three lines. */
function chatFitInput() {
  const input = chatEl("chat-input");
  if (!input?.style) return;
  chatEl("chat-composer")?.classList.toggle("has-text", Boolean(String(input.value || "").trim()));
  const phone = isPhoneLayout();
  input.rows = phone ? 1 : 3;
  input.style.height = phone ? "auto" : "";
  if (phone && input.scrollHeight) input.style.height = `${Math.min(input.scrollHeight, Math.round(window.innerHeight * 0.35))}px`;
}

/** The line that says what waits for the operator is out of view: a small button above the composer goes there. */
function renderChatJump() {
  const btn = chatEl("chat-jump");
  const scroller = chatEl("chat-scroll");
  if (!btn?.getBoundingClientRect || !scroller?.getBoundingClientRect) return;
  const line = [...(chatEl("chat-feed")?.querySelectorAll?.(".chat-run-card-wait-line") || [])].pop();
  let direction = "";
  if (line && !scroller.classList.contains("hidden") && scroller.offsetParent) {
    const view = scroller.getBoundingClientRect();
    const box = line.getBoundingClientRect();
    if (box.bottom <= view.top) direction = "up";
    else if (box.top >= view.bottom) direction = "down";
  }
  btn.classList.toggle("hidden", !direction);
  if (!direction) return;
  const html = `<span>${esc(line.textContent.trim())}</span>${uiIcon(direction, 16)}`;
  if (btn._html === html) return;
  btn._html = html;
  btn.innerHTML = html;
}

function chatComposerBlock(conv) {
  if (!appState.live.connected) return t("chat.blockOffline");
  if (!chatState.projectId) return t("run.noProjectDesc");
  if (chatState.selectedId === CHAT_NEW) {
    if (!chatBrainsForProject(chatState.projectId).length) return t("chat.blockNoBrain");
    return chatGoverningBlock(conv)?.text || "";
  }
  if (!conv) return t("chat.pickDesc");
  // A run started outside conversations: an open one is not "earlier", it just takes no messages here.
  if (conv.legacy) return t(!conv.brain_id ? "chat.blockDirect" : conv.active_run_id ? "chat.blockLegacyOpen" : "chat.blockLegacy");
  if (conv.archived_at) return t("chat.blockArchived");
  return chatGoverningBlock(conv)?.text || "";
}

/** The composer's autonomy select: `runId` is set for a run started outside conversations that is still open, where
 * the select changes that run's own autonomy (messages and Start stay off there). Elsewhere it is the conversation's
 * choice and follows the composer's block. Pure. */
function chatAutonomyControl(conv, feed, { block = "", isNew = false, newAutonomy = "semi" } = {}) {
  if (isNew) return { runId: null, disabled: Boolean(block), value: newAutonomy || "semi" };
  const runId = conv?.legacy && conv.active_run_id && !chatIsReadOnly(conv) && appState.live.connected ? conv.active_run_id : null;
  const runAutonomy = feed?.state?.run?.run_id === runId ? feed.state.run.autonomy : null;
  return { runId, disabled: runId ? false : Boolean(block), value: (runId && runAutonomy) || conv?.autonomy || "semi" };
}

function renderChatAgentsMenu(conv, feed) {
  const menu = chatEl("chat-agents-menu");
  if (!menu) return;
  menu.classList.toggle("hidden", !chatState.agentsMenuOpen);
  if (!chatState.agentsMenuOpen) return;
  const targets = feed?.state?.dispatch_targets || [];
  const chosen = new Set(conv?.allowed_agents || []);
  const invMap = typeof getAllInventoryMap === "function" ? getAllInventoryMap() : null;
  menu.innerHTML = targets.length
    ? `<label class="chat-agents-option"><input type="checkbox" data-chat-agents-all ${chosen.size ? "" : "checked"}> ${esc(t("chat.agentsAll"))}</label>
       ${targets.map((id) => {
         const agentObj = invMap ? invMap.get(id) : null;
         const iconHtml = typeof agentIconForAgent === "function" ? agentIconForAgent(agentObj || id) : "";
         return `<label class="chat-agents-option"><input type="checkbox" data-chat-agent="${esc(id)}" ${chosen.has(id) ? "checked" : ""}> ${iconHtml}${esc(chatAgentName(id, invMap))}</label>`;
       }).join("")}`
    : `<div class="muted text-xs">${esc(t("chat.agentsNone"))}</div>`;
}

function renderChatComposer(conv, feed) {
  const composer = chatEl("chat-composer");
  if (!composer) return;
  const block = chatComposerBlock(conv);
  const isNew = chatState.selectedId === CHAT_NEW;
  const input = chatEl("chat-input");
  const send = chatEl("btn-chat-send");
  const start = chatEl("btn-chat-start");
  const note = chatEl("chat-composer-note");
  const autonomy = chatEl("chat-autonomy");
  const agentsBtn = chatEl("btn-chat-agents");
  const verify = chatEl("chat-verify");
  const brainSelect = chatEl("chat-brain");
  // Phones keep the pickers behind the options button (docs/14 §3.4); the CSS shows them always on wide screens.
  composer.classList.toggle("settings-open", Boolean(chatState.settingsOpen));
  chatEl("btn-chat-settings")?.setAttribute("aria-expanded", chatState.settingsOpen ? "true" : "false");
  chatShowDraft(input);
  chatFitInput();
  if (input) input.placeholder = t(isTouchInput() ? "chat.inputPlaceholderTouch" : "chat.inputPlaceholder");
  const disabled = Boolean(block) || chatState.sending;
  if (input) input.disabled = Boolean(block);
  if (send) send.disabled = disabled;
  if (start) {
    const busyRun = Boolean(conv?.active_run_id);
    start.disabled = disabled || busyRun;
    start.title = busyRun ? t("chat.startBusyTitle") : t("chat.startTitle");
  }
  if (note) {
    // The governing-canvas reason comes with its way out: the switch, right here.
    const governing = block ? chatGoverningBlock(conv) : null;
    const html = governing?.text === block
      ? `<span>${esc(block)}</span> ${governingSwitchButtonHtml(governing.projectId, governing.canvasId)}`
      : esc(block);
    if (note.dataset.html !== html) {
      note.dataset.html = html;
      note.innerHTML = html;
    }
    note.classList.toggle("hidden", !block);
  }
  let autonomyDisabled = Boolean(block);
  if (autonomy) {
    const control = chatAutonomyControl(conv, feed || (conv ? chatState.feeds.get(conv.conversation_id) : null), { block, isNew, newAutonomy: chatState.newAutonomy });
    autonomy.disabled = control.disabled;
    autonomyDisabled = control.disabled;
    if (document.activeElement !== autonomy) autonomy.value = control.value;
  }
  composer.classList.toggle("is-readonly-collapsed", Boolean(block) && autonomyDisabled);
  if (agentsBtn) {
    const invMap = typeof getAllInventoryMap === "function" ? getAllInventoryMap() : null;
    const chosen = conv?.allowed_agents || [];
    agentsBtn.disabled = Boolean(block) || isNew;
    agentsBtn.title = isNew ? t("chat.agentsNewTitle") : t("chat.agentsTitle");
    agentsBtn.textContent = t("chat.agentsLabel", {
      agents: chosen.length ? chosen.map((id) => chatAgentName(id, invMap)).join(t("chat.listSep")) : t("chat.agentsAll"),
    });
  }
  if (verify) {
    verify.disabled = Boolean(block) || isNew;
    verify.title = isNew ? t("chat.agentsNewTitle") : t("chat.verifyTitle");
    verify.placeholder = t("chat.verifyPlaceholder", { cmd: chatProjectDefaultCmd(chatState.projectId) || t("chat.verifyNone") });
    if (document.activeElement !== verify) verify.value = conv?.verification?.[0]?.cmd || "";
  }
  if (brainSelect) {
    const brains = chatBrainsForProject(chatState.projectId);
    const show = isNew && brains.length > 1;
    brainSelect.classList.toggle("hidden", !show);
    if (show) {
      if (!brains.some((brain) => brain.brain_id === chatState.newBrainId)) chatState.newBrainId = brains[0].brain_id;
      brainSelect.innerHTML = brains.map((brain) => `<option value="${esc(brain.brain_id)}" ${brain.brain_id === chatState.newBrainId ? "selected" : ""}>${esc(t("chat.brainOption", { name: brain.name || brain.brain_id }))}</option>`).join("");
    }
  }
  renderChatAgentsMenu(conv, feed);
}

function renderChatMain() {
  const conv = chatSelectedConversation();
  const feed = conv ? chatState.feeds.get(conv.conversation_id) : null;
  const runs = conv ? chatConversationRuns(conv, feed) : [];
  const workspace = chatEl("run-workspace");
  workspace?.classList.toggle("chat-has-selection", Boolean(chatState.selectedId));
  renderChatHead(conv, feed);
  renderChatTabs(conv, runs);
  renderChatRunsPane(conv, feed, runs);
  renderChatFeed(conv, feed);
  renderChatLive(conv, feed, runs);
  renderChatComposer(conv, feed);
  renderChatLag(conv);
  renderChatJump();
  if (typeof syncPhoneHistory === "function") syncPhoneHistory();
}

async function loadChatFeed(id) {
  let feed = chatState.feeds.get(id) || { cards: [], nextSeq: 0, state: null, conversation: null };
  for (let page = 0; page < CHAT_FEED_PAGES; page += 1) {
    const data = await apiFetch(`/api/live/conversations/${encodeURIComponent(id)}/feed?after_seq=${encodeURIComponent(feed.nextSeq)}`);
    feed = {
      cards: mergeChatCards(feed.cards, data.cards || []),
      nextSeq: data.next_seq ?? feed.nextSeq,
      state: data.state || null,
      conversation: data.conversation || feed.conversation,
    };
    if (!data.more) break;
  }
  chatState.feeds.set(id, feed);
  return feed;
}

/** Fetch the list and the open conversation's new cards; renders the chat panes only (never `renderAll`). */
async function syncChatData({ force = false } = {}) {
  const projectId = chatState.projectId;
  const canvasId = chatState.canvasId;
  const current = () => chatState.projectId === projectId && chatState.canvasId === canvasId;
  if (!projectId || !appState.live.connected) return;
  if (chatState.syncing) {
    chatState.syncPending = true;
    return;
  }
  if (!force && Date.now() - chatState.lastSyncAt < CHAT_SYNC_MIN_MS) return;
  chatState.syncing = true;
  try {
    const q = new URLSearchParams({ project_id: projectId });
    if (canvasId) q.set("canvas_id", canvasId);
    if (chatState.includeArchived) q.set("include_archived", "true");
    const data = await apiFetch(`/api/live/conversations?${q.toString()}`);
    if (current()) {
      chatState.list = data.conversations || [];
      chatState.listLoaded = true;
      chatState.listError = null;
      if (!chatState.selectedId && !chatState.autoSelected) {
        chatState.autoSelected = true;
        chatState.selectedId = chatAutoSelection(chatState.list);
        if (chatState.selectedId) loadChatLag();
      }
    }
    const id = current() ? chatState.selectedId : null;
    if (id && id !== CHAT_NEW) {
      try {
        await loadChatFeed(id);
        chatState.feedError = null;
      } catch (err) {
        chatState.feedError = { id, message: err.message };
      }
    }
  } catch (err) {
    if (current()) chatState.listError = err.message;
  } finally {
    chatState.syncing = false;
    chatState.lastSyncAt = Date.now();
  }
  if (current()) {
    renderChatList();
    renderChatMain();
    markChatReadIfShown();
  }
  // Another project or canvas was chosen meanwhile: what was fetched is dropped and its list is read at once.
  if (chatState.syncPending || !current()) {
    chatState.syncPending = false;
    await syncChatData({ force: true });
  }
}

/** The newest Brain reply of a conversation that counts as unread (notices never do), or null. Pure. */
function chatLatestReplyId(feed) {
  const cards = feed?.cards || [];
  for (let i = cards.length - 1; i >= 0; i -= 1) {
    if (cards[i].kind === "brain_reply" && !cards[i].notify_only && cards[i].message_id) return cards[i].message_id;
  }
  return null;
}

/** A conversation on screen has been read: marking its newest reply read also marks the earlier ones and clears
 * the matching inbox item. Only when the operator can actually see it (run mode, tab visible). */
async function markChatReadIfShown() {
  const id = chatState.selectedId;
  const view = chatState.list.find((item) => item.conversation_id === id);
  if (!view?.unread || appState.studioMode !== "run" || document.visibilityState !== "visible") return;
  const messageId = chatLatestReplyId(chatState.feeds.get(id));
  if (!messageId || chatState.readInFlight === messageId) return;
  chatState.readInFlight = messageId;
  try {
    await apiFetch(`/api/live/inbox/brain-messages/${encodeURIComponent(messageId)}/read`, { method: "POST" });
    view.unread = 0;
    renderChatList();
    if (typeof refreshLiveInbox === "function") {
      await refreshLiveInbox(chatState.projectId);
      renderTopbarInboxBadge();
      renderInboxPane();
    }
  } catch {
    // Left unread: the next sync tries again.
  } finally {
    chatState.readInFlight = null;
  }
}

/**
 * The behind-main hint above the composer (B88), or "" when there is nothing to say: only where a run can start now
 * (a new conversation, or one without an open run), and a sync button only when the sync can fast-forward. Pure.
 */
function chatLagHtml(lag, canStart) {
  if (!canStart || !lag?.available || !(Number(lag.behind) > 0)) return "";
  const params = { count: lag.behind, branch: lag.branch || "main" };
  if (!lag.fast_forward) return `<div class="chat-lag-text">${esc(t("chat.lag.diverged", params))}</div>`;
  return `
    <div class="chat-lag-text">${esc(t("chat.lag.behind", params))}</div>
    <div class="chat-lag-actions">
      <button type="button" class="btn btn-primary btn-xs" data-chat-sync-start>${esc(t("chat.lag.syncStartBtn"))}</button>
      <button type="button" class="btn btn-ghost btn-xs" data-chat-sync-only>${esc(t("chat.lag.syncOnlyBtn", params))}</button>
    </div>`;
}

function chatCanStartHere(conv) {
  if (chatGoverningBlock(conv)) return false;
  if (chatState.selectedId === CHAT_NEW) return true;
  return Boolean(conv) && !conv.legacy && !conv.archived_at && !conv.active_run_id;
}

function renderChatLag(conv) {
  const el = chatEl("chat-lag");
  if (!el) return;
  const html = chatState.lag?.projectId === chatState.projectId ? chatLagHtml(chatState.lag.data, chatCanStartHere(conv)) : "";
  if (el.dataset.html !== html) {
    el.dataset.html = html;
    el.innerHTML = html;
  }
  el.classList.toggle("hidden", !html);
}

/** B88: read on opening a conversation and after a sync or landing, never polled (docs/14 §5). */
async function loadChatLag() {
  const projectId = chatState.projectId;
  if (!projectId || !appState.live.connected) return;
  const seq = (chatState.lagSeq || 0) + 1;
  chatState.lagSeq = seq;
  let data = null;
  try {
    data = await apiFetch(`/api/live/projects/${encodeURIComponent(projectId)}/integration/lag`);
  } catch {
    data = null; // No hint rather than a wrong one.
  }
  if (chatState.lagSeq !== seq || chatState.projectId !== projectId) return;
  chatState.lag = { projectId, data };
  renderChatLag(chatSelectedConversation());
}

/** The newest proposal of the open conversation that can start now, or null. */
function chatStartableProposalId(feed) {
  const cards = feed?.cards || [];
  for (let i = cards.length - 1; i >= 0; i -= 1) {
    if (cards[i].kind === "brain_reply" && chatProposalStartable(cards[i], feed)) return cards[i].message_id;
  }
  return null;
}

/** Fast-forward the integration branch to the main branch, then (with `start`) start with the typed goal, or else
 * with the newest startable proposal. */
async function chatSyncThenStart(start) {
  const lag = chatState.lag?.data;
  if (!lag?.branch || !chatState.projectId) return;
  const conv = chatSelectedConversation();
  const typed = (chatEl("chat-input")?.value || "").trim();
  const proposalId = start && !typed ? chatStartableProposalId(conv ? chatState.feeds.get(conv.conversation_id) : null) : null;
  if (start && !typed && !proposalId) {
    showToast(t("chat.needGoal"), "warn");
    return;
  }
  try {
    await apiFetch(`/api/live/projects/${encodeURIComponent(chatState.projectId)}/integration/sync`, {
      method: "POST",
      body: JSON.stringify({ branch: lag.branch }),
    });
    showToast(t("chat.lag.synced", { branch: lag.branch }), "success");
  } catch (err) {
    showToast(t("chat.lag.syncFailed", { message: err.message }), "error");
    return;
  }
  await loadChatLag();
  if (!start) return;
  if (typed) await submitChatComposer(true);
  else await startChatProposal(proposalId);
}

/** B135: the run-finished card's one delivery button and its pull request's state. Reads the Broker's delivery
 * descriptor once (and again after a delivery); the card is redrawn when it arrives. */
function chatDeliverHtml(feed, runId, readOnly, cls, tipId) {
  const projectId = feed?.conversation?.project_id || chatState.projectId;
  if (!projectId) return "";
  const pr = feed?.state?.pull_requests?.[runId];
  const plan = deliveryPlanFor(projectId, runId, chatDeliveryLoaded);
  const entry = deliveryPlans.get(deliveryKey(projectId, runId));
  if (entry) {
    if (pr?.status === "OPENED") {
      if (!entry.loading && plan && plan.details?.pull_request?.status !== "OPENED" && !entry.prOpenedRefetched) {
        entry.prOpenedRefetched = true;
        loadDeliveryPlan(projectId, runId, chatDeliveryLoaded);
      }
    } else {
      entry.prOpenedRefetched = false;
    }
  }
  const isLink = deliverIsPrLink(plan);
  return deliverButtonHtml(plan, { attrs: isLink ? "" : `data-chat-deliver="${esc(runId)}"`, cls, tipId, readOnly })
    + (isLink ? "" : deliveryPrStatusHtml(pr));
}

function chatDeliveryLoaded() {
  const feedEl = chatEl("chat-feed");
  if (feedEl?.dataset.renderKey) feedEl.dataset.renderKey += "|stale";
  renderChatMain();
}

async function chatDeliver(btn) {
  const projectId = chatState.projectId;
  const runId = btn.dataset.chatDeliver;
  if (!projectId || !runId) return;
  const label = (text) => {
    if (btn.isConnected) btn.textContent = text;
  };
  btn.disabled = true;
  label(t("deliver.busy"));
  try {
    const done = await runDelivery(projectId, runId, label);
    if (done) {
      showToast(done.message, done.ok ? "success" : "error");
      if (typeof refreshLiveSnapshot === "function") await refreshLiveSnapshot({ silent: true });
    }
  } catch (err) {
    showToast(t("deliver.failed", { message: err.message }), "error");
  } finally {
    await loadDeliveryPlan(projectId, runId, chatDeliveryLoaded);
    loadChatLag();
  }
}

/** Run a card action, then show its effect in the conversation. The feed is redrawn even when nothing changed (a
 * refused or cancelled action), so a button disabled on click comes back. */
function chatAfter(promise) {
  return Promise.resolve(promise).finally(() => {
    const feedEl = chatEl("chat-feed");
    if (feedEl?.dataset.renderKey) feedEl.dataset.renderKey += "|stale";
    return syncChatData({ force: true });
  });
}

/** What opens first: a phone shows one column, so the list (docs/14 §3.4); a wide screen the newest conversation. */
function chatAutoSelection(list) {
  return isPhoneLayout() ? null : (list?.[0]?.conversation_id || CHAT_NEW);
}

/** A soft keyboard has no Shift+Enter: on touch screens Enter is a new line and the buttons send. */
function chatEnterSends(e) {
  return e.key === "Enter" && !e.shiftKey && !e.isComposing && !isTouchInput();
}

function selectChatConversation(id, { overview = false, tab = null, runId = null } = {}) {
  const wantRuns = tab === "runs" || Boolean(overview);
  if (id !== chatState.selectedId) {
    chatState.liveExpanded = false;
    chatState.activeTab = wantRuns ? "runs" : "chat";
    chatState.selectedRunId = runId || null;
    chatState.agentsMenuOpen = false;
  } else {
    if (wantRuns) chatState.activeTab = "runs";
    else if (tab === "chat") chatState.activeTab = "chat";
    if (runId) chatState.selectedRunId = runId;
  }
  chatState.selectedId = id;
  chatState.autoSelected = true;
  if (typeof closeInboxView === "function") closeInboxView();
  renderChatList();
  renderChatMain();
  syncChatData({ force: true });
  loadChatLag();
}

/** Open a conversation from elsewhere (inbox, run links); switches to run mode. */
function focusChatConversation(id, { overview = false, tab = null, runId = null } = {}) {
  if (!id) return;
  if (typeof setStudioMode === "function" && appState.studioMode !== "run") setStudioMode("run");
  selectChatConversation(id, { overview, tab, runId });
}

function chatConversationOfRun(runId) {
  return chatState.list.find((conv) => (conv.run_ids || []).includes(runId))?.conversation_id || `run:${runId}`;
}

/** The canvas a run was started on, when it is another canvas that holds this project; else null. */
function chatOtherCanvasOfRun(runId) {
  const canvasId = (appState.live.mappedRuns || []).find((run) => run.id === runId)?.canvas_id;
  if (!canvasId || canvasId === chatState.canvasId) return null;
  const canvas = (appState.data?.canvases || []).find((item) => item.id === canvasId);
  return canvas && getCanvasProjects(canvas).has(chatState.projectId) ? canvasId : null;
}

async function chatPatch(conv, body) {
  try {
    await apiFetch(`/api/live/conversations/${encodeURIComponent(conv.conversation_id)}`, {
      method: "PATCH",
      body: JSON.stringify(body),
    });
  } catch (err) {
    showToast(t("chat.saveFailed", { message: err.message }), "error");
  }
  await syncChatData({ force: true });
}

async function createChatConversation() {
  const brains = chatBrainsForProject(chatState.projectId);
  const brainId = brains.some((brain) => brain.brain_id === chatState.newBrainId) ? chatState.newBrainId : brains[0]?.brain_id;
  if (!brainId) throw new Error(t("chat.blockNoBrain"));
  return apiFetch("/api/live/conversations", {
    method: "POST",
    body: JSON.stringify({
      project_id: chatState.projectId, brain_id: brainId, autonomy: chatState.newAutonomy,
      ...(chatState.canvasId ? { canvas_id: chatState.canvasId } : {}),
    }),
  });
}

async function submitChatComposer(start) {
  const input = chatEl("chat-input");
  const text = (input?.value || "").trim();
  if (!text) {
    showToast(t(start ? "chat.needGoal" : "chat.needText"), "warn");
    return;
  }
  if (chatState.sending) return;
  chatState.sending = true;
  renderChatComposer(chatSelectedConversation(), null);
  let id = chatState.selectedId;
  try {
    if (id === CHAT_NEW) {
      const newKey = chatDraftKey();
      id = (await createChatConversation()).conversation_id;
      // The text typed on the new-conversation screen now belongs to the conversation just created.
      chatState.drafts.delete(newKey);
      if (chatDraftKey() === newKey) {
        chatState.selectedId = id;
        chatState.draftKey = id;
      }
      chatState.drafts.set(id, text);
    }
    const path = `/api/live/conversations/${encodeURIComponent(id)}/${start ? "start" : "messages"}`;
    await apiFetch(path, { method: "POST", body: JSON.stringify(start ? { goal: text } : { text }) });
    // Sent: that conversation's draft is gone. The input is emptied only if it still shows that conversation.
    chatState.drafts.delete(id);
    if (input && chatState.draftKey === id) input.value = "";
  } catch (err) {
    showToast(t(start ? "chat.startFailed" : "chat.sendFailed", { message: err.message }), "error");
  } finally {
    chatState.sending = false;
  }
  await syncChatData({ force: true });
  if (start && typeof refreshLiveSnapshot === "function") refreshLiveSnapshot({ silent: true });
}

async function startChatProposal(messageId) {
  const conv = chatSelectedConversation();
  if (!conv) return;
  try {
    await apiFetch(`/api/live/conversations/${encodeURIComponent(conv.conversation_id)}/start`, {
      method: "POST",
      body: JSON.stringify({ from_message_id: messageId }),
    });
    showToast(t("chat.startedToast"), "success");
  } catch (err) {
    showToast(t("chat.startFailed", { message: err.message }), "error");
  }
  await syncChatData({ force: true });
  if (typeof refreshLiveSnapshot === "function") refreshLiveSnapshot({ silent: true });
}

async function chatArchive(conv, archived) {
  try {
    await apiFetch(`/api/live/conversations/${encodeURIComponent(conv.conversation_id)}/${archived ? "archive" : "unarchive"}`, { method: "POST" });
  } catch (err) {
    showToast(t("chat.archiveFailed", { message: err.message }), "error");
  }
  if (archived && !chatState.includeArchived) chatState.selectedId = null;
  chatState.autoSelected = false;
  await syncChatData({ force: true });
}

async function chatArchiveDone(count) {
  if (!confirm(t("chat.archiveDoneConfirm", { count }))) return;
  try {
    const res = await apiFetch(`/api/live/projects/${encodeURIComponent(chatState.projectId)}/conversations/archive-done`, { method: "POST" });
    const kept = (res.kept_unread || []).length;
    showToast(t(kept ? "chat.archiveDoneKeptToast" : "chat.archiveDoneToast", { count: (res.archived || []).length, kept }), "success");
    if ((res.archived || []).includes(chatState.selectedId) && !chatState.includeArchived) {
      chatState.selectedId = null;
      chatState.autoSelected = false;
    }
  } catch (err) {
    showToast(t("chat.archiveFailed", { message: err.message }), "error");
  }
  await syncChatData({ force: true });
}

function openChatTask(runId, taskId) {
  const found = typeof findRunAndTask === "function" ? findRunAndTask(runId, taskId) : null;
  if (!found?.task) {
    showToast(t("chat.taskNotLoaded"), "warn");
    return;
  }
  if (typeof openTaskDrawer === "function") openTaskDrawer(runId, taskId);
}

function bindChatEvents() {
  if (chatState.bound) return;
  const listEl = chatEl("run-list-body");
  const main = chatEl("run-detail-pane");
  if (!listEl || !main || typeof listEl.addEventListener !== "function") return;
  chatState.bound = true;
  document.addEventListener?.("visibilitychange", () => markChatReadIfShown());

  listEl.addEventListener("click", (e) => {
    const item = e.target.closest?.("[data-chat-id]");
    if (item) {
      selectChatConversation(item.dataset.chatId);
      return;
    }
    const archiveDone = e.target.closest?.("[data-chat-archive-done]");
    if (archiveDone) chatArchiveDone(Number(archiveDone.dataset.chatArchiveDone) || 0);
  });
  listEl.addEventListener("change", (e) => {
    if (!e.target.matches?.("[data-chat-show-archived]")) return;
    chatState.includeArchived = Boolean(e.target.checked);
    syncChatData({ force: true });
  });
  chatEl("btn-project-files")?.addEventListener("click", () => {
    if (chatState.projectId) {
      const project = (appState.live.projects || []).find((item) => item.project_id === chatState.projectId);
      openProjectFiles(chatState.projectId, project?.name || chatState.projectId);
    }
  });
  chatEl("btn-chat-new")?.addEventListener("click", () => {
    if (typeof setStudioMode === "function" && appState.studioMode !== "run") setStudioMode("run");
    selectChatConversation(CHAT_NEW);
    chatEl("chat-input")?.focus();
  });

  main.addEventListener("click", (e) => {
    const target = e.target;
    const conv = chatSelectedConversation();
    const pick = (selector) => target.closest?.(selector);
    let el;
    if ((el = pick("[data-governing-switch]"))) return switchGoverningCanvas(el.dataset.governingSwitch, el.dataset.canvasId, el);
    if ((el = pick("[data-run-output]"))) return openRunOutput(el);
    if ((el = pick("[data-chat-file]"))) return openChatFile(el, chatEl("chat-feed"));
    if ((el = pick("[data-chat-start-proposal]"))) return startChatProposal(el.dataset.chatStartProposal);
    if ((el = pick("[data-chat-approve]"))) {
      el.disabled = true;
      const ids = (el.dataset.chatTaskIds || "").split(",").filter(Boolean);
      return chatAfter(approveLiveRunDag(el.dataset.chatApprove, ids));
    }
    if ((el = pick("[data-chat-reject-plan]"))) return chatAfter(rejectLiveRunDag(el.dataset.chatRejectPlan));
    if ((el = pick("[data-chat-accept]"))) {
      el.disabled = true;
      return chatAfter(runLiveTaskAction(el.dataset.chatAccept, "accept"));
    }
    if ((el = pick("[data-chat-reject-task]"))) return chatAfter(runLiveTaskAction(el.dataset.chatRejectTask, "reject"));
    if ((el = pick("[data-chat-resume]"))) {
      el.disabled = true;
      return chatAfter(resumeLiveCircuit(el.dataset.chatResume));
    }
    if ((el = pick("[data-chat-restart-brain]"))) {
      el.disabled = true;
      return chatAfter(setLiveBrainManaged(el.dataset.chatRestartBrain, true).finally(() => { el.disabled = false; }));
    }
    if ((el = pick("button[data-chat-deliver]"))) return chatAfter(chatDeliver(el));
    if (pick("[data-chat-sync-start]")) return chatSyncThenStart(true);
    if (pick("[data-chat-sync-only]")) return chatSyncThenStart(false);
    if ((el = pick("[data-chat-task]"))) return openChatTask(el.dataset.chatRun, el.dataset.chatTask);
    if (pick("[data-chat-live-more]")) {
      chatState.liveExpanded = !chatState.liveExpanded;
      return renderChatLive(conv, conv ? chatState.feeds.get(conv.conversation_id) : null, conv ? chatConversationRuns(conv, chatState.feeds.get(conv.conversation_id)) : []);
    }
    if ((el = pick("[data-chat-tab]"))) {
      chatState.activeTab = el.dataset.chatTab === "runs" ? "runs" : "chat";
      return renderChatMain();
    }
    if ((el = pick("[data-chat-select-run]"))) {
      chatState.selectedRunId = el.dataset.chatSelectRun || null;
      return renderChatMain();
    }
    if ((el = pick("[data-chat-open-run], [data-chat-overview]"))) {
      const targetRun = el.dataset.chatOpenRun || el.dataset.chatOverview || null;
      chatState.activeTab = "runs";
      if (targetRun) chatState.selectedRunId = targetRun;
      return renderChatMain();
    }
    if (pick("[data-chat-back]")) return closeChatConversation();
    if (!conv) return;
    if (pick("[data-chat-archive]")) return chatArchive(conv, true);
    if (pick("[data-chat-unarchive]")) return chatArchive(conv, false);
    if ((el = pick("[data-chat-stop-run]"))) {
      return Promise.resolve(typeof cancelLiveRun === "function" ? cancelLiveRun(el.dataset.chatStopRun) : null)
        .then(() => syncChatData({ force: true }));
    }
    if (pick("[data-chat-reset-session]")) {
      if (confirm(t("chat.resetSessionConfirm"))) return chatPatch(conv, { reset_session: true });
    }
  });

  chatEl("btn-chat-settings")?.addEventListener("click", () => {
    chatState.settingsOpen = !chatState.settingsOpen;
    renderChatMain();
  });
  chatEl("btn-chat-send")?.addEventListener("click", () => submitChatComposer(false));
  chatEl("btn-chat-start")?.addEventListener("click", () => submitChatComposer(true));
  chatEl("chat-input")?.addEventListener("input", (e) => {
    chatSaveDraft(e.target.value);
    chatFitInput();
  });
  chatEl("chat-scroll")?.addEventListener("scroll", renderChatJump, { passive: true });
  chatEl("chat-jump")?.addEventListener("click", () => {
    const calm = window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;
    [...chatEl("chat-feed").querySelectorAll(".chat-run-card-wait-line")].pop()?.scrollIntoView({ block: "center", behavior: calm ? "auto" : "smooth" });
  });
  chatEl("chat-input")?.addEventListener("keydown", (e) => {
    if (chatEnterSends(e)) {
      e.preventDefault();
      submitChatComposer(false);
    }
  });
  chatEl("chat-autonomy")?.addEventListener("change", (e) => {
    const conv = chatSelectedConversation();
    if (chatState.selectedId === CHAT_NEW) {
      chatState.newAutonomy = e.target.value;
      return;
    }
    if (!conv) return;
    const { runId } = chatAutonomyControl(conv, chatState.feeds.get(conv.conversation_id));
    // A run started outside conversations has no conversation to save to: its own autonomy is changed.
    if (runId) updateLiveRunAutonomy(runId, e.target.value, e.target).then(() => syncChatData({ force: true }));
    else if (!conv.legacy) chatPatch(conv, { autonomy: e.target.value });
  });
  chatEl("chat-brain")?.addEventListener("change", (e) => {
    chatState.newBrainId = e.target.value;
  });
  const verify = chatEl("chat-verify");
  const saveVerify = () => {
    const conv = chatSelectedConversation();
    if (!conv || !verify) return;
    const cmd = verify.value.trim();
    if (cmd === (conv.verification?.[0]?.cmd || "")) return;
    chatPatch(conv, { verification: cmd ? [{ name: "default", cmd, required: true }] : [] });
  };
  verify?.addEventListener("change", saveVerify);
  verify?.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      verify.blur();
    }
  });
  chatEl("btn-chat-agents")?.addEventListener("click", (e) => {
    e.stopPropagation();
    chatState.agentsMenuOpen = !chatState.agentsMenuOpen;
    const conv = chatSelectedConversation();
    renderChatAgentsMenu(conv, conv ? chatState.feeds.get(conv.conversation_id) : null);
  });
  const agentsMenu = chatEl("chat-agents-menu");
  agentsMenu?.addEventListener("click", (e) => e.stopPropagation());
  agentsMenu?.addEventListener("change", (e) => {
    const conv = chatSelectedConversation();
    if (!conv) return;
    if (e.target.matches?.("[data-chat-agents-all]")) return chatPatch(conv, { allowed_agents: [] });
    const chosen = [...agentsMenu.querySelectorAll("[data-chat-agent]")].filter((box) => box.checked).map((box) => box.dataset.chatAgent);
    chatPatch(conv, { allowed_agents: chosen });
  });
  document.addEventListener("click", () => {
    if (!chatState.agentsMenuOpen) return;
    chatState.agentsMenuOpen = false;
    chatEl("chat-agents-menu")?.classList.add("hidden");
  });
}

/** Run mode entry (called by `renderRunMode`): render from what is loaded, then fetch what changed. */
function renderChatCenter() {
  bindChatEvents();
  // Conversations live in the Broker: only a registered project has them.
  const projectId = appState.live.connected && appState.live.projectRegistered ? appState.live.projectId || null : null;
  // F61 ⑥: the conversations of the selected canvas; another canvas of the same project has its own list.
  const canvasId = projectId ? getActiveCanvas()?.id || null : null;
  chatEl("btn-project-files")?.classList.toggle("hidden", !projectId);
  if (projectId !== chatState.projectId || canvasId !== chatState.canvasId) {
    chatState.projectId = projectId;
    chatState.canvasId = canvasId;
    chatState.list = [];
    chatState.listLoaded = false;
    chatState.listError = null;
    chatState.selectedId = null;
    chatState.autoSelected = false;
    chatState.feeds = new Map();
    chatState.activeTab = "chat";
    chatState.selectedRunId = null;
    chatState.lag = null;
    chatState.lastSyncAt = 0; // read the new list now, not at the next throttled sync
  }
  // A run focused elsewhere (inbox, links) opens the conversation it belongs to, on the Runs tab; a run of the
  // open conversation (its task drawer) changes nothing.
  const focused = appState.focusedRunId;
  if (focused && focused !== chatState.lastFocusedRunId && chatState.listLoaded) {
    chatState.lastFocusedRunId = focused;
    const owner = chatConversationOfRun(focused);
    // F61 ⑥: a run of another canvas of this project (an inbox item, a link) is not in this canvas's list: show
    // its canvas, where its conversation is.
    const runCanvas = owner.startsWith("run:") ? chatOtherCanvasOfRun(focused) : null;
    if (runCanvas) {
      chatState.lastFocusedRunId = null;
      appState.live.projectByCanvas.set(runCanvas, projectId);
      Promise.resolve().then(() => selectCanvas(runCanvas, { focusedRunId: focused }));
    } else if (owner !== chatState.selectedId) {
      chatState.selectedId = owner;
      chatState.autoSelected = true;
      chatState.activeTab = "runs";
      chatState.selectedRunId = focused;
      chatState.agentsMenuOpen = false;
    }
  }
  renderChatList();
  renderChatMain();
  syncChatData();
}
