"""Node pairing, credentials, executor configs and remote diagnostics."""

from __future__ import annotations

import asyncio
import hashlib
import re
import secrets
import time
import uuid
from datetime import datetime, timezone
from functools import cached_property
from math import ceil
from sqlite3 import Connection
from typing import Any

from ma_broker.scheduling.brain_stall import _brain_quota
from ma_broker.scheduling.brain_turns import BRAIN_QUOTA_REFRESH_TIMEOUT_SEC
from ma_broker.scheduling.common import StateConflictError, acp_program
from ma_broker.scheduling.balance import out_of_balance, without_amounts
from ma_broker.scheduling.dispatch import _node_allows_executor, _utc_timestamp, account_exhausted_reset_at
from ma_broker.scheduling.node_imports import NODE_DIRECTORY_KINDS
from ma_core.config import utc_now_iso
from ma_core.instruction_files import valid_instruction_filename
from ma_core.messages import received_json as _detail_message, tr
from ma_core.release import Release
from ma_core.schemas import validate_payload
from ma_core.version import build_id, package_version, version_status


# A handed-out diagnostic without a result after this long is handed out again, at most this many times in all.
DIAGNOSTIC_REDISPATCH_SEC = 600
DIAGNOSTIC_MAX_DISPATCHES = 3
CANCELLED_LEASES_SHOWN_SEC = 600
CLI_KINDS = ("install_cli", "update_cli")
# Allow 600s for Node.js and the 900s installer, plus discovery and reporting. Never replay a potentially completed install.
CLI_RESULT_TIMEOUT_SEC = 1800
CLI_STEPS = ("node", "unpack", "install")  # what an installation says it is doing (`ma_worker/cli_install.py`)
ACCOUNT_REFRESH_COOLDOWN_SEC = 30
BRAIN_QUOTA_REFRESH_INTERVAL_SEC = 600
# F58: Workers that handle `upgrade_worker` say so; older ones are upgraded by hand once.
SELF_UPGRADE_CAPABILITY = "worker.self_upgrade"
# B126: these Workers hold an upgrade until their in-flight work is done; older ones refuse it while busy.
UPGRADE_WHEN_IDLE_CAPABILITY = "worker.upgrade_when_idle"
UPGRADE_DETAIL_MAX_CHARS = 300
# The Worker's upgrade helper gives up (and rolls back) within 5 minutes; a node still away well after that did not
# come back, and a Worker that never polls again never reaches the unanswered-diagnostic timeout.
UPGRADE_LOST_AFTER_SEC = 900
# B126: an upgrade request without a verdict this long after it was made is stored as failed, so Studio stops showing
# it in progress and the operator can ask again. It covers the Worker's wait for idle (600s), its download (540s) and
# the helper (300s), and equals the unanswered-diagnostic bound (3 dispatches, 600s apart), which only a polling
# Worker reaches.
UPGRADE_DEADLINE_SEC = 1800
# Claude auth status only reads login state. Custom and mock adapters have no live quota probe. DeepSeek Harness has no
# quota: what is read again is its account's balance.
QUOTA_REFRESH_EXECUTOR_TYPES = frozenset({"codex", "agy", "dsh"})


def quota_refresh_supported(executor: dict[str, Any]) -> bool:
    """Whether its quota or balance can be read on demand. Claude Code tells its quota only during a task, but one that
    another provider bills has a balance to read."""
    return executor["executor_type"] in QUOTA_REFRESH_EXECUTOR_TYPES or "balance" in (executor.get("account") or {})


# Left out of the node list, which every open page asks for every few seconds: what a Brain's turn was told and did, and
# the instruction files older versions wrote. The diagnostic's own route has them.
_LONG_DIAG_FIELDS = ("prompt", "markdown", "turn_steps", "turn_step_messages", "turn_reply")


class AccountRefreshRateLimitError(Exception):
    def __init__(self, retry_after: int) -> None:
        super().__init__("Account refresh requested too recently")
        self.retry_after = retry_after


class NodesMixin:
    @staticmethod
    def _carry_verification_programs(registration: dict[str, Any], previous: dict[str, Any] | None) -> bool:
        # Called by `register_worker` (dispatch mixin) inside its transaction.
        return carry_verification_programs(registration, previous)

    def _suffix_names_taken_elsewhere_in_tx(self, conn, node_id: str, entries: list[dict[str, Any]]) -> None:
        """Rename auto-enabled executors whose Agent ID another node already uses (B46).

        Every node seeds the same IDs (`local-codex-1`, ...); two nodes sharing one would race for its tasks, while
        the canvas shows a single card. Taken means configured on, or registered by, any other node. The new name
        is `<id>-<node>` (cut to the 32-character limit), with a counter appended if even that is taken.
        """
        taken: set[str] = {
            str(row["agent_id"])
            for row in conn.execute("SELECT agent_id FROM node_executor_configs WHERE node_id != ?", (node_id,))
        }
        for row in conn.execute("SELECT registration_json FROM worker_nodes WHERE node_id != ?", (node_id,)):
            for executor in (self.storage.loads(row["registration_json"], {}) or {}).get("executors") or []:
                if executor.get("agent_id"):
                    taken.add(str(executor["agent_id"]))
        used = {str(entry["agent_id"]) for entry in entries}
        for entry in entries:
            original = str(entry["agent_id"])
            if original not in taken:
                continue
            counter = 1
            while True:
                # The counter is appended last and never cut, so every round yields a new name.
                count = f"-{counter}" if counter > 1 else ""
                candidate = f"{original}-{node_id}"[: 32 - len(count)].rstrip("-_") + count
                if candidate != original and candidate not in taken and candidate not in used:
                    break
                counter += 1
            used.discard(original)
            used.add(candidate)
            entry["agent_id"] = candidate

    def with_free_names(self, node_id: str, tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """A node's discovered tools, each recommended Agent ID one that no other node uses: a computer that joined before
        this one had a team may have taken `local-codex-1`."""
        tools = [tool for tool in tools if tool.get("recommended_agent_id")]
        entries = [{"agent_id": tool["recommended_agent_id"]} for tool in tools]
        with self.storage.transaction() as conn:
            self._suffix_names_taken_elsewhere_in_tx(conn, node_id, entries)
        return [{**tool, "recommended_agent_id": entry["agent_id"]} for tool, entry in zip(tools, entries, strict=True)]

    def _node_id_for_pairing_in_tx(self, conn: Connection, node_id: str, host_os: str) -> str:
        """`<id>-<os>` when the ID belongs to another machine: WSL and its Windows host share one host name (B142).

        Another machine means the server's built-in Worker, which never paired, or a node on another system. The
        same machine pairing again keeps its ID.
        """
        row = conn.execute("SELECT registration_json FROM worker_nodes WHERE node_id = ?", (node_id,)).fetchone()
        if row is None:
            return node_id
        registered_os = (self.storage.loads(row["registration_json"], {}) or {}).get("host_os")
        paired = conn.execute("SELECT 1 FROM node_credentials WHERE node_id = ?", (node_id,)).fetchone()
        if paired and registered_os in (None, host_os):
            return node_id
        suffix = f"-{re.sub(r'[^a-z0-9]', '', host_os.lower()) or 'node'}"
        return node_id[: 32 - len(suffix)].rstrip("-_") + suffix

    def create_pairing_token(
        self,
        *,
        label: str = "",
        suggested_node_id: str | None = None,
        network_hint: str | None = None,
        ttl_sec: int = 600,
        fixed_node: bool = False,
    ) -> dict[str, Any]:
        """`fixed_node`: whoever pairs with it becomes `suggested_node_id` and nothing else."""
        ttl = max(60, min(int(ttl_sec), 3600))
        raw_token = f"map_{secrets.token_urlsafe(24)}"
        token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
        now_iso = utc_now_iso()
        expires_at = time.time() + ttl
        with self.storage.transaction() as conn:
            conn.execute(
                """
                INSERT INTO pairing_tokens
                    (token_hash, label, suggested_node_id, network_hint, created_at, expires_at, fixed_node)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (token_hash, label[:120], suggested_node_id, network_hint, now_iso, expires_at, int(fixed_node)),
            )
        return {
            "pairing_token": raw_token,
            "label": label[:120],
            "suggested_node_id": suggested_node_id,
            "network_hint": network_hint or self.config.network_mode,
            "ttl_sec": ttl,
            "expires_at": expires_at,
            "created_at": now_iso,
        }

    def pair_worker_node(
        self,
        *,
        pairing_token: str,
        node_id: str | None = None,
        host_os: str = "windows",
        network_mode: str = "local",
        discovered_tools: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        tools = list(discovered_tools or [])
        if not pairing_token:
            raise ValueError("Missing pairing_token")
        token_hash = hashlib.sha256(pairing_token.encode("utf-8")).hexdigest()
        now_ts = time.time()
        now_iso = utc_now_iso()
        events: list[dict[str, Any]] = []

        with self.storage.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM pairing_tokens WHERE token_hash = ?",
                (token_hash,),
            ).fetchone()
            if not row:
                raise PermissionError("Invalid pairing token")
            if row["used_at"] is not None:
                raise PermissionError("Pairing token has already been used")
            if float(row["expires_at"]) < now_ts:
                raise PermissionError("Pairing token has expired")

            if row["fixed_node"]:
                chosen_id = str(row["suggested_node_id"])
                conn.execute("UPDATE tailnet_nodes SET joined_at = ? WHERE node_id = ?", (now_iso, chosen_id))
            else:
                chosen_id = (node_id or row["suggested_node_id"] or f"node-{uuid.uuid4().hex[:6]}").strip().lower()
                chosen_id = re.sub(r"[^a-z0-9_-]", "-", chosen_id).strip("-_")[:32]
                if not chosen_id or not chosen_id[0].isalnum():
                    chosen_id = f"node-{uuid.uuid4().hex[:6]}"
                if conn.execute("SELECT 1 FROM tailnet_nodes WHERE node_id = ?", (chosen_id,)).fetchone():
                    chosen_id = self._free_node_id_in_tx(conn, chosen_id)  # that name is a joined computer's own
                else:
                    chosen_id = self._node_id_for_pairing_in_tx(conn, chosen_id, host_os)

            issued_token = f"maw_{secrets.token_urlsafe(24)}"
            issued_hmac = secrets.token_urlsafe(32)
            conn.execute(
                """
                INSERT INTO node_credentials (node_id, worker_token, hmac_secret, issued_at, revoked_at)
                VALUES (?, ?, ?, ?, NULL)
                ON CONFLICT(node_id) DO UPDATE SET
                    worker_token = excluded.worker_token,
                    hmac_secret = excluded.hmac_secret,
                    issued_at = excluded.issued_at,
                    revoked_at = NULL
                """,
                (chosen_id, issued_token, issued_hmac, now_iso),
            )
            conn.execute(
                "UPDATE pairing_tokens SET used_at = ?, used_by_node_id = ? WHERE token_hash = ?",
                (now_iso, chosen_id, token_hash),
            )
            # Pairing is an explicit operator act: it issues fresh credentials and brings a retired node back.
            self._mark_node_admin_in_tx(conn, chosen_id, managed=True, retired=False)

            existing_cfgs = conn.execute(
                "SELECT agent_id, config_json, enabled FROM node_executor_configs WHERE node_id = ?",
                (chosen_id,),
            ).fetchall()
            seeded_executors: list[dict[str, Any]] = []
            if existing_cfgs:
                seeded_executors = [
                    {**self.storage.loads(r["config_json"]), "enabled": bool(r["enabled"])}
                    for r in existing_cfgs
                ]
            else:
                import os

                include_mock = os.environ.get("MA_DISABLE_MOCK", "").strip() != "1"
                defaults: list[dict[str, Any]] = []
                seen_ids: set[str] = set()
                if include_mock:
                    defaults.append(
                        {
                            "agent_id": "local-mock-1",
                            "executor_type": "mock",
                            "adapter_mode": "mock",
                            "max_concurrency": 2,
                            "enabled": True,
                        }
                    )
                    seen_ids.add("local-mock-1")
                for tool in tools:
                    if not tool.get("available"):
                        continue
                    agent_id = str(tool.get("recommended_agent_id") or "").strip().lower()
                    if not agent_id or agent_id in seen_ids:
                        continue
                    etype = str(tool.get("executor_type") or "custom")
                    if etype == "mock" and not include_mock:
                        continue
                    if etype not in ("mock", "codex", "claude_code", "agy", "dsh", "custom", "acp"):
                        continue
                    if etype == "acp" and not tool.get("command"):
                        continue
                    entry: dict[str, Any] = {
                        "agent_id": agent_id,
                        "executor_type": etype,
                        "adapter_mode": tool.get("adapter_mode") or "cli_exec",
                        "binary": tool.get("binary") or ("claude" if etype == "claude_code" else etype),
                        "max_concurrency": 1,
                        # An ACP agent runs without a sandbox and may send code to whatever model provider it is
                        # set up with: it is listed but off until the operator turns it on.
                        "enabled": etype != "acp",
                    }
                    if etype == "custom" and tool.get("command_template"):
                        entry["command_template"] = tool["command_template"]
                    if etype == "acp":
                        entry["command"] = [str(part) for part in tool["command"]]
                    defaults.append(entry)
                    seen_ids.add(agent_id)

                self._suffix_names_taken_elsewhere_in_tx(conn, chosen_id, defaults)
                for entry in defaults:
                    conn.execute(
                        """
                        INSERT INTO node_executor_configs (node_id, agent_id, config_json, enabled, updated_at)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (chosen_id, entry["agent_id"], self.storage.dumps(entry), int(bool(entry["enabled"])), now_iso),
                    )
                seeded_executors = defaults

            events.append(
                self._emit_event(
                    conn=conn,
                    event_type="node.paired",
                    severity="INFO",
                    project_id="_global",
                    actor_kind="local_worker",
                    actor_id=chosen_id,
                    summary=f"Node '{chosen_id}' ({host_os}) paired via zero-config token ({len(seeded_executors)} executors seeded)",
                    payload={"host_os": host_os, "network_mode": network_mode},
                )
            )

        self._broadcast_events(events)
        return {
            "node_id": chosen_id,
            "worker_token": issued_token,
            "hmac_secret": issued_hmac,
            "network_mode": row["network_hint"] or network_mode,
            "executors": seeded_executors,
        }

    def get_node_credentials(
        self,
        *,
        node_id: str | None = None,
        worker_token: str | None = None,
    ) -> dict[str, Any] | None:
        if node_id:
            row = self.storage.query_one(
                "SELECT * FROM node_credentials WHERE node_id = ? AND revoked_at IS NULL",
                (node_id,),
            )
            if row and (worker_token is None or row["worker_token"] == worker_token):
                return row
        if worker_token:
            return self.storage.query_one(
                "SELECT * FROM node_credentials WHERE worker_token = ? AND revoked_at IS NULL",
                (worker_token,),
            )
        return None

    def _adopt_registered_executors_in_tx(self, conn, node_id: str, *, skip_agent_id: str, now_iso: str) -> None:
        """Keep what an unmanaged node is running when the Broker starts managing its executor list (U29).

        Once a node has any Broker-side config, that list is all it may run (F05). Without this, enabling the first
        CLI on a node silently unloaded the executors it ran from local config, such as the built-in mock.
        """
        admin = conn.execute("SELECT executors_managed FROM node_admin WHERE node_id = ?", (node_id,)).fetchone()
        if admin and admin["executors_managed"]:
            return
        if conn.execute("SELECT 1 FROM node_executor_configs WHERE node_id = ? LIMIT 1", (node_id,)).fetchone():
            return
        row = conn.execute("SELECT registration_json FROM worker_nodes WHERE node_id = ?", (node_id,)).fetchone()
        registration = self.storage.loads(row["registration_json"], {}) if row else {}
        for executor in (registration or {}).get("executors") or []:
            agent_id = str(executor.get("agent_id") or "").strip().lower()
            executor_type = str(executor.get("executor_type") or "").strip().lower()
            if not agent_id or agent_id == skip_agent_id or executor_type not in ("mock", "codex", "claude_code", "agy", "dsh"):
                continue  # A custom CLI or ACP agent needs its command, which a registration does not carry.
            config = {
                "agent_id": agent_id,
                "executor_type": executor_type,
                "adapter_mode": str(executor.get("adapter_mode") or ("mock" if executor_type == "mock" else "cli_exec")),
                "binary": "claude" if executor_type == "claude_code" else executor_type,
                "max_concurrency": max(1, min(int(executor.get("max_concurrency") or 1), 16)),
                "enabled": True,
            }
            conn.execute(
                "INSERT OR IGNORE INTO node_executor_configs (node_id, agent_id, config_json, enabled, updated_at)"
                " VALUES (?, ?, ?, 1, ?)",
                (node_id, agent_id, self.storage.dumps(config), now_iso),
            )

    def upsert_node_executor(self, node_id: str, executor_cfg: dict[str, Any]) -> dict[str, Any]:
        agent_id = str(executor_cfg.get("agent_id") or "").strip().lower()
        if not re.match(r"^[a-z0-9][a-z0-9_-]{1,31}$", agent_id):
            raise ValueError("agent_id must match ^[a-z0-9][a-z0-9_-]{1,31}$")
        executor_type = str(executor_cfg.get("executor_type") or "").strip().lower()
        if executor_type not in ("mock", "codex", "claude_code", "agy", "dsh", "custom", "acp"):
            raise ValueError("executor_type must be one of mock, codex, claude_code, agy, dsh, custom, acp")
        if executor_type == "custom" and not str(executor_cfg.get("command_template") or "").strip():
            raise ValueError("custom executor requires command_template")
        command: list[str] = []
        if executor_type == "acp":
            # The launch argv of the ACP agent, e.g. ["opencode", "acp"]; one string is split on whitespace.
            raw_command = executor_cfg.get("command")
            raw_command = raw_command.split() if isinstance(raw_command, str) else raw_command
            if not isinstance(raw_command, list) or any(not isinstance(part, str) for part in raw_command):
                raise ValueError("acp executor requires command: the agent's launch command as a list of strings")
            command = [part for part in raw_command if part.strip()]
            if not command:
                raise ValueError("acp executor requires command: the agent's launch command as a list of strings")
        if str(executor_cfg.get("adapter_mode") or "") == "desktop_api":
            raise ValueError("adapter_mode 'desktop_api' (AGY Desktop bridge) was removed; use 'cli_exec'")

        # Broker-only metadata. Keep it out of the config_json sent to the Worker.
        label = executor_cfg.get("account_label", "")
        if not isinstance(label, str):
            raise ValueError("account_label must be a string")
        label = label.strip()
        if len(label) > 64 or not re.fullmatch(r"[\w .-]*", label):
            raise ValueError("account_label allows up to 64 letters, digits, spaces, dots, underscores or hyphens")

        raw_effort = str(executor_cfg.get("reasoning_effort") or "").strip().lower()
        if executor_type == "acp":  # the agent names its own levels, per model
            if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", raw_effort):
                raw_effort = ""
        elif raw_effort not in ("", "low", "medium", "high", "xhigh", "max", "ultra"):
            raw_effort = raw_effort if (executor_type, raw_effort) == ("dsh", "off") else ""

        normalized: dict[str, Any] = {
            "agent_id": agent_id,
            "executor_type": executor_type,
            "adapter_mode": str(
                executor_cfg.get("adapter_mode")
                or ("mock" if executor_type == "mock" else "cli_exec")
            ),
            "binary": str(
                executor_cfg.get("binary")
                or (command[0] if command else "claude" if executor_type == "claude_code" else executor_type)
            ),
            "model_hint": str(executor_cfg.get("model_hint") or "").strip(),
            "reasoning_effort": raw_effort,
            "max_concurrency": max(1, min(int(executor_cfg.get("max_concurrency", 1)), 16)),
            "enabled": bool(executor_cfg.get("enabled", True)),
        }
        if executor_cfg.get("command_template"):
            normalized["command_template"] = str(executor_cfg["command_template"])
            if executor_type == "custom" and not executor_cfg.get("binary"):  # what the Worker looks for to say it is there
                program = re.match(r"""\s*(?:"([^"]+)"|'([^']+)'|(\S+))""", normalized["command_template"])
                normalized["binary"] = next(filter(None, program.groups())) if program else executor_type
        if command:
            normalized["command"] = command
        if executor_cfg.get("capabilities"):
            normalized["capabilities"] = list(executor_cfg["capabilities"])
        if executor_type == "claude_code" and "allowed_tools" in executor_cfg:
            allowed_tools = executor_cfg["allowed_tools"]
            if not isinstance(allowed_tools, list) or any(
                not isinstance(tool, str) or not tool.strip() or tool.startswith("-") for tool in allowed_tools
            ):
                raise ValueError("allowed_tools must be a list of nonempty Claude Code tool rules")
            normalized["allowed_tools"] = allowed_tools
        instruction_file = str(executor_cfg.get("instruction_file") or "").strip()
        if instruction_file:
            if executor_type not in ("custom", "acp") or not valid_instruction_filename(instruction_file):
                raise ValueError(
                    "instruction_file must be a plain .md file name and only applies to custom and acp executors"
                )
            normalized["instruction_file"] = instruction_file
        auth_mode = str(executor_cfg.get("auth_mode") or "").strip().lower()
        if executor_type == "custom" and auth_mode in ("subscription", "api", "unknown"):
            normalized["auth_mode"] = auth_mode

        now_iso = utc_now_iso()
        events: list[dict[str, Any]] = []
        with self.storage.transaction() as conn:
            model_hint = normalized["model_hint"]
            if model_hint:
                row = conn.execute("SELECT registration_json FROM worker_nodes WHERE node_id = ?", (node_id,)).fetchone()
                registration = self.storage.loads(row["registration_json"], {}) if row else {}
                reported = next(
                    (ex for ex in registration.get("executors", []) if ex["agent_id"] == agent_id),
                    {},
                )
                models = reported.get("available_models") or []
                if models and reported.get("models_exhaustive", True) and model_hint not in models:
                    examples = ", ".join(models[:5]) + (", ..." if len(models) > 5 else "")
                    raise ValueError(
                        f"Executor '{agent_id}' does not report model '{model_hint}'. Available models: {examples}"
                    )
            self._adopt_registered_executors_in_tx(conn, node_id, skip_agent_id=agent_id, now_iso=now_iso)
            before = conn.execute(
                "SELECT config_json FROM node_executor_configs WHERE node_id = ? AND agent_id = ?", (node_id, agent_id),
            ).fetchone()
            saved = conn.execute(
                """
                INSERT INTO node_executor_configs (node_id, agent_id, config_json, enabled, updated_at, account_label)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(node_id, agent_id) DO UPDATE SET
                    config_json = excluded.config_json,
                    enabled = excluded.enabled,
                    updated_at = excluded.updated_at,
                    account_label = CASE WHEN ? THEN excluded.account_label ELSE account_label END
                RETURNING account_label
                """,
                (node_id, agent_id, self.storage.dumps(normalized), int(normalized["enabled"]), now_iso,
                 label or None, "account_label" in executor_cfg),
            ).fetchone()
            if saved["account_label"]:
                normalized["account_label"] = saved["account_label"]
            self._mark_node_admin_in_tx(conn, node_id, managed=True)
            if before and normalized["enabled"] and (
                self.storage.loads(before["config_json"], {}).get("model_hint") or ""
            ) != model_hint:
                self._retry_stopped_brains_in_tx(conn, node_id, agent_id)
            stranded = [] if normalized["enabled"] else self._stranded_task_ids_in_tx(conn, agent_id)
            events.append(
                self._emit_event(
                    conn=conn,
                    event_type="node.executor_updated",
                    severity="WARN" if stranded else "INFO",
                    project_id="_global",
                    actor_kind="human",
                    actor_id="studio",
                    summary=(
                        f"Updated executor '{agent_id}' ({executor_type}) on node '{node_id}'"
                        + ("" if normalized["enabled"] else " (disabled)")
                        + _stranded_note(stranded)
                    )[:500],
                    payload={
                        "node_id": node_id, "agent_id": agent_id, "enabled": normalized["enabled"],
                        "stranded_task_ids": stranded,
                    },
                )
            )
        self._broadcast_events(events)
        self._push_worker_signal(node_id, {"type": "config.sync", "node_id": node_id})
        return {"node_id": node_id, "executor": normalized}

    def delete_node_executor(self, node_id: str, agent_id: str) -> dict[str, Any]:
        events: list[dict[str, Any]] = []
        with self.storage.transaction() as conn:
            conn.execute(
                "DELETE FROM node_executor_configs WHERE node_id = ? AND agent_id = ?",
                (node_id, agent_id),
            )
            conn.execute(
                "DELETE FROM executor_recovery WHERE node_id = ? AND agent_id = ?", (node_id, agent_id),
            )
            # Removing the last executor must not turn the node back to its local config.
            self._mark_node_admin_in_tx(conn, node_id, managed=True)
            stranded = self._stranded_task_ids_in_tx(conn, agent_id)
            events.append(
                self._emit_event(
                    conn=conn,
                    event_type="node.executor_updated",
                    severity="WARN" if stranded else "INFO",
                    project_id="_global",
                    actor_kind="human",
                    actor_id="studio",
                    summary=(f"Removed executor '{agent_id}' from node '{node_id}'" + _stranded_note(stranded))[:500],
                    payload={"node_id": node_id, "agent_id": agent_id, "deleted": True, "stranded_task_ids": stranded},
                )
            )
        self._broadcast_events(events)
        self._push_worker_signal(node_id, {"type": "config.sync", "node_id": node_id})
        return {"deleted": True, "node_id": node_id, "agent_id": agent_id}

    @staticmethod
    def _mark_node_admin_in_tx(conn, node_id: str, *, managed: bool | None = None, retired: bool | None = None) -> None:
        conn.execute("INSERT OR IGNORE INTO node_admin (node_id) VALUES (?)", (node_id,))
        if managed is not None:
            conn.execute("UPDATE node_admin SET executors_managed = ? WHERE node_id = ?", (int(managed), node_id))
        if retired is False:
            conn.execute("UPDATE node_admin SET retired_at = NULL, retired_reason = NULL WHERE node_id = ?", (node_id,))

    def _stranded_task_ids_in_tx(self, conn, agent_id: str, *, excluding_node: str | None = None) -> list[str]:
        """Queued tasks for `agent_id` once no enabled config on a live (non-retired) node can run them."""
        elsewhere = conn.execute(
            "SELECT 1 FROM node_executor_configs c LEFT JOIN node_admin a ON a.node_id = c.node_id"
            " WHERE c.agent_id = ? AND c.enabled = 1 AND a.retired_at IS NULL AND c.node_id != ? LIMIT 1",
            (agent_id, excluding_node or ""),
        ).fetchone()
        if elsewhere:
            return []
        return [
            row["task_id"]
            for row in conn.execute(
                "SELECT task_id FROM tasks WHERE target_agent = ? AND status IN ('QUEUED', 'BLOCKED_DEPS')"
                " ORDER BY task_id LIMIT 50",
                (agent_id,),
            )
        ]

    def retire_worker_node(
        self, node_id: str, *, reason: str = "", actor_id: str = "operator", actor_kind: str = "human",
    ) -> dict[str, Any]:
        """Stop a node taking work (F07). In-flight leases drain; registration is refused until it is paired again.

        Its worker_nodes, lease and attempt rows stay for audit; views hide it once no lease is active.
        """
        now_iso = utc_now_iso()
        events: list[dict[str, Any]] = []
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            known = conn.execute(
                "SELECT 1 FROM worker_nodes WHERE node_id = ? UNION SELECT 1 FROM node_credentials WHERE node_id = ?"
                " UNION SELECT 1 FROM node_executor_configs WHERE node_id = ?",
                (node_id, node_id, node_id),
            ).fetchone()
            if not known:
                raise ValueError(f"Worker node '{node_id}' not found")
            self._mark_node_admin_in_tx(conn, node_id)
            conn.execute(
                "UPDATE node_admin SET retired_at = COALESCE(retired_at, ?), retired_reason = ? WHERE node_id = ?",
                (now_iso, reason.strip()[:300] or None, node_id),
            )
            active_leases = conn.execute(
                "SELECT COUNT(*) FROM leases WHERE node_id = ? AND status = 'ACTIVE'", (node_id,),
            ).fetchone()[0]
            executor_ids = [
                row["agent_id"]
                for row in conn.execute("SELECT agent_id FROM node_executor_configs WHERE node_id = ?", (node_id,))
            ]
            stranded = sorted({
                task_id
                for executor_id in executor_ids
                for task_id in self._stranded_task_ids_in_tx(conn, executor_id, excluding_node=node_id)
            })
            events.append(self._emit_event(
                conn=conn, event_type="node.retired", severity="WARN", project_id="_global",
                actor_kind=actor_kind, actor_id=actor_id,
                summary=(
                    f"Retired worker node '{node_id}'" + (f": {reason.strip()[:120]}" if reason.strip() else "")
                    + (f"; {active_leases} active lease(s) draining" if active_leases else "")
                    + _stranded_note(stranded)
                )[:500],
                payload={"node_id": node_id, "active_leases": active_leases, "stranded_task_ids": stranded},
            ))
        self._broadcast_events(events)
        self.stand_down_brains_of_node(node_id)
        self._push_worker_signal(node_id, {"type": "config.sync", "node_id": node_id})
        return {"node_id": node_id, "retired": True, "active_leases": active_leases, "stranded_task_ids": stranded}

    def revoke_node_credentials(
        self, node_id: str, *, actor_id: str = "operator", actor_kind: str = "human",
    ) -> dict[str, Any]:
        """Revoke a paired node's token and HMAC secret (F07). Pairing again issues new ones."""
        now_iso = utc_now_iso()
        events: list[dict[str, Any]] = []
        with self.storage.transaction() as conn:
            revoked = conn.execute(
                "UPDATE node_credentials SET revoked_at = ? WHERE node_id = ? AND revoked_at IS NULL",
                (now_iso, node_id),
            ).rowcount
            if not revoked:
                raise ValueError(f"Worker node '{node_id}' has no active paired credentials")
            events.append(self._emit_event(
                conn=conn, event_type="node.credentials_revoked", severity="WARN", project_id="_global",
                actor_kind=actor_kind, actor_id=actor_id,
                summary=f"Revoked paired credentials of worker node '{node_id}'",
                payload={"node_id": node_id},
            ))
        self._broadcast_events(events)
        self.stand_down_brains_of_node(node_id)
        return {"node_id": node_id, "revoked": True}

    def get_worker_runtime_config(
        self, node_id: str, *, startup_env_probe: uuid.UUID | None = None, still_running: list[str] | None = None,
    ) -> dict[str, Any]:
        cfg_rows = self.storage.query_all(
            "SELECT config_json, enabled FROM node_executor_configs WHERE node_id = ? ORDER BY agent_id ASC",
            (node_id,),
        )
        executors = [
            {**self.storage.loads(r["config_json"]), "enabled": bool(r["enabled"])}
            for r in cfg_rows
        ]
        pending_diags: list[dict[str, Any]] = []
        events: list[dict[str, Any]] = []
        now_ts = time.time()
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if startup_env_probe is not None:
                # A retry of the first config request uses the same ID.
                first_request = conn.execute(
                    """
                    INSERT INTO node_diagnostics (diag_id, node_id, kind, status, payload_json, created_at)
                    SELECT ?, node_id, 'probe_node_env', 'PENDING', '{}', ? FROM worker_nodes WHERE node_id = ?
                    ON CONFLICT(diag_id) DO NOTHING
                    """,
                    (f"env-probe-{node_id}-{startup_env_probe.hex}", utc_now_iso(), node_id),
                ).rowcount == 1
                if first_request:
                    # A new Worker process: the turn its previous process was running died with it. Release the
                    # lease now instead of leaving the Brain blocked until the lease expires.
                    events.extend(self._release_turns_of_restarted_worker(conn, node_id, now_ts))
            if still_running:
                self._mark_node_imports_alive(conn, node_id, still_running, now_ts)
            self._schedule_legacy_brain_migrations(conn, node_id)
            _, turn_events, quota_batches = self._schedule_brain_turns(conn, node_id, now_ts)
            events.extend(turn_events)
            # A diagnostic handed out but never answered is handed out again, with a bounded dispatch count.
            # A managed start waits for its write even when the two diagnostics span separate claims.
            # A Brain turn is never handed out twice: its lease bounds it and reclaims it (F35). Nor is a command on an
            # Env, which may have run: whoever asked, or the watchdog, ends it (`env_calls.py`).
            rows = conn.execute(
                """
                SELECT d.* FROM node_diagnostics d WHERE d.node_id = ? AND d.status IN ('PENDING', 'RUNNING')
                AND (d.status = 'PENDING' OR (
                    d.status = 'RUNNING' AND d.kind NOT IN ('brain_turn', 'exec_env') AND COALESCE(d.dispatched_at, 0) <
                    CASE WHEN d.kind IN ('install_cli', 'update_cli') THEN ? ELSE ? END))
                AND (d.kind != 'brain_session' OR (
                    EXISTS (SELECT 1 FROM brains b WHERE b.driver_diag_id = d.diag_id
                            AND (b.revoked_at IS NULL OR json_extract(d.payload_json, '$.action') = 'stop'))
                    AND NOT EXISTS (
                        SELECT 1 FROM node_diagnostics instructions
                        WHERE instructions.diag_id = json_extract(d.payload_json, '$.instructions_diag_id')
                        AND instructions.status IN ('PENDING', 'RUNNING')
                    )
                    AND NOT EXISTS (
                        SELECT 1 FROM node_diagnostics prior
                        WHERE prior.node_id = d.node_id AND prior.kind = 'brain_session'
                        AND prior.rowid < d.rowid AND prior.status = 'RUNNING' AND prior.dispatched_at >= ?
                        AND json_extract(prior.payload_json, '$.brain_id') = json_extract(d.payload_json, '$.brain_id')
                    )
                ))
                ORDER BY d.created_at ASC, d.rowid LIMIT 5
                """,
                (node_id, now_ts - CLI_RESULT_TIMEOUT_SEC, now_ts - DIAGNOSTIC_REDISPATCH_SEC,
                 now_ts - DIAGNOSTIC_REDISPATCH_SEC),
            ).fetchall()
            for r in rows:
                d = dict(r)
                payload = self.storage.loads(d.pop("payload_json"), {})
                if d["kind"] == "brain_session" and d["status"] == "RUNNING" and (
                    payload["action"] in ("reconcile", "wake")
                    or (payload["action"] == "start" and payload.get("session_id"))
                ):
                    # A lost result can hide a resume that already ran. Count that dispatch before retrying.
                    if d["dispatched_at"] is not None:
                        payload.setdefault("restart_attempts", []).append(d["dispatched_at"])
                    conn.execute(
                        "UPDATE node_diagnostics SET payload_json = ? WHERE diag_id = ?",
                        (self.storage.dumps(payload), d["diag_id"]),
                    )
                if d["status"] == "RUNNING" and (
                    d["kind"] in CLI_KINDS or d["dispatch_count"] >= DIAGNOSTIC_MAX_DISPATCHES
                ):
                    summary = f"Diagnostic {d['kind']} on {node_id}: no result after {d['dispatch_count']} dispatches"
                    gave_up = {"status": "FAILED", "summary": summary, "checks": []}
                    if d["kind"] == "upgrade_worker":
                        gave_up["timed_out"] = True  # the Worker's own verdict may still replace this one
                    conn.execute(
                        "UPDATE node_diagnostics SET status = 'FAILED', result_json = ?, finished_at = ? WHERE diag_id = ?",
                        (self.storage.dumps(gave_up), utc_now_iso(), d["diag_id"]),
                    )
                    if d["kind"] == "brain_session":
                        conn.execute(
                            "UPDATE brains SET driver_state = 'FAILED', driver_detail = ?, driver_detail_i18n = NULL,"
                            " driver_updated_at = ? WHERE driver_diag_id = ?", (summary, utc_now_iso(), d["diag_id"]),
                        )
                    if d["kind"] == "upgrade_worker":
                        # Studio waits on node.upgrade_*; an upgrade that never answered is a failed upgrade (F58).
                        events.append(self._emit_event(
                            conn=conn, event_type="node.upgrade_failed", severity="WARN", project_id="_global",
                            actor_kind="broker", actor_id="diagnostics", summary=summary,
                            payload={"diag_id": d["diag_id"], "node_id": node_id, "status": "FAILED", "detail": summary},
                        ))
                    events.append(self._emit_event(
                        conn=conn, event_type="node.diagnostic_completed", severity="WARN", project_id="_global",
                        actor_kind="broker", actor_id="diagnostics", summary=summary,
                        payload={"diag_id": d["diag_id"], "node_id": node_id, "kind": d["kind"], "status": "FAILED"},
                    ))
                    continue
                conn.execute(
                    "UPDATE node_diagnostics SET status = 'RUNNING', dispatched_at = ?, dispatch_count = dispatch_count + 1"
                    " WHERE diag_id = ?",
                    (now_ts, d["diag_id"]),
                )
                d["status"] = "RUNNING"
                d["payload"] = payload
                for key in ("result_json", "dispatched_at", "dispatch_count"):
                    d.pop(key, None)
                pending_diags.append(d)
        self._broadcast_events(events)
        self._watch_turn_quota_refreshes(quota_batches)
        local_agent_ids = {e["agent_id"] for e in executors}
        node_envs: dict[str, dict[str, Any]] = {}
        node_agent_envs: dict[str, list[dict[str, Any]]] = {}
        pol_rows = self.storage.query_all("SELECT policy_json FROM topology_policies")
        for pr in pol_rows:
            pol = self.storage.loads(pr["policy_json"], {})
            # The stored policy keeps "this computer" as the card has it, which says nothing to another node.
            pol_envs = {eid: self._env_with_its_node(env) for eid, env in (pol.get("envs") or {}).items()}
            pol_agent_envs = {
                aid: [self._env_with_its_node(env) for env in envs or []] for aid, envs in (pol.get("agent_envs") or {}).items()
            }
            for eid, edata in pol_envs.items():
                if edata["worker_node_id"] == node_id:
                    node_envs[eid] = edata
            for aid, elist in pol_agent_envs.items():
                if aid in local_agent_ids and elist:
                    # An agent may be granted envs by several projects: union them, don't let the last one win (F06).
                    granted = node_agent_envs.setdefault(aid, [])
                    granted.extend(e for e in elist if e not in granted)
                    for e in elist:
                        eid = str(e.get("id") or "")
                        if eid and eid not in node_envs:
                            node_envs[eid] = {k: v for k, v in e.items() if k != "permission"}

        admin = self.storage.query_one(
            "SELECT executors_managed, retired_at FROM node_admin WHERE node_id = ?", (node_id,),
        )
        return {
            "node_id": node_id,
            "executors": executors,
            "executors_managed": bool(admin and admin["executors_managed"]),
            "retired": bool(admin and admin["retired_at"]),
            "env_policy": {
                "node_id": node_id,
                "envs": node_envs,
                "agent_envs": node_agent_envs,
            },
            "pending_diagnostics": pending_diags,
            "stopped_turns": self.stopped_turns(node_id),
            # So that a stopped agent ends with the next poll; its next heartbeat would tell the Worker much later.
            "cancelled_leases": [row["lease_id"] for row in self.storage.query_all(
                "SELECT lease_id FROM leases WHERE node_id = ? AND status = 'CANCELLED' AND last_heartbeat_at > ?",
                (node_id, now_ts - CANCELLED_LEASES_SHOWN_SEC),
            )],
        }

    def _schedule_legacy_brain_migrations(self, conn: Connection, node_id: str) -> None:
        rows = conn.execute(
            """
            SELECT b.*, d.agent_id
            FROM brains b JOIN node_diagnostics d ON d.diag_id = b.driver_diag_id
            WHERE b.managed = 1 AND b.managed_node_id = ? AND b.revoked_at IS NULL AND b.turn_executor IS NULL
            AND NOT COALESCE(json_extract(d.payload_json, '$.migrate_to_turns'), 0)
            """,
            (node_id,),
        ).fetchall()
        for brain in rows:
            self._queue_legacy_brain_stop(conn, dict(brain), agent_id=brain["agent_id"], migrate=True)

    def enqueue_account_refresh(self, agent_id: str) -> dict[str, Any]:
        return self._enqueue_agent_diagnostic(agent_id, "refresh_account")

    def enqueue_models_refresh(self, agent_id: str) -> dict[str, Any]:
        """Ask the Worker hosting the agent to read its model list again (an ACP agent opens a throwaway session)."""
        return self._enqueue_agent_diagnostic(agent_id, "refresh_models")

    def _enqueue_agent_diagnostic(self, agent_id: str, kind: str) -> dict[str, Any]:
        workers = [
            worker for worker in self.list_workers(include_offline=True)
            if any(executor["agent_id"] == agent_id for executor in worker["executors"])
        ]
        for worker in workers:
            if worker["node_status"] == "ONLINE":
                return self.enqueue_node_diagnostic(
                    node_id=worker["node_id"], kind=kind, agent_id=agent_id, payload={"agent_id": agent_id},
                )
        if workers or self.storage.query_one(
            "SELECT 1 FROM node_executor_configs WHERE agent_id = ? LIMIT 1", (agent_id,),
        ):
            raise StateConflictError(f"No online Worker is registered for Agent '{agent_id}'")
        raise LookupError(f"Agent '{agent_id}' not found")

    def enqueue_all_account_refreshes(self) -> list[dict[str, Any]]:
        results = []
        for worker in self.list_workers(include_offline=True):
            node_id = worker["node_id"]
            for executor in worker["executors"]:
                agent_id = executor["agent_id"]
                entry = {"agent_id": agent_id, "node_id": node_id}
                if worker["node_status"] != "ONLINE":
                    results.append({**entry, "status": "offline"})
                elif not quota_refresh_supported(executor):
                    results.append({**entry, "status": "unsupported"})
                else:
                    try:
                        diag = self.enqueue_node_diagnostic(
                            node_id=node_id, kind="refresh_account", agent_id=agent_id,
                            payload={"agent_id": agent_id},
                        )
                    except AccountRefreshRateLimitError as exc:
                        results.append({**entry, "status": "rate_limited", "retry_after": exc.retry_after})
                    else:
                        results.append({**entry, "status": "queued", "diag_id": diag["diag_id"]})
        return results

    def _quota_targets(self, brain: dict[str, Any] | None) -> set[str] | None:
        if brain is None:  # Operator
            return None
        brain_id = brain["brain_id"]
        own_agent = self._brain_agent_id(brain_id)
        return {
            agent_id
            for project_id in self.storage.loads(brain["project_ids_json"], [])
            for agent_id in self._brain_dispatch_targets(
                self.get_topology_policy(project_id) or {}, brain_id, own_agent, bool(brain["allow_self_edit"]),
            )
        }

    @staticmethod
    def _quota_configs(
        conn: Connection,
    ) -> tuple[set[str], dict[str, dict[str, bool]], dict[tuple[str, str], str]]:
        managed_nodes = {
            row["node_id"] for row in conn.execute("SELECT node_id FROM node_admin WHERE executors_managed = 1")
        }
        configs: dict[str, dict[str, bool]] = {}
        labels = {}
        for row in conn.execute("SELECT node_id, agent_id, enabled, account_label FROM node_executor_configs"):
            if row["account_label"]:
                labels[row["node_id"], row["agent_id"]] = row["account_label"]
            configs.setdefault(row["agent_id"], {})[row["node_id"]] = bool(row["enabled"])
        return managed_nodes, configs, labels

    async def get_capacity(self, brain_id: str | None, *, refresh_quota: bool = False) -> dict[str, Any]:
        note = await self.refresh_brain_quota(brain_id) if refresh_quota else None
        brain = None
        if brain_id is not None:
            brain = self.storage.query_one(
                "SELECT * FROM brains WHERE brain_id = ? AND revoked_at IS NULL", (brain_id,),
            )
            if brain is None:
                return {"note": "Brain is no longer active."}
        agents = {key: without_amounts(agent) for key, agent in self._agent_availability(self._quota_targets(brain)).items()}
        return {"agents": list(agents.values()), **({"note": note} if note else {})}

    def _agent_availability(self, targets: set[str] | None) -> dict[str, dict[str, Any]]:
        """Each registered executor (of `targets`, or all) with why a task for it would not start now (`reason`), by
        the rules a claim uses: paused, offline, out of quota, no free slot."""
        now_ts = time.time()
        agents: dict[str, dict[str, Any]] = {}
        with self.storage.transaction() as conn:
            managed, configs, labels = self._quota_configs(conn)
            pauses = {
                (row["node_id"], row["agent_id"]): row["paused_reason"]
                for row in conn.execute(
                    "SELECT node_id, agent_id, paused_reason FROM executor_recovery WHERE paused_at IS NOT NULL"
                )
            }
            for worker in self.list_workers(include_offline=True):
                node = worker["node_id"]
                executors = [ex for ex in worker["executors"] if targets is None or ex["agent_id"] in targets]
                if not executors:
                    continue
                slots = self._executor_free_slots_in_tx(conn, node, [ex["agent_id"] for ex in executors])
                for ex in executors:
                    aid = ex["agent_id"]
                    account = ex.get("account") or {}
                    entry = {"agent_id": aid, "node_id": node, "type": ex["executor_type"], "account": account}
                    if (node, aid) in labels:
                        entry["account_label"] = labels[node, aid]
                    if ex.get("shares_account_with"):
                        entry["shares_account_with"] = ex["shares_account_with"]
                    reset = account_exhausted_reset_at(account.get("windows", []), now_ts)
                    if (node, aid) in pauses:
                        entry["reason"] = f"paused: {pauses[node, aid]}"
                    elif (worker["node_status"] != "ONLINE" or ex["health"] == "OFFLINE"
                          or not _node_allows_executor(node, aid, node in managed, configs)):
                        entry["reason"] = "agent_offline"
                    elif reset:
                        entry.update(reason="quota", resets_at=reset)
                    elif out_of_balance(account, now_ts):
                        entry["reason"] = "balance"
                    elif slots[aid] <= 0:
                        entry["reason"] = "agent_busy"
                    entry["claimable"] = "reason" not in entry
                    # A previous node can still have a registration after an agent moves.
                    if aid not in agents or entry["claimable"] or agents[aid].get("reason") == "agent_offline":
                        agents[aid] = entry
        return agents

    def dispatch_target_states(self, targets: list[str]) -> dict[str, str]:
        """For the Brain's snapshot: what each executor it may dispatch to is doing now, in one word. `free` means a
        task dispatched to it now would start."""
        found = self._agent_availability(set(targets)) if targets else {}
        states = {}
        for agent_id in targets:
            reason = found[agent_id].get("reason", "") if agent_id in found else "agent_offline"
            states[agent_id] = "paused" if reason.startswith("paused") else {
                "": "free", "agent_busy": "busy", "agent_offline": "offline", "quota": "quota",
                "balance": "no_balance",
            }[reason]
        return states

    def _queue_brain_quota_refreshes(
        self, conn: Connection, brain: dict[str, Any] | None, now_ts: float, *, stale_only: bool,
    ) -> tuple[list[str], list[dict[str, Any]]]:
        targets = self._quota_targets(brain)
        if targets is not None and not targets:
            return [], []
        managed_nodes, configs, _ = self._quota_configs(conn)
        diag_ids = []
        queued = []
        now_iso = datetime.fromtimestamp(now_ts, timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
        for worker in self.list_workers():
            node_id = worker["node_id"]
            for executor in worker["executors"]:
                agent_id = executor["agent_id"]
                if targets is not None and agent_id not in targets:
                    continue
                if executor["health"] == "OFFLINE" or not _node_allows_executor(
                    node_id, agent_id, node_id in managed_nodes, configs,
                ):
                    continue
                account = executor.get("account") or {}
                observed_ts = _utc_timestamp(account.get("observed_at") or account.get("checked_at"))
                if stale_only and observed_ts is not None and now_ts - observed_ts < BRAIN_QUOTA_REFRESH_INTERVAL_SEC:
                    continue
                last = conn.execute(
                    "SELECT diag_id, status, created_at FROM node_diagnostics"
                    " WHERE kind = 'refresh_account' AND node_id = ? AND agent_id = ? ORDER BY rowid DESC LIMIT 1",
                    (node_id, agent_id),
                ).fetchone()
                if last:
                    last_ts = _utc_timestamp(last["created_at"])
                    age = now_ts - last_ts if last_ts is not None else float("inf")
                    if age < BRAIN_QUOTA_REFRESH_TIMEOUT_SEC and last["status"] in ("PENDING", "RUNNING"):
                        diag_ids.append(last["diag_id"])
                        continue
                    if stale_only and age < BRAIN_QUOTA_REFRESH_INTERVAL_SEC:
                        continue
                diag = self._insert_node_diagnostic(conn, node_id, "refresh_account", agent_id, {"agent_id": agent_id}, now_iso)
                diag_ids.append(diag["diag_id"])
                queued.append(diag)
        return diag_ids, queued

    def _signal_quota_refreshes(self, queued: list[dict[str, Any]]) -> None:
        for diag in queued:
            self._push_worker_signal(diag["node_id"], {
                "type": "diagnostic.run", "diag_id": diag["diag_id"], "kind": diag["kind"],
            })

    def _quota_refreshes_pending(self, diag_ids: list[str]) -> bool:
        placeholders = ",".join("?" for _ in diag_ids)
        return self.storage.query_one(
            f"SELECT 1 FROM node_diagnostics WHERE diag_id IN ({placeholders})"
            " AND status IN ('PENDING', 'RUNNING') LIMIT 1", tuple(diag_ids),
        ) is not None

    async def _wait_for_quota_refreshes(self, diag_ids: list[str], deadline: float) -> bool:
        while self._quota_refreshes_pending(diag_ids):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            await asyncio.sleep(min(remaining, 0.1))
        return True

    @cached_property
    def _brain_quota_requested_at(self) -> dict[str | None, float]:
        return {}

    async def refresh_brain_quota(self, brain_id: str | None) -> str | None:
        started_at = time.monotonic()
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            previous = self._brain_quota_requested_at.get(brain_id)
            if previous is not None and started_at - previous < BRAIN_QUOTA_REFRESH_INTERVAL_SEC:
                return "Quota refresh is rate-limited to once every 10 minutes. Showing current data."
            brain = None
            if brain_id is not None:
                row = conn.execute(
                    "SELECT * FROM brains WHERE brain_id = ? AND revoked_at IS NULL", (brain_id,),
                ).fetchone()
                if row is None:
                    return "Brain is no longer active. Showing current data."
                brain = dict(row)
            diag_ids, queued = self._queue_brain_quota_refreshes(conn, brain, time.time(), stale_only=False)
        self._brain_quota_requested_at[brain_id] = started_at
        self._signal_quota_refreshes(queued)
        if diag_ids and not await self._wait_for_quota_refreshes(diag_ids, started_at + BRAIN_QUOTA_REFRESH_TIMEOUT_SEC):
            return "Quota refresh timed out. Showing current data."
        return None

    def worker_upgrade_unavailable_reason(
        self, node_id: str, node: dict[str, Any], *, release: Release | None, embedded_node_id: str | None,
    ) -> str | None:
        """`release` may be None for a computer that joined over Tailscale, which never takes one."""
        if node_id == embedded_node_id:
            return "This is the built-in Worker. Upgrade the Broker instead."
        if self.is_tailnet_node(node_id):
            return tr("tailnet.update_there")  # its Worker is part of the application there
        assert release is not None
        # Checked before the online state: the Worker restarts, and goes briefly offline, while it upgrades.
        if self.storage.query_one(
            "SELECT 1 FROM node_diagnostics WHERE node_id = ? AND kind = 'upgrade_worker' AND finished_at IS NULL",
            (node_id,),
        ):
            return "Worker upgrade is in progress"
        if node.get("node_status") != "ONLINE":
            return "Worker node is offline"
        if node.get("worker_build") == release.build:
            return "Worker already runs this build"
        if SELF_UPGRADE_CAPABILITY not in (node.get("worker_capabilities") or []):
            return "Worker is too old to upgrade itself. Install the new version by hand once."
        if UPGRADE_WHEN_IDLE_CAPABILITY not in (node.get("worker_capabilities") or []) and self.storage.query_one(
            "SELECT 1 FROM leases WHERE node_id = ? AND status = 'ACTIVE'", (node_id,),
        ):
            return "Worker has an active lease. Wait until idle."
        return None

    def latest_worker_upgrade(
        self, node_id: str, *, node_status: str | None = None, now_ts: float | None = None,
    ) -> dict[str, Any] | None:
        """The node's most recent upgrade request and its outcome, for Studio (F58).

        `lost`: still unanswered, the node is not online, and the request is older than `UPGRADE_LOST_AFTER_SEC`.
        """
        row = self.storage.query_one(
            """
            SELECT diag_id, status, payload_json, result_json, created_at, finished_at FROM node_diagnostics
            WHERE node_id = ? AND kind = 'upgrade_worker' ORDER BY created_at DESC, rowid DESC LIMIT 1
            """,
            (node_id,),
        )
        if not row:
            return None
        payload = self.storage.loads(row["payload_json"], {}) or {}
        result = self.storage.loads(row["result_json"], {}) or {} if row["finished_at"] else {}
        detail = " ".join(str(result.get("detail") or result.get("summary") or "").split())
        state = "in_progress" if not row["finished_at"] else "passed" if row["status"] == "PASSED" else "failed"
        requested_ts = _utc_timestamp(row["created_at"])
        away_sec = (now_ts if now_ts is not None else time.time()) - (requested_ts or 0)
        if state == "in_progress" and node_status not in (None, "ONLINE") and away_sec >= UPGRADE_LOST_AFTER_SEC:
            state = "lost"
            detail = f"No word from the Worker {int(away_sec // 60)} min after the upgrade request"
        # B126: a Worker asked while it has work finishes that first; tell waiting from installing (B131 ①).
        waiting = state == "in_progress" and self.storage.query_one(
            "SELECT 1 FROM leases WHERE node_id = ? AND status = 'ACTIVE'", (node_id,),
        ) is not None
        return {
            **({"waiting_idle": True} if waiting else {}),
            "diag_id": row["diag_id"],
            "state": state,
            "to_version": payload.get("version"),
            "to_build": payload.get("build"),
            "requested_at": row["created_at"],
            "finished_at": row["finished_at"],
            "detail": detail[:UPGRADE_DETAIL_MAX_CHARS],
        }

    def reap_worker_upgrades(self, *, now_ts: float | None = None) -> None:
        """Fail upgrade requests left without a verdict past `UPGRADE_DEADLINE_SEC` (B126).

        A Worker that stops polling never reaches the unanswered-diagnostic bound, and its request would otherwise
        stay in progress and refuse every later one.
        """
        now = time.time() if now_ts is None else now_ts
        minutes = UPGRADE_DEADLINE_SEC // 60
        events: list[dict[str, Any]] = []
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                "SELECT diag_id, node_id, status, created_at FROM node_diagnostics"
                " WHERE kind = 'upgrade_worker' AND finished_at IS NULL"
            ).fetchall()
            for row in rows:
                created = _utc_timestamp(row["created_at"])
                if created is None or now - created < UPGRADE_DEADLINE_SEC:
                    continue
                if row["status"] == "PENDING":
                    reason = f"The Worker did not pick up the upgrade request within {minutes} min"
                else:
                    reason = f"No result from the Worker within {minutes} min of the upgrade request"
                result = {"status": "FAILED", "summary": reason, "detail": reason, "checks": [], "timed_out": True}
                conn.execute(
                    "UPDATE node_diagnostics SET status = 'FAILED', result_json = ?, finished_at = ? WHERE diag_id = ?",
                    (self.storage.dumps(result), utc_now_iso(), row["diag_id"]),
                )
                payload = {"diag_id": row["diag_id"], "node_id": row["node_id"], "status": "FAILED"}
                events.append(self._emit_event(
                    conn=conn, event_type="node.upgrade_failed", severity="WARN", project_id="_global",
                    actor_kind="broker", actor_id="diagnostics", summary=reason, payload={**payload, "detail": reason},
                ))
                events.append(self._emit_event(
                    conn=conn, event_type="node.diagnostic_completed", severity="WARN", project_id="_global",
                    actor_kind="broker", actor_id="diagnostics", summary=reason,
                    payload={**payload, "kind": "upgrade_worker"},
                ))
        self._broadcast_events(events)

    def request_worker_upgrade(
        self, node_id: str, *, release: Release, embedded_node_id: str | None,
    ) -> dict[str, Any]:
        """Check eligibility, enqueue the pinned release and audit the operator's request atomically."""
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            node = next((worker for worker in self.list_workers() if worker["node_id"] == node_id), {})
            reason = self.worker_upgrade_unavailable_reason(
                node_id, node, release=release, embedded_node_id=embedded_node_id,
            )
            if reason:
                raise StateConflictError(reason)
            payload = release.upgrade_payload()
            diag = self._insert_node_diagnostic(conn, node_id, "upgrade_worker", None, payload, utc_now_iso())
            event = self._emit_event(
                conn=conn, event_type="node.upgrade_requested", severity="INFO", project_id="_global",
                actor_kind="human", actor_id="operator", summary=f"Worker upgrade requested for '{node_id}'",
                payload={"diag_id": diag["diag_id"], "node_id": node_id, **payload},
            )
        self._broadcast_events([event])
        self._push_worker_signal(node_id, {"type": "diagnostic.run", "diag_id": diag["diag_id"], "kind": diag["kind"]})
        return diag

    def enqueue_node_diagnostic(
        self,
        *,
        node_id: str,
        kind: str,
        agent_id: str | None = None,
        payload: dict[str, Any] | None = None,
        operator_cli_request: bool = False,
    ) -> dict[str, Any]:
        if kind == "exec_env":  # nobody would follow it: see `env_calls.py`
            raise ValueError("Use POST /api/live/env/exec to run a command on an Env")
        if kind not in (
            *CLI_KINDS,
            "ping",
            "probe",
            "smoke_test",
            "provision_brain",
            "probe_env",
            "probe_node_env",
            "provision_env_mcp",
            "cleanup_worktree",
            "remove_instructions",
            "refresh_account",
            "refresh_models",
            "upgrade_worker",
        ):
            raise ValueError(
                "Diagnostic kind must be 'ping', 'probe', 'smoke_test', 'provision_brain', 'probe_env', 'probe_node_env', "
                "'provision_env_mcp', 'cleanup_worktree', 'remove_instructions', 'refresh_account', "
                "'refresh_models', 'install_cli', 'update_cli', or 'upgrade_worker'"
            )
        now_iso = utc_now_iso()
        with self.storage.transaction() as conn:
            if kind in CLI_KINDS:
                # Generic dashboard and live diagnostics must not bypass the operator credential check.
                if not operator_cli_request:
                    raise ValueError("Use the operator CLI install or update route")
                cli = (payload or {}).get("cli")
                if cli not in ("claude_code", "codex", "agy", "dsh", "codebuddy"):
                    raise ValueError("Unknown CLI. Expected claude_code, codex, agy, dsh or codebuddy")
                payload = {"cli": cli}
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT registration_json FROM worker_nodes WHERE node_id = ?", (node_id,)).fetchone()
                if not row:
                    raise ValueError("Unknown worker node")
                if conn.execute(
                    "SELECT 1 FROM node_diagnostics WHERE node_id = ? AND kind IN ('install_cli', 'update_cli')"
                    " AND finished_at IS NULL", (node_id,),
                ).fetchone():
                    raise StateConflictError("CLI install or update already in progress on this node")
                through_acp = {
                    held["agent_id"] for held in conn.execute(
                        "SELECT agent_id, config_json FROM node_executor_configs WHERE node_id = ?", (node_id,),
                    ) if acp_program(self.storage.loads(held["config_json"], {})) == cli
                }
                for executor in self.storage.loads(row["registration_json"], {}).get("executors", []):
                    runs_it = executor["executor_type"] == cli or executor["agent_id"] in through_acp
                    if runs_it and (executor["current_load"] or conn.execute(
                        "SELECT 1 FROM leases WHERE node_id = ? AND agent_id = ? AND status = 'ACTIVE'",
                        (node_id, executor["agent_id"]),
                    ).fetchone()):
                        raise StateConflictError(f"{cli} executor {executor['agent_id']} is busy")
            if kind == "refresh_account":
                conn.execute("BEGIN IMMEDIATE")
                now = datetime.now(timezone.utc)
                now_iso = now.isoformat(timespec="microseconds").replace("+00:00", "Z")
                last = conn.execute(
                    "SELECT MAX(created_at) AS created_at FROM node_diagnostics"
                    " WHERE kind = 'refresh_account' AND agent_id = ?", (agent_id,),
                ).fetchone()
                previous_ts = _utc_timestamp(last["created_at"])
                if previous_ts is not None:
                    retry_after = ceil(ACCOUNT_REFRESH_COOLDOWN_SEC - (now.timestamp() - previous_ts))
                    if retry_after > 0:
                        raise AccountRefreshRateLimitError(retry_after)
            diag = self._insert_node_diagnostic(conn, node_id, kind, agent_id, payload or {}, now_iso)
        self._push_worker_signal(node_id, {"type": "diagnostic.run", "diag_id": diag["diag_id"], "kind": kind})
        return diag

    def _insert_node_diagnostic(
        self, conn: Connection, node_id: str, kind: str, agent_id: str | None,
        payload: dict[str, Any], now_iso: str,
    ) -> dict[str, Any]:
        diag_id = f"diag-{uuid.uuid4().hex[:10]}"
        conn.execute(
            """
            INSERT INTO node_diagnostics (diag_id, node_id, agent_id, kind, status, payload_json, created_at)
            VALUES (?, ?, ?, ?, 'PENDING', ?, ?)
            """,
            (diag_id, node_id, agent_id, kind, self.storage.dumps(payload), now_iso),
        )
        return {
            "diag_id": diag_id,
            "node_id": node_id,
            "agent_id": agent_id,
            "kind": kind,
            "status": "PENDING",
            "created_at": now_iso,
        }

    def record_diagnostic_progress(
        self, *, diag_id: str, progress: dict[str, Any], reporting_node_id: str | None = None,
    ) -> dict[str, Any]:
        """How far a running Brain turn, or the installation of a CLI, is. An installation's step is kept as the
        diagnostic's result until the real one replaces it."""
        row = self.storage.query_one("SELECT node_id, kind FROM node_diagnostics WHERE diag_id = ?", (diag_id,))
        if row is None or row["kind"] not in CLI_KINDS:
            return self.record_brain_turn_progress(
                diag_id=diag_id, progress=progress, reporting_node_id=reporting_node_id,
            )
        if reporting_node_id not in (None, row["node_id"]):
            raise PermissionError("CLI installation progress must come from its assigned Worker node")
        said = progress.get("install") if isinstance(progress, dict) else None
        if not isinstance(said, dict) or said.get("step") not in CLI_STEPS:
            raise ValueError("Unknown installation step")
        now = {"step": said["step"], **{
            key: said[key] for key in ("percent", "mb") if type(said.get(key)) is int and 0 <= said[key] <= 1000
        }}
        with self.storage.transaction() as conn:
            updated = conn.execute(
                "UPDATE node_diagnostics SET result_json = ? WHERE diag_id = ? AND status = 'RUNNING'",
                (self.storage.dumps(now), diag_id),
            ).rowcount
        if not updated:
            raise StateConflictError(f"Diagnostic '{diag_id}' is over")
        return {"diag_id": diag_id, **now}

    def record_diagnostic_result(
        self, *, diag_id: str, result: dict[str, Any], reporting_node_id: str | None = None,
    ) -> dict[str, Any]:
        now_iso = utc_now_iso()
        status = str(result.get("status", "FAILED")).upper()
        if status not in ("PASSED", "FAILED"):
            status = "FAILED"
        pending = self.storage.query_one("SELECT * FROM node_diagnostics WHERE diag_id = ?", (diag_id,))
        if (
            pending and pending["kind"] in ("import_push", "sync_from_node") and pending["status"] == "RUNNING"
            and status == "PASSED" and reporting_node_id in (None, pending["node_id"])
        ):
            # F60: adopt the pushed commit first (its own transaction), so the operation finishes with the outcome.
            adopt = self._adopt_node_import if pending["kind"] == "import_push" else self._adopt_node_sync
            status, result = adopt(pending, result)
        events: list[dict[str, Any]] = []
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM node_diagnostics WHERE diag_id = ?", (diag_id,)).fetchone()
            if not row:
                raise ValueError(f"Diagnostic '{diag_id}' not found")
            if reporting_node_id not in (None, row["node_id"]):
                raise PermissionError("Diagnostic result must come from its assigned Worker node")
            if row["kind"] == "exec_env":
                if row["status"] in ("PASSED", "FAILED"):  # too late: whoever asked was told that it may have run
                    return {
                        "diag_id": diag_id, "status": row["status"], "finished_at": row["finished_at"],
                        "result": self.storage.loads(row["result_json"]),
                    }
                result = self._take_env_answer(diag_id, status == "PASSED", result)
            if row["kind"] in NODE_DIRECTORY_KINDS:
                if row["status"] in ("PASSED", "FAILED"):
                    return {
                        "diag_id": diag_id, "status": row["status"], "finished_at": row["finished_at"],
                        "result": self.storage.loads(row["result_json"]),
                    }
                if row["kind"] == "export_to_node" and status == "PASSED":
                    self._record_node_export_in_tx(conn, row)
            if row["kind"] == "brain_session":
                if row["status"] in ("PASSED", "FAILED"):
                    return {
                        "diag_id": diag_id, "status": row["status"], "finished_at": row["finished_at"],
                        "result": self.storage.loads(row["result_json"]),
                    }
                driver_state = result.get("driver_state", "FAILED")
                if driver_state not in ("RUNNING", "FAILED", "NEEDS_TRUST", "INTERACTIVE_CONFLICT", "STOPPED"):
                    raise ValueError("Invalid Brain driver state")
                ids = [result.get(key) for key in ("session_id", "short_id")]
                if any(value is not None and (
                    not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}", value)
                ) for value in ids):
                    raise ValueError("Invalid Brain session identifier")
                conn.execute(
                    # B65: a stop keeps the session ID so the next start resumes it; only the process handle goes.
                    """UPDATE brains SET driver_state = ?, driver_detail = ?, driver_detail_i18n = ?, driver_updated_at = ?,
                       session_id = COALESCE(?, session_id),
                       short_id = CASE WHEN ? = 'STOPPED' THEN NULL ELSE COALESCE(?, short_id) END
                       WHERE driver_diag_id = ?""",
                    # F39: a Worker sends the detail as a message too; an older Worker's plain text is kept as is.
                    (driver_state, str(result.get("driver_detail") or result.get("summary") or "")[:500],
                     _detail_message(result.get("driver_detail_i18n")), now_iso, ids[0], driver_state, ids[1], diag_id),
                )
                if "quota" in result:
                    # B65 step 2: the Worker read the session's last message; a provider limit gates auto-wake.
                    detail, resume_at = _brain_quota(result["quota"])
                    conn.execute(
                        "UPDATE brains SET quota_detail = ?, quota_resume_at = ? WHERE driver_diag_id = ?",
                        (detail, resume_at, diag_id),
                    )
                if status == "PASSED" and driver_state == "STOPPED" and self.storage.loads(row["payload_json"], {}).get(
                    "migrate_to_turns"
                ):
                    brain = conn.execute(
                        "SELECT * FROM brains WHERE driver_diag_id = ? AND managed = 1 AND revoked_at IS NULL", (diag_id,),
                    ).fetchone()
                    if brain is not None:
                        self._enable_turn_brain(
                            conn, dict(brain), enabled=True, node_id=row["node_id"], agent_id=row["agent_id"],
                            executor_type="claude_code", workdir=brain["managed_workdir"], same_location=True,
                        )
            if row["kind"] == "brain_turn":
                if row["status"] in ("PASSED", "FAILED"):
                    return {
                        "diag_id": diag_id, "status": row["status"], "finished_at": row["finished_at"],
                        "result": self.storage.loads(row["result_json"]),
                    }
                events.extend(self._record_brain_turn_result(conn, dict(row), result, status == "PASSED"))
            if row["kind"] == "refresh_account":
                if row["status"] in ("PASSED", "FAILED"):
                    return {
                        "diag_id": diag_id, "status": row["status"], "finished_at": row["finished_at"],
                        "result": self.storage.loads(row["result_json"]),
                    }
                if status == "PASSED":
                    if not isinstance(result.get("account"), dict):
                        raise ValueError("Account refresh result must include an account")
                    if not self._store_refreshed_account(conn, row["node_id"], row["agent_id"], result["account"], events):
                        status = "FAILED"
                        result = {**result, "status": status, "summary": "Executor is no longer registered on this node"}
            if row["kind"] == "upgrade_worker":
                if row["status"] in ("PASSED", "FAILED"):
                    stored = self.storage.loads(row["result_json"], {}) or {}
                    if not stored.get("timed_out"):
                        return {
                            "diag_id": diag_id, "status": row["status"], "finished_at": row["finished_at"],
                            "result": stored,
                        }
                    # B126: the Broker gave up waiting and wrote that verdict itself. The Worker's own, arriving
                    # late (it keeps an unreported one), replaces it once and says what really happened.
                    result = {key: value for key, value in result.items() if key != "timed_out"}
                detail = result.get("detail") or result.get("summary")
                events.append(self._emit_event(
                    conn=conn, event_type="node.upgrade_finished" if status == "PASSED" else "node.upgrade_failed",
                    severity="INFO" if status == "PASSED" else "WARN", project_id="_global",
                    actor_kind="local_worker", actor_id=row["node_id"],
                    summary=result.get("summary") or f"Worker upgrade on '{row['node_id']}': {status}",
                    payload={"diag_id": diag_id, "node_id": row["node_id"], "status": status, "detail": detail},
                ))
            # A Brain token travels to the Worker once in the payload; it is not kept after the Worker answered (F2).
            payload = self.storage.loads(row["payload_json"], {})
            if isinstance(payload, dict) and payload.get("brain_token"):
                payload = _redacted_diag_payload(payload)
            conn.execute(
                "UPDATE node_diagnostics SET status = ?, result_json = ?, finished_at = ?, payload_json = ? WHERE diag_id = ?",
                (status, self.storage.dumps(result), now_iso, self.storage.dumps(payload), diag_id),
            )
            events.append(
                self._emit_event(
                    conn=conn,
                    event_type="node.diagnostic_completed",
                    severity="INFO" if status == "PASSED" else "WARN",
                    project_id="_global",
                    actor_kind="local_worker",
                    actor_id=row["node_id"],
                    summary=result.get("summary") or f"Diagnostic {row['kind']} on {row['node_id']}: {status}",
                    payload={"diag_id": diag_id, "node_id": row["node_id"], "kind": row["kind"], "status": status},
                )
            )
        for event in events:
            project_id = event["project_id"]
            self._broadcast_events([event], None if project_id == "_global" else project_id)
        if row["kind"] == "verify_merge":
            # The same diagnostic serves post-merge verification, a run's closing check, a sync's merge (B136), a
            # delivery to several sources and an undo (F85); each ignores the others'.
            self.complete_merge_check(diag_id=diag_id, result=result)
            self.complete_run_check(diag_id=diag_id, result=result)
            self.complete_sync_check(diag_id=diag_id, result=result)  # B136: a sync's merge
            self.complete_delivery_check(diag_id=diag_id, result=result)
            self.complete_undo_check(diag_id=diag_id, result=result)
        return {"diag_id": diag_id, "status": status, "finished_at": now_iso, "result": result}

    def _store_refreshed_account(
        self, conn: Connection, node_id: str, agent_id: str, account: dict[str, Any], events: list[dict[str, Any]],
    ) -> bool:
        worker = conn.execute("SELECT registration_json FROM worker_nodes WHERE node_id = ?", (node_id,)).fetchone()
        if not worker:
            return False
        registration = self.storage.loads(worker["registration_json"])
        for executor in registration["executors"]:
            if executor["agent_id"] != agent_id:
                continue
            before = dict(executor)
            previous_ts = _utc_timestamp((executor.get("account") or {}).get("checked_at"))
            executor["account"] = account
            validate_payload("worker-profile.schema.json", registration)
            checked_ts = _utc_timestamp(account["checked_at"])
            if previous_ts is None or (checked_ts is not None and checked_ts >= previous_ts):
                conn.execute(
                    "UPDATE worker_nodes SET registration_json = ? WHERE node_id = ?",
                    (self.storage.dumps(registration), node_id),
                )
                self._balance_was_read_in_tx(conn, node_id, before, executor, events)
            return True
        return False

    def get_diagnostic(self, diag_id: str) -> dict[str, Any] | None:
        row = self.storage.query_one("SELECT * FROM node_diagnostics WHERE diag_id = ?", (diag_id,))
        if not row:
            return None
        row["payload"] = _redacted_diag_payload(self.storage.loads(row.pop("payload_json"), {}))
        row["result"] = self.storage.loads(row.pop("result_json"))
        return row

    def list_node_diagnostics(self, node_id: str, limit: int = 15) -> list[dict[str, Any]]:
        rows = self.storage.query_all(
            "SELECT * FROM node_diagnostics WHERE node_id = ? ORDER BY created_at DESC, rowid DESC LIMIT ?",
            (node_id, max(1, min(limit, 50))),
        )
        for r in rows:
            r["payload"] = _redacted_diag_payload(self.storage.loads(r.pop("payload_json"), {}))
            r["result"] = self.storage.loads(r.pop("result_json"))
        return rows

    def latest_node_env_probe(self, node_id: str) -> dict[str, Any] | None:
        row = self.storage.query_one(
            """
            SELECT status, finished_at, result_json FROM node_diagnostics
            WHERE node_id = ? AND kind = 'probe_node_env' AND finished_at IS NOT NULL
            ORDER BY created_at DESC, rowid DESC LIMIT 1
            """,
            (node_id,),
        )
        if row:
            row["result"] = self.storage.loads(row.pop("result_json"), {})
        return row

    def resume_node_executor(self, node_id: str, agent_id: str) -> dict[str, Any]:
        events: list[dict[str, Any]] = []
        with self.storage.transaction() as conn:
            resumed = conn.execute(
                "DELETE FROM executor_recovery WHERE node_id = ? AND agent_id = ? AND paused_at IS NOT NULL",
                (node_id, agent_id),
            )
            if resumed.rowcount:
                events.append(self._emit_event(
                    conn=conn, event_type="executor.resumed", severity="INFO", project_id="_global",
                    actor_kind="human", actor_id="studio",
                    summary=f"Executor '{agent_id}' resumed on '{node_id}'",
                    payload={"node_id": node_id, "agent_id": agent_id},
                ))
        self._broadcast_events(events)
        if events:
            tasks = self.storage.query_all(
                "SELECT task_id FROM tasks WHERE target_agent = ? AND status = 'QUEUED' AND archived_at IS NULL",
                (agent_id,),
            )
            if tasks:
                self._push_worker_signal(node_id, {"type": "task.available", "task_ids": [t["task_id"] for t in tasks]})
        return {"resumed": bool(events), "node_id": node_id, "agent_id": agent_id}

    def list_nodes_overview(self) -> list[dict[str, Any]]:
        """Return rich per-node view merging live registrations, discovered CLIs, UI configs & diagnostics."""
        nodes_by_id: dict[str, dict[str, Any]] = {}
        broker_identity = (package_version(), build_id())
        workers = self.list_workers(include_offline=True)
        # Retired nodes stay listed while their leases drain (list_workers keeps them), then disappear (F07).
        listed = {w["node_id"] for w in workers}
        hidden = {
            row["node_id"]
            for row in self.storage.query_all("SELECT node_id FROM node_admin WHERE retired_at IS NOT NULL")
            if row["node_id"] not in listed
        }
        for w in workers:
            nid = w["node_id"]
            nodes_by_id[nid] = {
                "node_id": nid,
                "node_status": w.get("node_status", "ONLINE"),
                "host_os": w.get("host_os", "unknown"),
                "network_mode": w.get("network_mode", "local"),
                "tailscale_ip": w.get("tailscale_ip"),
                "last_seen_at": w.get("last_seen_at"),
                "executors": [
                    {**ex, "quota_refresh_supported": quota_refresh_supported(ex)}
                    for ex in w["executors"]
                ],
                "discovered_tools": w.get("discovered_tools", []),
                **node_version_view(w, broker_identity),
                "configured_executors": [],
                "recent_diagnostics": [],
            }

        for row in self.storage.query_all("SELECT node_id, issued_at FROM node_credentials WHERE revoked_at IS NULL"):
            nid = row["node_id"]
            if nid in hidden:
                continue
            if nid not in nodes_by_id:
                nodes_by_id[nid] = {
                    "node_id": nid,
                    "node_status": "PAIRED_OFFLINE",
                    "host_os": "unknown",
                    "network_mode": "local",
                    "tailscale_ip": None,
                    "last_seen_at": None,
                    "executors": [],
                    "discovered_tools": [],
                    **node_version_view({}, broker_identity),
                    "configured_executors": [],
                    "recent_diagnostics": [],
                }
            nodes_by_id[nid]["paired_at"] = row["issued_at"]

        for row in self.storage.query_all(
            "SELECT node_id, config_json, enabled, account_label"
            " FROM node_executor_configs ORDER BY agent_id ASC"
        ):
            nid = row["node_id"]
            if nid in nodes_by_id:
                config = {**self.storage.loads(row["config_json"]), "enabled": bool(row["enabled"])}
                if row["account_label"]:
                    config["account_label"] = row["account_label"]
                nodes_by_id[nid]["configured_executors"].append(config)

        for row in self.storage.query_all(
            "SELECT node_id, agent_id, paused_at, paused_reason FROM executor_recovery WHERE paused_at IS NOT NULL"
        ):
            node = nodes_by_id.get(row["node_id"])
            if node:
                for executor in node["executors"] + node["configured_executors"]:
                    if executor["agent_id"] == row["agent_id"]:
                        executor.update(paused_at=row["paused_at"], paused_reason=row["paused_reason"])

        joined = self.tailnet_node_ids()
        for nid, info in nodes_by_id.items():
            info["tailnet"] = nid in joined  # it joined over Tailscale: its Worker is part of BrainSwat there
            info["recent_diagnostics"] = [
                {**diag, **{part: {key: value for key, value in diag[part].items() if key not in _LONG_DIAG_FIELDS}
                            for part in ("payload", "result") if isinstance(diag[part], dict)}}
                for diag in self.list_node_diagnostics(nid, limit=8)
            ]

        return list(nodes_by_id.values())


def carry_verification_programs(registration: dict[str, Any], previous: dict[str, Any] | None) -> bool:
    """Fill a digest-only heartbeat's verification_programs from the stored registration (B82).

    A Worker sends the full snapshot only when it changes; otherwise just its digest. The stored list is kept when
    its digest matches. Returns True when the Broker has no list for the digest (for example a fresh database), so
    the Worker must send the full list on its next heartbeat; until then the snapshot is unknown here.
    """
    digest = registration.get("verification_programs_digest")
    if not digest or "verification_programs" in registration:
        return False
    previous = previous or {}
    stored = previous.get("verification_programs")
    if previous.get("verification_programs_digest") == digest and isinstance(stored, list):
        registration["verification_programs"] = stored
        return False
    return True


def node_version_view(registration: dict[str, Any], broker_identity: tuple[str | None, str | None]) -> dict[str, Any]:
    """A node's reported version, build and capabilities, and how they compare with this Broker's (B82)."""
    node_version = registration.get("worker_version")
    node_build = registration.get("worker_build")
    return {
        "worker_version": node_version,
        "worker_build": node_build,
        "worker_capabilities": list(registration.get("worker_capabilities") or []),
        "version_status": version_status(
            node_version, node_build, reference_version=broker_identity[0], reference_build=broker_identity[1],
        ),
    }


def _stranded_note(task_ids: list[str]) -> str:
    if not task_ids:
        return ""
    shown = ", ".join(task_ids[:5]) + (" ..." if len(task_ids) > 5 else "")
    return f"; {len(task_ids)} queued task(s) now have no enabled executor, reassign them: {shown}"


def _redacted_diag_payload(payload: Any) -> Any:
    """Diagnostic payloads as shown to operators: secrets the Worker needed are masked."""
    if isinstance(payload, dict) and payload.get("brain_token"):
        return {**payload, "brain_token": "***"}
    return payload
