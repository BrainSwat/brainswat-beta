"""Brain credentials, operator conversations, and run ownership."""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import shlex
import time
import uuid
from collections.abc import Callable
from pathlib import PureWindowsPath
from sqlite3 import Connection
from typing import Any

from ma_broker.scheduling.brain_stall import epoch_iso
from ma_broker.scheduling.brain_turns import OWN_FOLDER_CAPABILITY, TURN_EXECUTORS
from ma_broker.scheduling.common import NO_TEXT, TOKEN_ENDED, StateConflictError, message_text
from ma_broker.scheduling.lifecycle import OPEN_RUN_STATUSES
from ma_broker.scheduling.message_files import FILES_PER_MESSAGE
from ma_core.config import utc_now_iso
from ma_core.messages import columns, msg, stored, tr


IDENTIFIER_PATTERN = re.compile(r"[a-z0-9][a-z0-9_-]{1,31}")


class BrainOwnershipError(PermissionError):
    """A Brain attempted to mutate a run outside its ownership."""


class BrainRunNotFoundError(LookupError):
    """The run or task targeted by a Brain mutation does not exist."""


class BrainsMixin:
    def create_brain(self, brain_id: str, name: str, project_ids: list[str]) -> str:
        if brain_id == "operator" or not IDENTIFIER_PATTERN.fullmatch(brain_id):
            raise ValueError("Invalid Brain ID")
        if any(not IDENTIFIER_PATTERN.fullmatch(project_id) for project_id in project_ids):
            raise ValueError("Invalid project ID in Brain scope")
        token = secrets.token_urlsafe(32)
        with self.storage.transaction() as conn:
            inserted = conn.execute(
                """
                INSERT INTO brains (brain_id, name, token_hash, project_ids_json, created_at)
                VALUES (?, ?, ?, ?, ?) ON CONFLICT(brain_id) DO NOTHING
                """,
                (brain_id, name, hashlib.sha256(token.encode()).hexdigest(),
                 self.storage.dumps(project_ids), utc_now_iso()),
            )
            if not inserted.rowcount:
                raise StateConflictError(f"Brain '{brain_id}' already exists")
            event = self._emit_event(
                conn=conn, event_type="brain.created", severity="INFO", project_id="_global",
                actor_kind="human", actor_id="operator", summary=f"Brain '{brain_id}' created",
                payload={"brain_id": brain_id, "project_ids": project_ids},
            )
        self._broadcast_events([event])
        return token

    def list_brains(self) -> list[dict[str, Any]]:
        rows = self.storage.query_all(
            """
            SELECT brain_id, name, project_ids_json, allow_self_edit, allow_self_approve, allow_effort_choice,
                   self_approve_after_review, created_at, revoked_at, last_seen_at, managed, managed_workdir,
                   managed_node_id, driver_state,
                   driver_detail, driver_detail_i18n, session_id, short_id, driver_updated_at, turn_executor, turn_failures,
                   lease_holder, lease_expires_at, last_await_at, stalled_since, quota_resume_at,
                   driver_diag_id IS NOT NULL AND driver_state != 'STOPPED' AS legacy_driver, token_hash
            FROM brains ORDER BY brain_id
            """
        )
        cutoff = time.time() - 600
        turns, at_rest = self.running_turns(), self.turns_at_rest()
        for row in rows:
            row["turn"] = turns.get(row["brain_id"])
            row["rests_since"] = epoch_iso(at_rest.get(row["brain_id"]))
            # B65: set by the watchdog sweep (`brain_stall.py`); times as ISO like the rest of the Studio views.
            resume_at = row.pop("quota_resume_at")
            row["quota_resume_at"] = epoch_iso(resume_at) if row["turn_executor"] and row["driver_state"] == "FAILED" else None
            row["stalled"] = row["stalled_since"] is not None
            row["stalled_since"] = epoch_iso(row["stalled_since"])
            row["last_await_at"] = epoch_iso(row["last_await_at"])
            row["project_ids"] = self.storage.loads(row.pop("project_ids_json"))
            row["driver_detail"] = stored(row["driver_detail"], row.pop("driver_detail_i18n"))  # F39
            for flag in ("allow_self_edit", "allow_self_approve", "allow_effort_choice", "self_approve_after_review"):
                row[flag] = bool(row[flag])
            row["managed"] = bool(row["managed"])
            # Background mode is kept visible until a legacy Claude process is stopped.
            row["driver_mode"] = "background" if row.pop("legacy_driver") else "turns"
            row["attach_command"] = f"claude attach {row['short_id']}" if row["short_id"] else None
            seen = row["last_seen_at"]
            row["online"] = row["revoked_at"] is None and seen is not None and seen >= cutoff
            row["stood_down"] = row.pop("token_hash").startswith(TOKEN_ENDED)  # until the operator makes it a planner anew
            row["away"] = self.planner_away(row["brain_id"], cutoff + 600)
            row["files"] = self.planner_files(row["brain_id"]) if row["revoked_at"] is None else None  # F84
        return rows

    def session_terminal_target(
        self, *, brain_id: str | None = None, project_id: str | None = None, task_id: str | None = None,
        attempt_no: int | None = None,
    ) -> dict[str, Any]:
        """F29: the interactive command for a managed Brain or an executor attempt, and the node it lives on."""
        from ma_core.terminal_launch import brain_attach_argv, executor_resume_argv

        if brain_id:
            row = self.storage.query_one(
                "SELECT managed, short_id, managed_workdir FROM brains WHERE brain_id = ? AND revoked_at IS NULL",
                (brain_id,),
            )
            if row is None:
                raise ValueError(f"Brain '{brain_id}' not found")
            # Only a managed Brain can be attached; resuming an interactive one would start a second process
            # holding the same Brain identity.
            if not row["managed"] or not row["short_id"]:
                raise StateConflictError(f"Brain '{brain_id}' is not running in the background; nothing to attach to")
            activation = self._brain_activation(brain_id)
            return {
                "argv": brain_attach_argv(row["short_id"]),
                "cwd": row["managed_workdir"] or None,
                "node_id": activation["node_id"] if activation else None,
            }
        if not (project_id and task_id):
            raise ValueError("Give brain_id, or project_id and task_id")
        report_row = self._get_task_report_row(project_id, task_id, attempt_no)
        report = self.storage.loads(report_row["report_json"])
        session_id = str(report.get("session_id") or "")
        if not session_id:
            raise StateConflictError(f"Task '{task_id}' attempt #{report['attempt_no']} recorded no CLI session")
        agent_id = report["agent_id"]
        for node in self.list_workers(include_offline=True):
            for executor in node.get("executors") or []:
                if executor.get("agent_id") == agent_id:
                    return {
                        "argv": executor_resume_argv(str(executor.get("executor_type") or ""), session_id),
                        "cwd": None,
                        "attempt_no": report["attempt_no"],
                        "node_id": node["node_id"],
                    }
        raise StateConflictError(f"Agent '{agent_id}' is not registered on any node")

    def get_brain_config(self, brain_id: str) -> dict[str, bool]:
        row = self.storage.query_one(
            "SELECT allow_self_edit, allow_self_approve, allow_effort_choice, self_approve_after_review"
            " FROM brains WHERE brain_id = ?", (brain_id,),
        )
        if row is None:
            raise LookupError(f"Brain '{brain_id}' not found")
        return {key: bool(value) for key, value in row.items()}

    def _brain_activation(self, brain_id: str) -> dict[str, Any] | None:
        return self.storage.query_one(
            """
            SELECT agent_id, node_id, payload_json FROM node_diagnostics
            WHERE kind = 'provision_brain' AND json_extract(payload_json, '$.brain_id') = ?
            ORDER BY rowid DESC LIMIT 1
            """,
            (brain_id,),
        )

    def _brain_agent_id(self, brain_id: str) -> str:
        """Use the Agent bound during activation, or the Brain ID for manually issued tokens."""
        activation = self._brain_activation(brain_id)
        return (activation and activation["agent_id"]) or brain_id

    def set_brain_instructions(self, compiled: dict[str, dict[str, str] | None]) -> list[str]:
        """Store what Studio compiled for each Agent: `{"markdown", "prompt_hash"}`, or None for an Agent that is a
        Brain on no canvas. An Agent that is not named keeps its row (its canvas did not compile). Returns the
        Agents whose instructions changed; their sessions get the new text with their next turn.
        """
        changed: list[str] = []
        with self.storage.transaction() as conn:
            stored_hashes = {
                row["agent_id"]: row["prompt_hash"]
                for row in conn.execute("SELECT agent_id, prompt_hash FROM brain_instructions")
            }
            for agent_id, item in compiled.items():
                if item is None:
                    if agent_id in stored_hashes:
                        conn.execute("DELETE FROM brain_instructions WHERE agent_id = ?", (agent_id,))
                        changed.append(agent_id)
                elif stored_hashes.get(agent_id) != item["prompt_hash"]:
                    conn.execute(
                        "INSERT INTO brain_instructions (agent_id, markdown, prompt_hash, updated_at) VALUES (?, ?, ?, ?)"
                        " ON CONFLICT(agent_id) DO UPDATE SET markdown = excluded.markdown,"
                        " prompt_hash = excluded.prompt_hash, updated_at = excluded.updated_at",
                        (agent_id, item["markdown"], item["prompt_hash"], utc_now_iso()),
                    )
                    changed.append(agent_id)
        return changed

    def brain_instructions(self, brain_id: str, *, conn: Connection | None = None) -> dict[str, str] | None:
        """The current instructions of the Brain's Agent, or None when no canvas has that Agent as a Brain."""
        query = "SELECT markdown, prompt_hash FROM brain_instructions WHERE agent_id = ?"
        agent_id = self._brain_agent_id(brain_id)
        row = conn.execute(query, (agent_id,)).fetchone() if conn is not None else self.storage.query_one(query, (agent_id,))
        return {"markdown": row["markdown"], "prompt_hash": row["prompt_hash"]} if row else None

    def read_brain_instructions(self, brain_id: str | None) -> dict[str, Any]:
        """What a caller of `get_brain_instructions` gets: its own instructions, or why it has none."""
        if brain_id is None:
            return {"instructions": None, "reason": "This caller has no Brain identity, so it has no Brain instructions"}
        found = self.brain_instructions(brain_id)
        if found is None:
            return {"instructions": None, "reason": "No canvas has this Brain's Agent as a Brain"}
        return {"instructions": found["markdown"], "prompt_hash": found["prompt_hash"]}

    def set_brain_managed(self, brain_id: str, *, enabled: bool, workdir: str | None) -> dict[str, Any]:
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            brain = conn.execute("SELECT * FROM brains WHERE brain_id = ?", (brain_id,)).fetchone()
            if brain is None:
                raise LookupError(f"Brain '{brain_id}' not found")
            if enabled and brain["revoked_at"]:
                raise StateConflictError("Brain credentials are revoked")
            if enabled and brain["token_hash"].startswith(TOKEN_ENDED):
                raise StateConflictError(tr("brain.token_ended"))
            activation = self._brain_activation(brain_id) or {}
            settings = self.storage.loads(activation.get("payload_json"), {})
            agent_id = activation.get("agent_id") or brain_id
            legacy = brain["driver_diag_id"] and not brain["turn_executor"] and brain["driver_state"] != "STOPPED"
            if legacy:
                if enabled and workdir is not None and workdir.strip() != brain["managed_workdir"]:
                    raise StateConflictError("Stop the managed Brain before changing its working directory")
                return self._queue_legacy_brain_stop(conn, dict(brain), agent_id=agent_id, migrate=enabled)
            if not enabled:
                return self._enable_turn_brain(
                    conn, dict(brain), enabled=False, node_id=brain["managed_node_id"], agent_id=agent_id,
                    executor_type=brain["turn_executor"], workdir=brain["managed_workdir"], same_location=True,
                )
            candidates = [
                (node["node_id"], executor)
                for node in self.list_workers()
                for executor in node["executors"] if executor["agent_id"] == agent_id
            ]
            if not candidates:
                raise StateConflictError(f"No online Worker is registered for Agent '{agent_id}'")
            claude_eligible = [(node, "claude_code") for node, executor in candidates if self._is_claude_agent(node, executor)]
            turn_eligible = [
                (node, executor["executor_type"]) for node, executor in candidates
                if executor["executor_type"] in TURN_EXECUTORS and executor["executor_type"] != "claude_code"
            ]
            eligible = claude_eligible or turn_eligible
            if not eligible:
                raise StateConflictError(f"Agent '{agent_id}' must be a Claude Code, Codex, AGY or DeepSeek Harness executor")
            node_id, executor_type = next((item for item in eligible if item[0] == activation.get("node_id")), eligible[0])
            if len({node for node, _ in eligible}) > 1 and node_id != activation.get("node_id"):
                raise StateConflictError(f"Agent '{agent_id}' is registered on multiple online Worker nodes")
            current_dir = brain["managed_workdir"]
            default_dir = current_dir if brain["managed"] else settings.get("project_dir") or current_dir
            chosen_dir = (workdir if workdir is not None else default_dir or "").strip()
            if not chosen_dir:
                raise StateConflictError("Brain working directory is required")
            running = brain["managed"] and brain["driver_state"] not in (
                "FAILED", "CIRCUIT_OPEN", "STOPPED", "STOPPING",
            )
            if (running or brain["lease_holder"]) and current_dir and chosen_dir != current_dir:
                raise StateConflictError("Stop the managed Brain before changing its working directory")
            return self._enable_turn_brain(
                conn, dict(brain), enabled=True, node_id=node_id, agent_id=agent_id, executor_type=executor_type,
                workdir=chosen_dir, same_location=(
                    node_id == brain["managed_node_id"] and chosen_dir == current_dir
                    and (brain["turn_executor"] or "claude_code") == executor_type
                ),
            )

    def _queue_legacy_brain_stop(
        self, conn: Connection, brain: dict[str, Any], *, agent_id: str, migrate: bool,
    ) -> dict[str, Any]:
        previous = self.get_diagnostic(brain["driver_diag_id"])
        now = utc_now_iso()
        if previous:
            previous_payload = previous["payload"]
            if previous["status"] in ("PENDING", "RUNNING") and previous_payload.get("action") == "stop" and (
                bool(previous_payload.get("migrate_to_turns")) == migrate
            ):
                return previous
            if previous["status"] == "PENDING":
                conn.execute("UPDATE node_diagnostics SET status = 'FAILED', finished_at = ? WHERE diag_id = ?",
                             (now, previous["diag_id"]))
        payload = {
            "action": "stop", "brain_id": brain["brain_id"], "workdir": brain["managed_workdir"],
            "session_id": brain["session_id"], "short_id": brain["short_id"], "migrate_to_turns": migrate,
        }
        diag = self._insert_node_diagnostic(conn, brain["managed_node_id"], "brain_session", agent_id, payload, now)
        conn.execute(
            "UPDATE brains SET managed = ?, driver_diag_id = ?, driver_state = 'STOPPING', driver_detail = NULL,"
            " driver_detail_i18n = NULL,"
            " driver_updated_at = ?, stalled_since = NULL, stall_woken_at = NULL WHERE brain_id = ?",
            (migrate, diag["diag_id"], now, brain["brain_id"]),
        )
        return diag

    def _is_claude_agent(self, node_id: str, executor: dict[str, Any]) -> bool:
        if executor["executor_type"] == "claude_code":
            return True
        if executor["executor_type"] != "custom":
            return False
        row = self.storage.query_one(
            "SELECT config_json FROM node_executor_configs WHERE node_id = ? AND agent_id = ?",
            (node_id, executor["agent_id"]),
        )
        config = self.storage.loads(row["config_json"], {}) if row else {}
        binary = config.get("binary")
        if not binary and config.get("command_template"):
            try:
                binary = next(iter(shlex.split(config["command_template"], posix=False)), "")
            except ValueError:
                return False
        if not binary:
            detail = executor.get("health_detail") or ""
            binary = detail.removeprefix("Resolved: ")
        return PureWindowsPath(binary.strip('"')).name.lower() in {"claude", "claude.exe", "claude.cmd"}


    def update_brain_config(
        self, brain_id: str, *, allow_self_edit: bool | None = None, allow_self_approve: bool | None = None,
        allow_effort_choice: bool | None = None, self_approve_after_review: bool | None = None,
    ) -> dict[str, Any]:
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = self.get_brain_config(brain_id)
            changes = {
                "allow_self_edit": allow_self_edit, "allow_self_approve": allow_self_approve,
                "allow_effort_choice": allow_effort_choice, "self_approve_after_review": self_approve_after_review,
            }
            updated = {**current, **{key: value for key, value in changes.items() if value is not None}}
            result = {"brain_id": brain_id, **updated}
            if updated == current:
                return result
            conn.execute(
                "UPDATE brains SET allow_self_edit = ?, allow_self_approve = ?, allow_effort_choice = ?,"
                " self_approve_after_review = ? WHERE brain_id = ?",
                (updated["allow_self_edit"], updated["allow_self_approve"], updated["allow_effort_choice"],
                 updated["self_approve_after_review"], brain_id),
            )
            event = self._emit_event(
                conn=conn, event_type="brain.config_updated", severity="INFO", project_id="_global",
                actor_kind="human", actor_id="operator", summary=f"Brain '{brain_id}' config updated",
                payload=result,
            )
        self._broadcast_events([event])
        return result

    def revoke_brain(self, brain_id: str) -> list[dict[str, Any]]:
        """Invalidate the Brain's token, and have each machine it was activated on remove what that wrote there (B178).
        Returns those cleanup diagnostics; one for a machine that is offline waits for it."""
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            updated = conn.execute(
                "UPDATE brains SET revoked_at = ? WHERE brain_id = ? AND revoked_at IS NULL",
                (utc_now_iso(), brain_id),
            )
            if not updated.rowcount:
                if not conn.execute("SELECT 1 FROM brains WHERE brain_id = ?", (brain_id,)).fetchone():
                    raise ValueError(f"Brain '{brain_id}' not found")
                return []
            cleanups = self._queue_brain_cleanup_in_tx(conn, brain_id)
            event = self._emit_event(
                conn=conn, event_type="brain.revoked", severity="INFO", project_id="_global",
                actor_kind="human", actor_id="operator", summary=f"Brain '{brain_id}' revoked",
                payload={"brain_id": brain_id},
            )
        self._broadcast_events([event])
        self._signal_diagnostics(cleanups)
        return cleanups

    def stand_down_brain(self, brain_id: str) -> None:
        """A planner on a computer that joined this one stops: no turn of it starts any more, its token is worthless at
        once, and that computer removes it. The Brain keeps its name and its conversations; activating it again gives it
        a new token."""
        self._stand_down(lambda conn: [brain_id])

    def stand_down_brains_of_node(self, node_id: str) -> None:
        """The same for every planner of a computer that joined this one and is removed now."""
        self._stand_down(lambda conn: [
            brain_id for brain_id, on_node in self._joined_brains_in_tx(conn).items() if on_node == node_id
        ])

    def joined_brains(self) -> list[str]:
        """The Brains with managed turns on a computer that joined this one."""
        with self.storage.transaction() as conn:
            return sorted(self._joined_brains_in_tx(conn, managed_only=True))

    def _joined_brains_in_tx(self, conn: Connection, *, managed_only: bool = False) -> dict[str, str]:
        return {
            row["brain_id"]: row["managed_node_id"] for row in conn.execute(
                "SELECT b.brain_id, b.managed_node_id, b.managed, w.registration_json FROM brains b"
                " JOIN worker_nodes w ON w.node_id = b.managed_node_id WHERE b.revoked_at IS NULL",
            )
            if (row["managed"] or not managed_only)
            and OWN_FOLDER_CAPABILITY in (self.storage.loads(row["registration_json"], {}).get("worker_capabilities") or [])
        }

    def _stand_down(self, which: Callable[[Connection], list[str]]) -> None:
        events: list[dict[str, Any]] = []
        cleanups: list[dict[str, Any]] = []
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            for brain_id in which(conn):
                self._stand_down_in_tx(conn, brain_id, events, cleanups)
        self._broadcast_events(events)
        self._signal_diagnostics(cleanups)

    def _stand_down_in_tx(
        self, conn: Connection, brain_id: str, events: list[dict[str, Any]], cleanups: list[dict[str, Any]],
    ) -> None:
        query = "SELECT * FROM brains WHERE brain_id = ? AND revoked_at IS NULL"
        brain = conn.execute(query, (brain_id,)).fetchone()
        if brain is None:
            return
        if not brain["token_hash"].startswith(TOKEN_ENDED):
            conn.execute("UPDATE brains SET token_hash = ? WHERE brain_id = ?", (TOKEN_ENDED + brain["token_hash"], brain_id))
        if brain["managed"]:
            detail = msg("brain.stood_down")
            self._enable_turn_brain(
                conn, dict(brain), enabled=False, node_id=brain["managed_node_id"], agent_id=brain_id,
                executor_type=brain["turn_executor"], workdir=brain["managed_workdir"], same_location=True,
            )
            conn.execute("UPDATE brains SET driver_detail = ?, driver_detail_i18n = ? WHERE brain_id = ?",
                         (*columns(detail), brain_id))
            # Its turn can do nothing any more without the token, and its CLI is stopped there.
            if brain["lease_holder"]:
                events += self._drop_turn_in_tx(conn, dict(conn.execute(query, (brain_id,)).fetchone()), detail, time.time())
        cleanups += self._queue_brain_cleanup_in_tx(conn, brain_id)
        events.append(self._emit_event(
            conn=conn, event_type="brain.config_updated", severity="INFO", project_id="_global",
            actor_kind="human", actor_id="operator", summary=f"Brain '{brain_id}' stood down: its token no longer works",
            payload={"brain_id": brain_id, "reason": "stood_down"},
        ))

    def _signal_diagnostics(self, diagnostics: list[dict[str, Any]]) -> None:
        for diag in diagnostics:
            self._push_worker_signal(
                diag["node_id"], {"type": "diagnostic.run", "diag_id": diag["diag_id"], "kind": diag["kind"]},
            )

    def _queue_brain_cleanup_in_tx(self, conn: Connection, brain_id: str) -> list[dict[str, Any]]:
        agent_id = self._brain_agent_id(brain_id)
        by_node: dict[str, list[dict[str, Any]]] = {}
        for row in conn.execute(
            "SELECT d.node_id, d.payload_json FROM node_diagnostics d JOIN worker_nodes w ON w.node_id = d.node_id"
            " WHERE d.kind = 'provision_brain' AND json_extract(d.payload_json, '$.brain_id') = ? ORDER BY d.rowid",
            (brain_id,),
        ):
            payload = self.storage.loads(row["payload_json"], {})
            item = {key: payload.get(key) for key in ("cli_type", "scope", "project_dir")}
            if item not in by_node.setdefault(row["node_id"], []):
                by_node[row["node_id"]].append(item)
        brain = conn.execute(
            "SELECT managed_node_id, managed_workdir FROM brains WHERE brain_id = ?", (brain_id,),
        ).fetchone()
        if brain["managed_workdir"] and brain["managed_node_id"] in by_node:
            # A hosted Claude Code Brain also gets a project configuration in the directory it runs in.
            item = {"cli_type": "claude", "scope": "project", "project_dir": brain["managed_workdir"]}
            if item not in by_node[brain["managed_node_id"]]:
                by_node[brain["managed_node_id"]].append(item)
        return [
            self._insert_node_diagnostic(
                conn, node_id, "unprovision_brain", agent_id,
                {"brain_id": brain_id, "registrations": registrations}, utc_now_iso(),
            )
            for node_id, registrations in by_node.items()
        ]

    def _find_brain_token(self, token: str, *, revoked: bool | None) -> dict[str, Any] | None:
        digest = hashlib.sha256(token.encode()).hexdigest()
        for row in self.storage.query_all("SELECT * FROM brains"):
            ended = row["token_hash"].startswith(TOKEN_ENDED)
            if hmac.compare_digest(digest, row["token_hash"].removeprefix(TOKEN_ENDED)) and (
                revoked is None or revoked == (ended or row["revoked_at"] is not None)
            ):
                return row
        return None

    def resolve_brain_token(self, token: str) -> dict[str, Any] | None:
        return self._find_brain_token(token, revoked=False)

    def is_revoked_brain_token(self, token: str) -> bool:
        return self._find_brain_token(token, revoked=True) is not None

    def is_brain_token(self, token: str) -> bool:
        return self._find_brain_token(token, revoked=None) is not None

    def touch_brain(self, brain_id: str) -> bool:
        with self.storage.transaction() as conn:
            updated = conn.execute(
                "UPDATE brains SET last_seen_at = ? WHERE brain_id = ? AND revoked_at IS NULL",
                (time.time(), brain_id),
            )
            return bool(updated.rowcount)

    def _require_active_brain_for_project(self, conn: Connection, brain_id: str, project_id: str) -> None:
        brain = conn.execute(
            "SELECT project_ids_json, revoked_at, token_hash FROM brains WHERE brain_id = ?",
            (brain_id,),
        ).fetchone()
        if not brain:
            raise ValueError(f"Brain '{brain_id}' is not active. Activate it on the Brain card first.")
        if brain["revoked_at"] is not None:
            raise ValueError(f"Brain '{brain_id}' was revoked. Activate a Brain with a new ID.")
        if brain["token_hash"].startswith(TOKEN_ENDED):
            raise ValueError(tr("brain.token_ended"))
        if project_id not in self.storage.loads(brain["project_ids_json"]):
            raise ValueError(f"Brain '{brain_id}' token does not allow access to project '{project_id}'")

    def post_operator_message(
        self, brain_id: str, project_id: str, text: str, run_id: str | None = None,
        conversation_id: str | None = None, change_planner: bool = False, file_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        return self._write_brain_message(
            brain_id, project_id, text, run_id=run_id, from_brain=False, conversation_id=conversation_id,
            change_planner=change_planner, file_ids=file_ids,
        )

    def reply_from_brain(
        self, brain_id: str, project_id: str, text: str,
        in_reply_to: str | None = None, run_id: str | None = None, notify_only: bool = False,
        propose_run: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Store a Brain message. A `notify_only` one is shown in the chat but never asks the operator for an answer.

        F54: `propose_run` (goal, optional title) proposes a run in the reply's conversation. It starts at once when
        the reply answers an operator message in the conversation's managed turn (`_check_start_from_message_in_tx`);
        otherwise the operator starts it from the card. The reply is stored either way; the result's `proposal` says
        whether a run started and why not.
        """
        proposal = self._clean_proposal(propose_run) if propose_run is not None else None
        message = self._write_brain_message(
            brain_id, project_id, text, run_id=run_id, in_reply_to=in_reply_to, from_brain=True,
            notify_only=notify_only, proposal=proposal,
        )
        if proposal is None:
            return message
        try:
            run = self.create_or_update_run(
                project_id=project_id, title=proposal["title"], goal=proposal["goal"], brain_id=brain_id,
                conversation_id=message["conversation_id"], from_message_id=message["message_id"], self_start=True,
            )
        except (PermissionError, ValueError) as exc:  # the reply is stored: never fail it over the start
            outcome = {"run_id": None, "note": f"Proposed only; the operator starts it from the card. {exc}"}
        else:
            message["notify_only"] = 1
            outcome = {"run_id": run["run_id"], "note": "Run started: submit its tasks now. The operator sees them in the "
                       "conversation, so do not write again to say that you did"}
        return {**message, "proposal": {**proposal, **outcome}}

    def mark_brain_messages_read(self, message_id: str) -> dict[str, Any]:
        """Mark a Brain message and every earlier Brain message of its thread read (see `_mark_brain_messages_read`).

        Idempotent; raises LookupError for an unknown or operator-sent message ID.
        """
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT rowid, * FROM brain_messages WHERE message_id = ? AND direction = 'from_brain'",
                (message_id,),
            ).fetchone()
            if row is None:
                raise LookupError(f"Brain message '{message_id}' not found")
            marked = self._mark_brain_messages_read(
                conn, row["brain_id"], row["project_id"], row["run_id"], (row["created_at"], row["rowid"]),
                conversation_id=row["conversation_id"],
            )
        return {"message_id": message_id, "read": True, "marked": marked}

    @staticmethod
    def _mark_brain_messages_read(
        conn: Connection, brain_id: str, project_id: str, run_id: str | None, upto: tuple[str, int] | None,
        *, conversation_id: str | None = None,
    ) -> int:
        """Mark unread Brain messages of a thread read, up to and including `(created_at, rowid)`.

        A thread is an F54 conversation, or else the messages of one (Brain, project, run) outside conversations.
        """
        sql = (
            "UPDATE brain_messages SET read_at = ? WHERE direction = 'from_brain' AND read_at IS NULL "
            "AND project_id = ? "
        )
        params: list[Any] = [utc_now_iso(), project_id]
        if conversation_id is not None:  # whoever its planner was then
            sql += "AND conversation_id = ?"
            params.append(conversation_id)
        else:
            sql += "AND brain_id = ? AND conversation_id IS NULL AND run_id IS ?"
            params.extend((brain_id, run_id))
        if upto is not None:
            sql += " AND (created_at, rowid) <= (?, ?)"
            params.extend(upto)
        return conn.execute(sql, params).rowcount

    def _write_brain_message(
        self, brain_id: str, project_id: str, text: str, *,
        run_id: str | None, from_brain: bool, in_reply_to: str | None = None, notify_only: bool = False,
        conversation_id: str | None = None, proposal: dict[str, str] | None = None, change_planner: bool = False,
        file_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """`change_planner`: the conversation goes to `brain_id` first, in the same transaction. `file_ids`: uploads that
        go along (F84); the text may be empty then."""
        if file_ids:
            if len(file_ids) > FILES_PER_MESSAGE:
                raise ValueError(tr("files.too_many", limit=FILES_PER_MESSAGE))
            self.require_planner_files(brain_id)
            text = text if text.strip() else NO_TEXT
        if not text.strip():
            raise ValueError("Message text must not be empty")
        if len(text) > 4000:
            raise ValueError("Message text must be at most 4000 characters")
        events: list[dict[str, Any]] = []
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                self._require_active_brain_for_project(conn, brain_id, project_id)
            except ValueError as exc:
                raise StateConflictError(str(exc)) from exc
            if conversation_id is None:  # F54: a message about a conversation's run belongs to that conversation
                conversation_id = self._message_conversation_in_tx(
                    conn, brain_id, project_id, in_reply_to, run_id, from_brain=from_brain,
                )
            if proposal is not None and conversation_id is None:
                raise ValueError("propose_run needs a conversation: reply to an operator message of one (in_reply_to)")
            if conversation_id is not None:
                conversation = self._require_conversation_in_tx(conn, conversation_id, open_only=not from_brain)
                if change_planner and conversation["brain_id"] != brain_id:
                    events += self._change_planner_in_tx(conn, conversation, brain_id)
                elif (conversation["brain_id"], conversation["project_id"]) != (brain_id, project_id):
                    raise StateConflictError(
                        f"Conversation '{conversation_id}' is with Brain '{conversation['brain_id']}' about project "
                        f"'{conversation['project_id']}'"
                    )
                conn.execute(
                    "UPDATE conversations SET updated_at = ? WHERE conversation_id = ?", (utc_now_iso(), conversation_id),
                )
            message = {
                "message_id": f"msg-{uuid.uuid4().hex}",
                "brain_id": brain_id,
                "project_id": project_id,
                "run_id": run_id,
                "direction": "from_brain" if from_brain else "to_brain",
                "text": text,
                "in_reply_to": in_reply_to,
                "created_at": utc_now_iso(),
                "notify_only": 1 if from_brain and notify_only else 0,
                "read_at": None,
                "conversation_id": conversation_id,
                "kind": "reply" if from_brain else "operator",
                "proposal_json": self.storage.dumps(proposal) if proposal else None,
                "steps_json": None,
            }
            if not from_brain:  # an operator message answers everything the Brain said before it
                self._mark_brain_messages_read(
                    conn, brain_id, project_id, run_id, None, conversation_id=conversation_id,
                )
            if file_ids:
                self._attach_files_in_tx(conn, message, file_ids)
                message["files"] = len(file_ids)
            events.append(self._insert_brain_message_in_tx(conn, message))
        self._broadcast_events(events)
        return {**message, "text": message_text(text)}

    def _insert_brain_message_in_tx(self, conn: Connection, message: dict[str, Any]) -> dict[str, Any]:
        """Store a message and emit its `brain.reply` / `brain.message` event; the caller has checked its thread."""
        from_brain = message["direction"] == "from_brain"
        conn.execute(
            """
            INSERT INTO brain_messages (
                message_id, brain_id, project_id, run_id, direction, text, in_reply_to, created_at, notify_only,
                conversation_id, kind, proposal_json, steps_json
            ) VALUES (
                :message_id, :brain_id, :project_id, :run_id, :direction, :text, :in_reply_to, :created_at,
                :notify_only, :conversation_id, :kind, :proposal_json, :steps_json
            )
            """,
            message,
        )
        return self._brain_message_event_in_tx(conn, message)

    def _brain_message_event_in_tx(
        self, conn: Connection, message: dict[str, Any], *, handed_over: bool = False,
    ) -> dict[str, Any]:
        """`handed_over`: a stored operator message given to the conversation's new planner; it was shown already."""
        from_brain = message["direction"] == "from_brain"
        brain_id, conversation_id = message["brain_id"], message["conversation_id"]
        return self._emit_event(
            conn=conn, event_type="brain.reply" if from_brain else "brain.message", severity="INFO",
            project_id=message["project_id"], run_id=message["run_id"],
            actor_kind="claude_brain" if from_brain else "human", actor_id=brain_id if from_brain else "operator",
            summary=f"Brain '{brain_id}' replied to the operator" if from_brain else f"Operator messaged Brain '{brain_id}'",
            payload={
                "message_id": message["message_id"], "in_reply_to": message["in_reply_to"],
                "notify_only": bool(message["notify_only"]),
                **({"conversation_id": conversation_id} if conversation_id else {}),
            } if from_brain else {
                "message_id": message["message_id"], "target_brain_id": brain_id, "run_id": message["run_id"],
                "text": message["text"], **({"conversation_id": conversation_id} if conversation_id else {}),
                **({"handed_over": True} if handed_over else {}),
                **({"files": message["files"]} if message.get("files") else {}),
            },
        )

    def list_brain_messages(
        self, brain_id: str, project_id: str | None = None, after: str | None = None, limit: int = 100,
    ) -> list[dict[str, Any]]:
        """List oldest first, resuming after a message ID in the conversation."""
        sql = "SELECT * FROM brain_messages WHERE brain_id = ?"
        params: list[Any] = [brain_id]
        if project_id is not None:
            sql += " AND project_id = ?"
            params.append(project_id)
        if after is not None:
            cursor = self.storage.query_one(
                "SELECT created_at, rowid FROM brain_messages WHERE brain_id = ? AND message_id = ?", (brain_id, after),
            )
            if cursor is None:
                raise ValueError("Unknown message cursor for this Brain")
            sql += " AND (created_at, rowid) > (?, ?)"
            params.extend((cursor["created_at"], cursor["rowid"]))
        rows = self.storage.query_all(sql + " ORDER BY created_at, rowid LIMIT ?", (*params, max(1, min(limit, 200))))
        return [{**row, "text": message_text(row["text"])} for row in rows]

    def _emit_run_planning_requested(
        self, conn: Connection, *, project_id: str, run_id: str, title: str, goal: str, brain_id: str,
        conversation_id: str | None = None,
    ) -> dict[str, Any]:
        # F54: the operator's choices for the run travel with the request, so the Brain plans within them.
        row = conn.execute("SELECT allowed_agents_json, verification_json FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        choices = {
            key: value for key, value in (
                ("allowed_agents", self.storage.loads(row["allowed_agents_json"], None) if row else None),
                ("verification", self.storage.loads(row["verification_json"], None) if row else None),
            ) if value
        }
        return self._emit_event(
            conn=conn, event_type="run.planning_requested", severity="INFO", project_id=project_id,
            run_id=run_id, actor_kind="human", actor_id="operator",
            summary=f"Planning requested for run '{run_id}': {title}",
            payload={"run_id": run_id, "title": title, "goal": goal, "owner_brain_id": brain_id,
                     "requested_by": "operator", **({"conversation_id": conversation_id} if conversation_id else {}),
                     **choices},
        )

    def set_run_owner(self, run_id: str, brain_id: str | None) -> dict[str, Any]:
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            run = self.get_run(run_id)
            if not run:
                raise LookupError(f"Run '{run_id}' not found")
            project_id = run["project_id"]
            if brain_id is not None:
                self._require_active_brain_for_project(conn, brain_id, project_id)
            previous_owner = run["owner_brain_id"]
            if previous_owner == brain_id:
                return run
            conversation = conn.execute(
                "SELECT c.conversation_id, c.brain_id FROM runs r JOIN conversations c"
                " ON c.conversation_id = r.conversation_id WHERE r.run_id = ?",
                (run_id,),
            ).fetchone()
            conversation_id = conversation["conversation_id"] if conversation else None
            if conversation_id and brain_id is not None and brain_id != conversation["brain_id"]:
                raise StateConflictError(
                    f"Run '{run_id}' belongs to conversation '{conversation_id}' with Brain '{conversation['brain_id']}';"
                    " the operator may take it over or hand it back to that Brain, but not to another Brain (stop the"
                    " run and continue in a new conversation)"
                )
            events = self._give_run_in_tx(
                conn, project_id=project_id, run_id=run_id, title=run["title"], goal=run["goal"], before=previous_owner,
                brain_id=brain_id, conversation_id=conversation_id,
            )
        self._broadcast_events(events, project_id)
        return {**run, "owner_brain_id": brain_id}

    def _give_run_in_tx(
        self, conn: Connection, *, project_id: str, run_id: str, title: str, goal: str, before: str | None,
        brain_id: str | None, conversation_id: str | None,
    ) -> list[dict[str, Any]]:
        """The run goes to another planner, which is asked to carry it on, or to the operator (None)."""
        conn.execute("UPDATE runs SET owner_brain_id = ? WHERE run_id = ?", (brain_id, run_id))
        events = [self._emit_event(
            conn=conn, event_type="run.owner_changed", severity="INFO", project_id=project_id,
            run_id=run_id, actor_kind="human", actor_id="operator",
            summary=f"Run '{run_id}' assigned to '{brain_id or 'operator'}'",
            payload={"previous_owner_brain_id": before, "owner_brain_id": brain_id},
        )]
        if brain_id is not None:
            events.append(self._emit_run_planning_requested(
                conn, project_id=project_id, run_id=run_id, title=title, goal=goal, brain_id=brain_id,
                conversation_id=conversation_id,
            ))
        return events

    def open_runs_of_brain(self, brain_id: str) -> list[str]:
        """The unfinished runs that belong to this Brain, in every project."""
        placeholders = ",".join("?" * len(OPEN_RUN_STATUSES))
        return [row["run_id"] for row in self.storage.query_all(
            f"SELECT run_id FROM runs WHERE owner_brain_id = ? AND status IN ({placeholders})",
            (brain_id, *OPEN_RUN_STATUSES),
        )]

    def _require_brain_run_owner(
        self, conn: Connection, project_id: str, brain_id: str | None, *,
        run_id: str | None = None, task_id: str | None = None, allow_new: bool = False,
    ) -> None:
        if brain_id is None:
            return
        if task_id is not None:
            run = conn.execute(
                """
                SELECT r.project_id, r.owner_brain_id
                FROM tasks t JOIN runs r ON r.run_id = t.run_id WHERE t.task_id = ?
                """,
                (task_id,),
            ).fetchone()
        else:
            run = conn.execute(
                "SELECT project_id, owner_brain_id FROM runs WHERE run_id = ?", (run_id,),
            ).fetchone()
        if run is None:
            if allow_new:
                return
            raise BrainRunNotFoundError("Run or task not found")
        if run["project_id"] != project_id or run["owner_brain_id"] != brain_id:
            raise BrainOwnershipError("Only the owning Brain can modify this run")

    def sync_brain_projects(self, desired: dict[str, list[str]]) -> dict[str, list[str]]:
        """Give each named Brain exactly the given projects: its projects follow its canvases (F61).

        A project the Brain loses while it still owns unfinished runs there is kept until they finish, so a run is
        never cut off from its Brain. Revoked or unknown Brains and unregistered projects are ignored. No token
        changes, except that a planner on a computer that joined this one stands down when nothing is left. Returns the
        Brains whose projects changed, with their new list.
        """
        if not desired:
            return {}
        registered = {row["project_id"] for row in self.storage.query_all("SELECT project_id FROM projects")}
        placeholders = ", ".join("?" for _ in OPEN_RUN_STATUSES)
        changed: dict[str, list[str]] = {}
        events: list[dict[str, Any]] = []
        cleanups: list[dict[str, Any]] = []
        with self.storage.transaction() as conn:
            joined = self._joined_brains_in_tx(conn, managed_only=True)
            for brain_id, project_ids in sorted(desired.items()):
                row = conn.execute(
                    "SELECT project_ids_json FROM brains WHERE brain_id = ? AND revoked_at IS NULL", (brain_id,),
                ).fetchone()
                if row is None:
                    continue
                current = self.storage.loads(row["project_ids_json"], []) or []
                busy = {
                    run["project_id"] for run in conn.execute(
                        f"SELECT DISTINCT project_id FROM runs WHERE owner_brain_id = ? AND status IN ({placeholders})",
                        (brain_id, *OPEN_RUN_STATUSES),
                    )
                }
                wanted = sorted((set(project_ids) & registered) | (busy & set(current)))
                if not wanted and brain_id in joined:
                    self._stand_down_in_tx(conn, brain_id, events, cleanups)
                if wanted == sorted(current):
                    continue
                conn.execute("UPDATE brains SET project_ids_json = ? WHERE brain_id = ?", (self.storage.dumps(wanted), brain_id))
                events.append(self._emit_event(
                    conn=conn, event_type="brain.config_updated", severity="INFO", project_id="_global",
                    actor_kind="human", actor_id="operator",
                    summary=f"Brain '{brain_id}' now covers the projects on its canvases: {', '.join(wanted) or 'none'}",
                    payload={
                        "brain_id": brain_id, "project_ids": wanted, "reason": "canvas",
                        "added": sorted(set(wanted) - set(current)), "removed": sorted(set(current) - set(wanted)),
                    },
                ))
                changed[brain_id] = wanted
        if events:
            self._broadcast_events(events)
        self._signal_diagnostics(cleanups)
        return changed

    def issue_brain_token(self, brain_id: str, name: str, project_ids: list[str]) -> tuple[str, bool]:
        """Create the Brain, or give an active one a fresh token and the given scope; return (token, created).

        Used by Studio's one-click activation (F2): the old token stops working at once. A revoked Brain stays
        revoked; activate a new Brain ID instead.
        """
        if brain_id == "operator" or not IDENTIFIER_PATTERN.fullmatch(brain_id):
            raise ValueError("Invalid Brain ID")
        if not project_ids or any(not IDENTIFIER_PATTERN.fullmatch(p) for p in project_ids):
            raise ValueError("A Brain needs at least one valid project ID")
        existing = self.storage.query_one("SELECT revoked_at FROM brains WHERE brain_id = ?", (brain_id,))
        if existing is None:
            return self.create_brain(brain_id, name, project_ids), True
        if existing["revoked_at"]:
            raise StateConflictError(f"Brain '{brain_id}' was revoked; activate it under a new Brain ID")
        token = secrets.token_urlsafe(32)
        with self.storage.transaction() as conn:
            conn.execute(
                "UPDATE brains SET token_hash = ?, name = ?, project_ids_json = ? WHERE brain_id = ? AND revoked_at IS NULL",
                (hashlib.sha256(token.encode()).hexdigest(), name, self.storage.dumps(project_ids), brain_id),
            )
            # Left from standing down: handed out again after this activation, it would remove the new token.
            conn.execute(
                "UPDATE node_diagnostics SET status = 'FAILED', finished_at = ? WHERE kind = 'unprovision_brain'"
                " AND status IN ('PENDING', 'RUNNING') AND json_extract(payload_json, '$.brain_id') = ?",
                (utc_now_iso(), brain_id),
            )
            event = self._emit_event(
                conn=conn, event_type="brain.token_rotated", severity="INFO", project_id="_global",
                actor_kind="human", actor_id="operator", summary=f"Brain '{brain_id}' received a new token",
                payload={"brain_id": brain_id, "project_ids": project_ids},
            )
        self._broadcast_events([event])
        return token, False
