"""Local MCP callback server (`ma-worker-callback`): lets an interactive executor submit its structured summary."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer

from ma_core.config import WorkerConfig, default_local_root, utc_now_iso
from ma_worker.adapters.base import permission_request

VALID_EXECUTOR_STATUSES = ("SUCCESS", "FAILED_EXECUTOR", "BLOCKED_NEEDS_DECISION")


def validate_summary_path(output_summary_path: str | Path, artifacts_root: Path) -> Path:
    """Resolve and verify that output_summary_path stays inside artifacts_root as executor-summary.json."""
    root_resolved = artifacts_root.resolve()
    target = Path(output_summary_path).resolve()
    if not target.is_relative_to(root_resolved):
        raise ValueError(
            f"output_summary_path {target} must reside within artifacts directory {root_resolved}"
        )
    if target.name != "executor-summary.json":
        raise ValueError("output_summary_path must target 'executor-summary.json'")
    return target


def write_executor_summary(
    *,
    output_summary_path: str | Path,
    artifacts_root: Path,
    executor_status: str,
    summary: str,
    review_findings: list[dict[str, Any]] | None = None,
    blockers: list[str] | None = None,
    produced_artifacts: list[dict[str, Any]] | None = None,
    notes_for_orchestrator: str = "",
    details: str = "",
    needs_permission: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Validate and atomically write the structured executor summary JSON the Worker reads after a run."""
    if executor_status not in VALID_EXECUTOR_STATUSES:
        raise ValueError(f"executor_status must be one of {VALID_EXECUTOR_STATUSES}, got {executor_status!r}")
    asked = permission_request({"needs_permission": needs_permission, "summary": summary})
    if needs_permission and (asked is None or executor_status != "BLOCKED_NEEDS_DECISION"):
        raise ValueError(
            "needs_permission names the level edit, edit_net or full and a reason, with executor_status "
            "BLOCKED_NEEDS_DECISION"
        )

    target = validate_summary_path(output_summary_path, artifacts_root)
    target.parent.mkdir(parents=True, exist_ok=True)

    normalized_artifacts: list[dict[str, Any]] = []
    for item in produced_artifacts or []:
        if not isinstance(item, dict):
            continue
        filename = str(item.get("filename", "")).strip()
        if not filename or Path(filename).name != filename:
            raise ValueError(f"Artifact filename must be a bare filename within artifact_dir, got {filename!r}")
        normalized_artifacts.append(
            {
                "kind": str(item.get("kind", "note")),
                "filename": filename,
                "description": str(item.get("description", ""))[:400],
            }
        )

    payload = {
        "executor_status": executor_status,
        "summary": str(summary)[:1500],
        "review_findings": list(review_findings or []),
        "blockers": [str(b)[:400] for b in (blockers or [])],
        "produced_artifacts": normalized_artifacts,
        "notes_for_orchestrator": str(notes_for_orchestrator or "")[:1500],
        "submitted_at": utc_now_iso(),
        **({"details": str(details)[:20_000]} if details else {}),
        **({"needs_permission": asked} if asked else {}),
    }
    encoded = json.dumps(payload, ensure_ascii=False, indent=2)
    tmp_path = target.with_suffix(".tmp")
    tmp_path.write_text(encoded, encoding="utf-8")
    tmp_path.replace(target)

    return {
        "ok": True,
        "output_summary_path": str(target),
        "executor_status": executor_status,
        "bytes": len(encoded.encode("utf-8")),
    }


def create_callback_mcp_server(artifacts_root: Path | None = None) -> MCPServer:
    """Construct the `ma-worker-callback` MCP server exposing `submit_executor_summary`."""
    resolved_root = (
        artifacts_root
        or Path(os.environ.get("MA_ARTIFACTS_DIR") or (default_local_root() / "artifacts"))
    ).resolve()
    mcp = MCPServer("ma-worker-callback")

    @mcp.tool(
        description=(
            "Submit the structured ExecutorOutputSummary JSON to the task's output_summary_path "
            "inside artifacts_dir so Local Worker Daemon can verify and report the result."
        )
    )
    def submit_executor_summary(
        output_summary_path: str,
        executor_status: str,
        summary: str,
        review_findings: list[dict[str, Any]] | None = None,
        blockers: list[str] | None = None,
        produced_artifacts: list[dict[str, Any]] | None = None,
        notes_for_orchestrator: str = "",
        details: str = "",
        needs_permission: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        return write_executor_summary(
            output_summary_path=output_summary_path,
            artifacts_root=resolved_root,
            executor_status=executor_status,
            summary=summary,
            review_findings=review_findings,
            blockers=blockers,
            produced_artifacts=produced_artifacts,
            notes_for_orchestrator=notes_for_orchestrator,
            details=details,
            needs_permission=needs_permission,
        )

    return mcp


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the local callback MCP server for interactive executors")
    parser.add_argument("--config", type=Path, default=None, help="Optional WorkerConfig (.toml/.json)")
    parser.add_argument("--artifacts-dir", type=Path, default=None, help="Override artifacts root directory")
    parser.add_argument("--transport", default="stdio", choices=["stdio", "streamable-http", "sse"])
    args = parser.parse_args(argv)

    artifacts_root: Path | None = args.artifacts_dir
    if artifacts_root is None and args.config is not None:
        artifacts_root = WorkerConfig.from_file(args.config).artifacts_dir

    mcp = create_callback_mcp_server(artifacts_root=artifacts_root)
    mcp.run(transport=args.transport)
    return 0


if __name__ == "__main__":
    sys.exit(main())
