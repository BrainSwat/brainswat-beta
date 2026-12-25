"""Default `base_prompt` for new Agent cards, by role and product (F40), and recognition of old placeholders.

A card's `base_prompt` goes into the compiled topology block: the agent reads its own, and a Brain reads each
teammate's under section 2, so an executor's prompt doubles as the profile the Brain routes by. Keep the first line
a one-line summary: it is also the hint shown two hops away. The Brain prompt is `ma_worker/templates/BRAIN.md`,
next to the executor guides the Worker puts in front of every task.
"""

from __future__ import annotations

import hashlib
import importlib.util
from functools import lru_cache
from pathlib import Path
from typing import Any

from ma_studio.models import is_legacy_default_prompt

ROLES = ("brain", "executor", "reviewer")
ANY_PROVIDER = "*"

_EXECUTOR_STRENGTHS = {
    "codex": "Codex CLI. Strong at precise backend changes, refactors, unit tests and static review.",
    "claude_code": "Claude Code CLI. Strong at multi-file changes that need design judgement, debugging, tests and docs.",
    "agy": "AGY (Antigravity). Strong at frontend/UI work, browser end-to-end checks with screenshots, and research.",
    "dsh": "DeepSeek Harness. Good at everyday code changes, scripts and tests on DeepSeek models, paid by use.",
}

_EXECUTOR_RULES = (
    "- Works only inside the isolated worktree of each task and within its scope; never touches protected branches.\n"
    "- Proves each change: runs the relevant tests before finishing; the Worker's verification decides acceptance.\n"
    "- Reports blockers and decisions it cannot make instead of guessing."
)

_REVIEWER_PROMPT = (
    "Reviewer: reviews teammates' changes in read-only tasks and reports concrete findings.\n"
    "- Checks the diff against the acceptance criteria and runs the relevant tests; never edits the worktree.\n"
    "- Reports correctness bugs, missed edge cases, scope creep and weakened tests first, each with file, line, "
    "root cause and a fix.\n"
    "- Reports only what it verified, and says what it could not check."
)



def _templates_dir() -> Path:
    # Locate ma_worker without importing it (its package pulls in the Worker's dependencies).
    spec = importlib.util.find_spec("ma_worker")
    if spec is None or not spec.submodule_search_locations:
        raise RuntimeError("ma_worker package not found")
    return Path(next(iter(spec.submodule_search_locations))) / "templates"


@lru_cache(maxsize=1)
def _brain_prompt() -> str:
    return (_templates_dir() / "BRAIN.md").read_text(encoding="utf-8").strip()


def default_agent_prompt(role: str, provider_type: str | None = None) -> str:
    """The preset `base_prompt` for a new card. Unknown roles count as executors."""
    if role == "brain":
        return _brain_prompt()
    if role == "reviewer":
        return _REVIEWER_PROMPT
    strength = _EXECUTOR_STRENGTHS.get(str(provider_type or ""))
    head = "Executor: implements the tasks dispatched to it and hands back verified changes."
    return f"{head}\n- {strength}\n{_EXECUTOR_RULES}" if strength else f"{head}\n{_EXECUTOR_RULES}"


def default_agent_prompts() -> dict[str, dict[str, str]]:
    """Every preset, for the Studio client: `{role: {provider_type or "*": text}}`."""
    return {
        role: {
            ANY_PROVIDER: default_agent_prompt(role),
            **{provider: default_agent_prompt(role, provider) for provider in _EXECUTOR_STRENGTHS},
        }
        for role in ROLES
    }


# SHA-256 of stripped LF text from git log --follow -p through 801308e:
# ma_worker/templates/BRAIN.md and every provider (including *) from agent_prompts.py.
# Append every current default and retain older digests. Studio stores reviewer presets
# and presets outside the card's role as literal text that must survive template changes.
_SHIPPED_DIGESTS = {
    "brain": {
        "240e464f13f8b42da2e1f017d0e3adac14804be0f92700dd32a774ebc5579d1a",
        "d2ce9ab60fee4d9471033d59d4e4b7641933d34ae3aad46d5e45a12b2238a50c",
        "32fed6ff321d572b1cb64bf5ad45d529cac75e6cde36f4efc96d9b9105c1fee1",
        "be2058e56fd2834fd52fee2bbdf3f22600bce60818eef2520093f266d34b6a4c",
        "ffdece0297e09cbf06f0313b83a3e841ff0ee355669f812ca4ba1874448d961e",
        "15295181d047b182441431acd10a6004bc27bdb814fd85e951379506fee02d19",
        "c819ec82605b323b0b2ef6f700be8561d80162bc7e369143cae1d0c4f238ffa1",
        "e82350280355ed3c4c94a46cc0b030f3d0b3984d1d6d3b5ac727f2cdac6fe3dd",
        "df67fcf6f363400b497911248bc7ad0d5c95126fb298536c7117abf5ef00a9d2",
        "eab7b32332f59b1eaa467f991d33e6ecb7ac58325639fddcd6d2b5733916bd69",
        "165338b1472f3ee294302319673ab290cd66bc19d614b9916ba7b24c0fb7459b",
        "83cbfea23cb728daf58ec22a9188983eea25f7dac2d093db53a0f03df6d1a5ae",
        "3405107dee57073cc207432179bce9692774abb5023de44af577e272e54250a0",
        "866b8624f7304b96d00501019a314cb11103cf437c807feda7b39e72486e285e",
        "d6247669f63dd15cdec9488496523c02336fe44d021f30afb5c9ebc8dd41c25b",
        "d856797067c4c4af9e60e7b77086a91b66bd9a3e3c8c4d2e04197bb39e52be9f",
        "8a5fb82efd7962fd83f6a29ab239d128dbbf5a3d93926140278a3f24028ea89d",
        "f411042ccc116bfe569ef53b11b5357b4b294da9a7553063d24fb3838a780b44",
        "950adc28435763ba2d35bd1a50499d51e94d7140cac24ec10097ae658aab2993",
        "cd26e2ce0ef47255272f93fad502ce65bac6dceaea9d059bf51dcd20be65b668",
        "431b14cf081367f271ab1803200dfce48e9cc7b70f19717898c85555be0b40b3",
        "f319ba8532dfbe62282d30b50cc92466cb7fcc65b6e5fc15db9dda7bf8bd155c",
        "4e4d66fe5c997f57e180baccc7345808251f8ef30665b1790cfdbd2b60674045",
    },
    "executor": {
        "85f071dbd7a2fa92e55eba58fd728d275c898be258cdf6484823f0d259e1491e",
        "e8e616957ee8ce9b13dd7296e67f803196d6c1a9b8ce75a0176680ed130c93aa",
        "790bb1df846b6d9ca23ccf8682512beafe8e11abba8bd693e1bd31f3e5d41c9a",
        "b835bf0cce5c28b69336f32650eef87c0cae64bd9433c72af3deff44ce322bfb",
        "74e50f300a6fc2a62e7c9e0e39524ec58bcd9dd6351e439c0df20c65f65736c2",
    },
    "reviewer": {
        "fdb3318272786cf4b038fb2f666be4114a853d777600317dcf7a9c8d29e79975",
    },
}


def _digest(text: str) -> str:
    return hashlib.sha256(text.replace("\r\n", "\n").replace("\r", "\n").strip().encode("utf-8")).hexdigest()


@lru_cache(maxsize=1)
def _preset_digests() -> dict[str, set[str]]:
    return {
        role: _SHIPPED_DIGESTS[role] | {_digest(text) for text in providers.values()}
        for role, providers in default_agent_prompts().items()
    }


def agent_prompt(agent: dict[str, Any], canvas: dict[str, Any] | None, agent_ids: set[str], *, stored: bool = False) -> str:
    """Empty means follow the canvas role. Reviewer is a selectable worker preset, not a canvas role."""
    from ma_studio.sync_engine import is_brain_agent

    text = agent.get("base_prompt") or ""
    provider = (agent.get("provider") or {}).get("type")
    role = "brain" if is_brain_agent(agent, canvas, agent_ids) else "executor"
    if text.strip() and not is_legacy_default_prompt(text):
        digest = _digest(text)
        presets = _preset_digests()
        if digest in presets["reviewer"]:
            return default_agent_prompt("reviewer", provider)
        if digest not in presets[role]:
            return text
    return "" if stored else default_agent_prompt(role, provider)


def upgrade_legacy_prompts(state: dict[str, Any], *, agents_only: bool = False) -> bool:
    """Canonicalise old Agent presets and clear legacy project/environment placeholders."""
    inventory = state.get("inventory") if isinstance(state, dict) else None
    if not isinstance(inventory, dict):
        return False
    canvases = [c for c in state.get("canvases") or [] if isinstance(c, dict)]
    canvas = next((c for c in canvases if c.get("id") == state.get("active_canvas_id")), canvases[0] if canvases else None)
    agent_ids = {a.get("id") for a in inventory.get("agents") or [] if isinstance(a, dict)}
    changed = False
    buckets = ("agents",) if agents_only else ("agents", "projects", "envs")
    for bucket in buckets:
        for entity in inventory.get(bucket) or []:
            if not isinstance(entity, dict):
                continue
            if bucket == "agents" and entity.get("id"):
                prompt = agent_prompt(entity, canvas, agent_ids, stored=True)
            elif is_legacy_default_prompt(entity.get("base_prompt")):
                prompt = ""
            else:
                continue
            if prompt != entity.get("base_prompt", ""):
                entity["base_prompt"] = prompt
                changed = True
    return changed
