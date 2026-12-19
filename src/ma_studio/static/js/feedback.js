/* Topology Studio · "Report a problem" (beta): version and system filled in, diagnostics downloaded, nothing sent.
   Classic script sharing the global scope; load order is set in index.html. */

let feedbackAbout = null;

/** GitHub fills an issue form's fields from the query parameters named after their ids (.github/ISSUE_TEMPLATE/bug.yml). */
function feedbackIssueUrl(about) {
  const params = new URLSearchParams({
    template: "bug.yml",
    version: about.build ? `${about.version} (${about.build.slice(0, 8)})` : about.version,
    system: about.system,
  });
  return `${about.new_issue_url}?${params}`;
}

function renderFeedback(error = "") {
  const body = document.getElementById("feedback-body");
  const link = document.getElementById("btn-feedback-github");
  if (!body || !link) return;
  link.classList.toggle("hidden", !feedbackAbout);
  if (!feedbackAbout) {
    body.innerHTML = `<p class="${error ? "feedback-error" : "muted"}">${esc(error || t("feedback.loading"))}</p>`;
    return;
  }
  link.href = feedbackIssueUrl(feedbackAbout);
  body.innerHTML = `
    <dl class="feedback-facts">
      <dt>${esc(t("feedback.version"))}</dt><dd>${esc(feedbackAbout.version)}${feedbackAbout.build ? ` <span class="muted">${esc(feedbackAbout.build.slice(0, 8))}</span>` : ""}</dd>
      <dt>${esc(t("feedback.system"))}</dt><dd>${esc(feedbackAbout.system)}</dd>
    </dl>
    <p>${esc(t("feedback.filled"))}</p>
    <p><strong>${esc(t("feedback.diagTitle"))}</strong> ${esc(t("feedback.diagDesc"))}</p>
    <p class="muted text-xs">${esc(t("feedback.public"))}</p>`;
}

async function openFeedback() {
  document.getElementById("feedback-modal")?.classList.remove("hidden");
  renderFeedback();
  try {
    feedbackAbout = await apiFetch("/api/live/about");
    renderFeedback();
  } catch (err) {
    renderFeedback(err.message);
  }
}

function closeFeedback() {
  document.getElementById("feedback-modal")?.classList.add("hidden");
}

function bindFeedback() {
  document.getElementById("btn-feedback")?.addEventListener("click", openFeedback);
  document.getElementById("btn-phone-feedback")?.addEventListener("click", () => {
    document.getElementById("phone-overflow-menu")?.classList.add("hidden");
    document.getElementById("btn-phone-more")?.setAttribute("aria-expanded", "false");
    openFeedback();
  });
  document.getElementById("btn-close-feedback")?.addEventListener("click", closeFeedback);
  document.getElementById("feedback-modal")?.addEventListener("click", (e) => {
    if (e.target.id === "feedback-modal") closeFeedback();
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") closeFeedback();
  });
}
