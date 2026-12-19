"""Cross-platform Git Smart HTTP gateway, integration merger, and isolated Worktree manager."""

from ma_git.git_http_gateway import (
    GitHttpGateway,
    RefPolicyError,
    check_worker_ref_policy,
    extract_receive_pack_refs,
    find_git_http_backend,
    init_bare_repo,
)
from ma_git.integration_merger import MergeOutcome, accept_and_merge_branch
from ma_git.worktree_manager import HygieneResult, WorktreeManager

__all__ = [
    "GitHttpGateway",
    "HygieneResult",
    "MergeOutcome",
    "RefPolicyError",
    "WorktreeManager",
    "accept_and_merge_branch",
    "check_worker_ref_policy",
    "extract_receive_pack_refs",
    "find_git_http_backend",
    "init_bare_repo",
]
