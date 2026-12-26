"""`POST /api/live/projects/{id}/search` (F87): conversations, what was said in them, and files by name. Operator only.

The words travel in the body, so that no access log has them. A plain `def`: it runs on a thread, off the event loop.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from ma_broker.scheduler import BrokerScheduler
from ma_broker.scheduling.search import search_terms
from ma_core.config import BrokerConfig
from ma_git.repo_files import RepoFileError, branch_head, list_files

FILE_HITS = 12


class SearchRequest(BaseModel):
    text: str


def find_files(repo: Path, branch: str, text: str) -> list[str]:
    """Paths that hold every word: those whose name does come first, and of these the ones that begin with it."""
    terms = [term.lower() for term in search_terms(text)]
    commit = branch_head(repo, branch) if terms and repo.is_dir() else None
    if commit is None:
        return []
    found = []
    try:
        for path in list_files(repo, commit):
            low = path.lower()
            if all(term in low for term in terms):
                name = low.rsplit("/", 1)[-1]
                found.append((not all(term in name for term in terms), not name.startswith(terms[0]), len(path), path))
    except RepoFileError:
        return []
    return [path for *_, path in sorted(found)[:FILE_HITS]]


def register_live_search_routes(app: FastAPI, *, cfg: BrokerConfig, sched: BrokerScheduler) -> None:
    @app.post("/api/live/projects/{project_id}/search")
    def live_search(project_id: str, body: SearchRequest) -> dict[str, Any]:
        project = sched.get_project(project_id)
        if not project:
            raise HTTPException(status_code=404, detail="Project not found")
        branch = str(project["config"]["git"].get("integration_branch", "agent/integration"))
        return {**sched.search_conversations(project_id, body.text),
                "files": find_files(cfg.bare_repos_dir / f"{project_id}.git", branch, body.text)}
