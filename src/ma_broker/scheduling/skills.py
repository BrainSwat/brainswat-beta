"""F90: the skills the operator added to a project, and which agent gets which.

Only a tick hands a skill out: the claim of a task and a planner's turn name the skills of their agent by hash, and the
Worker fetches the files over its own route. What an agent finds by itself is not kept here (`ma_core/skills.py`).
"""

from __future__ import annotations

import contextlib
import os
import re
import secrets
from collections.abc import Iterable
from pathlib import Path
from sqlite3 import Connection
from typing import Any

from ma_core.config import utc_now_iso
from ma_core.skills import Files, SkillRefused, describe, pack, place_name, unpack

MAX_SKILLS = 40  # each one's name and description is in every request of the agents that have it
_HASH = re.compile(r"[0-9a-f]{64}")


class SkillsMixin:
    @property
    def _skills_dir(self) -> Path:
        return self.config.data_dir / "skills"

    def skill_files(self, digest: str) -> Files:
        try:
            return unpack(digest, (self._skills_dir / f"{digest}.json").read_bytes())
        except (OSError, ValueError, KeyError) as exc:
            raise SkillRefused("skills.unreadable", error=str(exc)[:300]) from None

    def _store_skill(self, files: Files) -> str:
        digest, data = pack(files)
        self._skills_dir.mkdir(parents=True, exist_ok=True)
        target = self._skills_dir / f"{digest}.json"
        if not target.is_file():
            beside = target.with_suffix(f".{secrets.token_hex(4)}.tmp")
            beside.write_bytes(data)
            os.replace(beside, target)
        return digest

    def drop_unused_skill_files(self) -> None:
        """Bundles no project uses any more. One that cannot be deleted now goes the next time."""
        if self._skills_dir.is_dir():
            used = {row["hash"] for row in self.storage.query_all("SELECT DISTINCT hash FROM skills")}
            for path in self._skills_dir.iterdir():
                if path.name.split(".")[0] not in used:
                    with contextlib.suppress(OSError):
                        path.unlink()

    # ---- the operator's side -----------------------------------------------------------------------------------

    def project_skills(self, project_id: str) -> list[dict[str, Any]]:
        ticks: dict[str, list[str]] = {}
        for row in self.storage.query_all("SELECT skill_id, agent_id FROM skill_uses WHERE project_id = ? ORDER BY agent_id", (project_id,)):
            ticks.setdefault(row["skill_id"], []).append(row["agent_id"])
        return [
            {**{key: row[key] for key in ("skill_id", "name", "description", "hash", "added_at", "updated_at")},
             "source": self.storage.loads(row["source_json"], {}), "agents": ticks.get(row["skill_id"], [])}
            for row in self.storage.query_all("SELECT * FROM skills WHERE project_id = ? ORDER BY name", (project_id,))
        ]

    def project_skill(self, project_id: str, skill_id: str) -> dict[str, Any]:
        found = next((skill for skill in self.project_skills(project_id) if skill["skill_id"] == skill_id), None)
        if found is None:
            raise SkillRefused("skills.gone")
        return found

    def add_skill(self, project_id: str, files: Files, source: dict[str, Any], agents: Iterable[str]) -> dict[str, Any]:
        about = describe(files, place_name(source))
        self._store_skill(files)
        now, skill_id = utc_now_iso(), f"sk-{secrets.token_hex(5)}"
        with self.storage.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("SELECT 1 FROM projects WHERE project_id = ?", (project_id,)).fetchone() is None:
                raise LookupError(f"Project '{project_id}' not found")
            if conn.execute("SELECT 1 FROM skills WHERE project_id = ? AND name = ?", (project_id, about["name"])).fetchone():
                raise SkillRefused("skills.name_taken", name=about["name"])
            if conn.execute("SELECT COUNT(*) FROM skills WHERE project_id = ?", (project_id,)).fetchone()[0] >= MAX_SKILLS:
                raise SkillRefused("skills.full", count=MAX_SKILLS)
            conn.execute(
                "INSERT INTO skills (skill_id, project_id, name, description, hash, source_json, added_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (skill_id, project_id, about["name"], about["description"], about["hash"], self.storage.dumps(source), now, now),
            )
            conn.executemany(
                "INSERT OR IGNORE INTO skill_uses (project_id, skill_id, agent_id) VALUES (?, ?, ?)",
                [(project_id, skill_id, agent_id) for agent_id in agents],
            )
        return self.project_skill(project_id, skill_id)

    def replace_skill(self, project_id: str, skill_id: str, files: Files, source: dict[str, Any]) -> dict[str, Any]:
        """Another version of the same skill. It keeps the name it was added under, and its ticks."""
        self.project_skill(project_id, skill_id)
        about = describe(files, place_name(source))
        self._store_skill(files)
        with self.storage.transaction() as conn:
            conn.execute(
                "UPDATE skills SET description = ?, hash = ?, source_json = ?, updated_at = ? WHERE skill_id = ?",
                (about["description"], about["hash"], self.storage.dumps(source), utc_now_iso(), skill_id),
            )
        self.drop_unused_skill_files()
        return self.project_skill(project_id, skill_id)

    def tick_skill(self, project_id: str, skill_id: str, agent_id: str, on: bool) -> dict[str, Any]:
        self.project_skill(project_id, skill_id)
        with self.storage.transaction() as conn:
            if on:
                conn.execute(
                    "INSERT OR IGNORE INTO skill_uses (project_id, skill_id, agent_id) VALUES (?, ?, ?)", (project_id, skill_id, agent_id),
                )
            else:
                conn.execute("DELETE FROM skill_uses WHERE skill_id = ? AND agent_id = ?", (skill_id, agent_id))
        return self.project_skill(project_id, skill_id)

    def remove_skill(self, project_id: str, skill_id: str) -> None:
        self.project_skill(project_id, skill_id)
        with self.storage.transaction() as conn:
            conn.execute("DELETE FROM skill_uses WHERE skill_id = ?", (skill_id,))
            conn.execute("DELETE FROM skills WHERE skill_id = ?", (skill_id,))
        self.drop_unused_skill_files()

    # ---- the agents' side --------------------------------------------------------------------------------------

    @staticmethod
    def _skills_for_in_tx(conn: Connection, agent_id: str, project_ids: Iterable[str]) -> list[dict[str, str]]:
        """Name and hash of what an agent gets. Two projects of one planner may each have a skill of the same name."""
        found: dict[str, str] = {}
        for project_id in project_ids:
            for row in conn.execute(
                "SELECT s.name, s.hash FROM skills s JOIN skill_uses u ON u.skill_id = s.skill_id"
                " WHERE s.project_id = ? AND u.agent_id = ? ORDER BY s.name", (project_id, agent_id),
            ):
                name, number = row["name"], 2
                while found.get(name, row["hash"]) != row["hash"]:
                    name, number = f"{row['name']}-{number}", number + 1
                found[name] = row["hash"]
        return [{"name": name, "hash": digest} for name, digest in found.items()]

    def skill_for_node(self, digest: str, node_id: str | None) -> bytes | None:
        """A bundle for a Worker. `node_id`: the paired computer that asks, which gets only what one of its agents uses."""
        if not _HASH.fullmatch(digest):
            return None
        users = {row["agent_id"] for row in self.storage.query_all(
            "SELECT DISTINCT u.agent_id FROM skill_uses u JOIN skills s ON s.skill_id = u.skill_id WHERE s.hash = ?", (digest,),
        )}
        if node_id is not None:
            row = self.storage.query_one("SELECT registration_json FROM worker_nodes WHERE node_id = ?", (node_id,))
            users &= {ex["agent_id"] for ex in self.storage.loads(row["registration_json"], {}).get("executors", [])} if row else set()
        try:
            return (self._skills_dir / f"{digest}.json").read_bytes() if users else None
        except OSError:
            return None
