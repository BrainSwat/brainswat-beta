/* Topology Studio · Sign in again without leaving the page, when the server no longer accepts this browser's cookie.
   Classic script sharing the global scope; load order is set in index.html. */

let signInDismissed = false;

/** Every refused request asks; after the operator closed the window, only something they do themselves opens it again. */
function requestSignIn({ background = false } = {}) {
  const modal = document.getElementById("sign-in-modal");
  if (!modal || !modal.classList.contains("hidden") || (background && signInDismissed)) return;
  document.getElementById("sign-in-error").textContent = "";
  modal.classList.remove("hidden");
  document.getElementById("sign-in-token").focus();
}

/** The sign-in gate marks its own refusals, so another 401 (a Git host's, for example) never asks for this token. */
function isSignedOut(res) {
  return res.status === 401 && Boolean(res.headers?.get?.("WWW-Authenticate")?.includes("ma-studio"));
}

function closeSignIn() {
  signInDismissed = true;
  document.getElementById("sign-in-modal")?.classList.add("hidden");
}

async function submitSignIn(event) {
  event.preventDefault();
  const input = document.getElementById("sign-in-token");
  const error = document.getElementById("sign-in-error");
  const button = document.getElementById("btn-sign-in");
  error.textContent = "";
  button.disabled = true;
  try {
    const res = await fetch("/login", {
      method: "POST",
      headers: studioHeaders({ "Content-Type": "application/json" }),
      body: JSON.stringify({ token: input.value.trim() }),
    });
    if (!res.ok) {
      error.textContent = t(res.status === 401 ? "signIn.badToken" : "signIn.failed");
      input.select();
      return;
    }
    input.value = "";
    document.getElementById("sign-in-modal").classList.add("hidden");
    signInDismissed = false;
    await reconnectBroker();
  } catch {
    error.textContent = t("signIn.failed");
  } finally {
    button.disabled = false;
  }
}

function copySignInCommand() {
  getSelection().selectAllChildren(document.getElementById("sign-in-command")); // the clipboard API is missing on plain http
  if (document.execCommand("copy")) showToast(t("nh.copiedToast", { label: "bswat login" }), "success");
}

function bindSignIn() {
  document.getElementById("sign-in-form")?.addEventListener("submit", submitSignIn);
  document.getElementById("btn-close-sign-in")?.addEventListener("click", closeSignIn);
  document.getElementById("btn-copy-sign-in")?.addEventListener("click", copySignInCommand);
}
