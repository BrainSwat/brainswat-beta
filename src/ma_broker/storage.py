"""SQLite WAL transactional state storage for projects, runs, tasks, leases, events, and artifacts."""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from ma_core.config import utc_now_iso
from ma_core.permission_levels import DEFAULT_CEILING


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS projects (
    project_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    config_json TEXT NOT NULL,
    circuit_state TEXT NOT NULL DEFAULT 'CLOSED',
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    integration_commit TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS topology_policies (
    project_id TEXT PRIMARY KEY,
    policy_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(project_id) REFERENCES projects(project_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS brains (
    brain_id TEXT PRIMARY KEY,
    name TEXT,
    token_hash TEXT NOT NULL,
    project_ids_json TEXT NOT NULL,
    allow_self_edit INTEGER NOT NULL DEFAULT 0,
    allow_self_approve INTEGER NOT NULL DEFAULT 0,
    allow_effort_choice INTEGER NOT NULL DEFAULT 0,
    self_approve_after_review INTEGER NOT NULL DEFAULT 0,
    created_at TEXT,
    revoked_at TEXT,
    last_seen_at REAL,
    managed INTEGER NOT NULL DEFAULT 0,
    managed_workdir TEXT,
    driver_state TEXT,
    driver_detail TEXT,
    driver_detail_i18n TEXT,
    session_id TEXT,
    short_id TEXT,
    driver_updated_at TEXT,
    managed_node_id TEXT,
    driver_diag_id TEXT,
    turn_executor TEXT,
    lease_holder TEXT,
    lease_expires_at REAL,
    turn_failures INTEGER NOT NULL DEFAULT 0,
    turn_seq INTEGER NOT NULL DEFAULT 0,
    turn_wake INTEGER NOT NULL DEFAULT 0,
    turn_finished_at REAL,
    last_await_at REAL,
    last_await_seq INTEGER,
    last_wake_at REAL,
    stalled_since REAL,
    stall_woken_at REAL,
    quota_detail TEXT,
    quota_resume_at REAL,
    turn_conversation_id TEXT,
    instructions_hash TEXT,
    turn_instructions_hash TEXT,
    context_tokens INTEGER
);

CREATE TABLE IF NOT EXISTS brain_messages (
    message_id TEXT PRIMARY KEY NOT NULL,
    brain_id TEXT NOT NULL REFERENCES brains(brain_id),
    project_id TEXT NOT NULL,
    run_id TEXT,
    direction TEXT NOT NULL CHECK (direction IN ('to_brain', 'from_brain')),
    text TEXT NOT NULL CHECK (text <> '' AND length(text) <= 4000),
    in_reply_to TEXT,
    created_at TEXT NOT NULL,
    notify_only INTEGER NOT NULL DEFAULT 0,
    read_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_brain_messages_brain_created ON brain_messages (brain_id, created_at);

-- F54: an operator's conversation with one Brain about one project. Its state is derived from its runs.
CREATE TABLE IF NOT EXISTS conversations (
    conversation_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    brain_id TEXT NOT NULL REFERENCES brains(brain_id),
    title TEXT NOT NULL CHECK (title <> '' AND length(title) <= 200),
    autonomy TEXT NOT NULL DEFAULT 'semi' CHECK (autonomy IN ('suggest', 'semi', 'full')),
    session_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    archived_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_conversations_project ON conversations (project_id, updated_at);

CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    title TEXT NOT NULL,
    goal TEXT NOT NULL,
    base_branch TEXT NOT NULL,
    base_commit TEXT NOT NULL,
    status TEXT NOT NULL,
    auto_merge_low_risk INTEGER NOT NULL DEFAULT 0,
    autonomy TEXT NOT NULL DEFAULT 'semi' CHECK (autonomy IN ('suggest', 'semi', 'full')),
    total_attempts INTEGER NOT NULL DEFAULT 0,
    attempt_budget_baseline INTEGER NOT NULL DEFAULT 0,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    paused_reason TEXT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    owner_brain_id TEXT,
    budget_started_at TEXT,
    plan_turn TEXT,
    FOREIGN KEY(project_id) REFERENCES projects(project_id) ON DELETE CASCADE
);

-- A deleted project's ID is never given to another project: Workers keep mirrors and worktrees keyed by it.
CREATE TABLE IF NOT EXISTS deleted_projects (
    project_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    deleted_at TEXT NOT NULL
);

-- One-time data upgrades that cannot be told from the rows themselves (F61: the canvas backfill).
CREATE TABLE IF NOT EXISTS broker_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- F60: where a project's code came from when it was imported from a directory on a Worker node. Landing 2
-- exports the integration branch back there; routes that work on the Broker host's own copy refuse these projects.
CREATE TABLE IF NOT EXISTS project_node_sources (
    project_id TEXT PRIMARY KEY REFERENCES projects(project_id) ON DELETE CASCADE,
    node_id TEXT NOT NULL,
    path TEXT NOT NULL,
    is_git INTEGER NOT NULL,
    "commit" TEXT NOT NULL,
    imported_at TEXT NOT NULL
);

-- Where each project's code came from: one row, written in the transaction that imports the code (and once, by
-- `backfill_project_sources`, for projects imported before this table existed). Delivery, landing, the one-step
-- sync and export read the source from here, never from a Studio card. kind: 'upstream' (the address is
-- config.upstream), 'local_dir' (`path` on the Broker's machine; `is_git`; for a plain directory `commit` is what
-- the directory last held: the import, then each write-back), 'node_dir' (the details are in
-- project_node_sources) or 'push' (pushed through the Git gateway: nowhere to deliver to).
CREATE TABLE IF NOT EXISTS project_sources (
    project_id TEXT PRIMARY KEY REFERENCES projects(project_id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('upstream', 'local_dir', 'node_dir', 'push')),
    path TEXT,
    is_git INTEGER,
    "commit" TEXT,
    recorded_at TEXT NOT NULL
);

-- The places the code of a several-source project comes from, each in its own top-level folder of the project's
-- repository; a one-source project has no row here. `folder_key`: the name as Windows and macOS compare it.
-- `taken_commit`: the source's own commit last brought in; for a plain folder, the commit it last held.
-- `delivered_commit`: what was last delivered there. `github_pr_json`: that source's pull-request settings, a token
-- by reference only. A removed source keeps its row (`removed_at`).
CREATE TABLE IF NOT EXISTS project_source_items (
    source_id TEXT PRIMARY KEY CHECK (source_id <> 'main'),
    project_id TEXT NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
    folder TEXT NOT NULL CHECK (length(folder) BETWEEN 1 AND 24 AND instr(folder, '/') = 0),
    folder_key TEXT NOT NULL,
    position INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('git_dir', 'git_url', 'folder')),
    path TEXT,
    url TEXT,
    branch TEXT,
    taken_commit TEXT NOT NULL,
    delivered_commit TEXT,
    target TEXT NOT NULL DEFAULT 'auto' CHECK (target IN ('auto', 'pull_request', 'branch')),
    github_pr_json TEXT,
    recorded_at TEXT NOT NULL,
    removed_at TEXT,
    UNIQUE (project_id, source_id),
    CHECK ((path IS NULL) = (kind = 'git_url') AND (url IS NULL) = (kind <> 'git_url')
           AND (branch IS NULL) = (kind = 'folder')),
    CHECK (kind <> 'folder' OR (target = 'auto' AND github_pr_json IS NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_source_items_folder ON project_source_items (project_id, folder_key)
    WHERE removed_at IS NULL;

-- One delivery of a several-source project to all its places, and what it did at each. PARTIAL stays open until the
-- rest is delivered or the operator cancels it; every step that works by itself has a deadline (invariant 7).
CREATE TABLE IF NOT EXISTS project_deliveries (
    delivery_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
    run_id TEXT,
    integration_commit TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('PREPARING', 'CHECKING', 'PUBLISHING', 'PARTIAL', 'DELIVERED', 'FAILED',
                                           'CANCELLED')),
    diag_id TEXT,
    deadline_ts REAL,
    result_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    finished_at TEXT,
    UNIQUE (project_id, delivery_id),
    CHECK (status NOT IN ('PREPARING', 'CHECKING', 'PUBLISHING') OR deadline_ts IS NOT NULL),
    CHECK ((finished_at IS NULL) = (status IN ('PREPARING', 'CHECKING', 'PUBLISHING', 'PARTIAL')))
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_deliveries_open ON project_deliveries (project_id)
    WHERE status IN ('PREPARING', 'CHECKING', 'PUBLISHING', 'PARTIAL');

CREATE TABLE IF NOT EXISTS project_delivery_items (
    delivery_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    "commit" TEXT,
    base_commit TEXT,
    head_branch TEXT,
    state TEXT NOT NULL DEFAULT 'PENDING' CHECK (state IN ('PENDING', 'PUSHED', 'DONE', 'UNCHANGED', 'FAILED')),
    pr_number INTEGER,
    pr_url TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    PRIMARY KEY (delivery_id, source_id),
    FOREIGN KEY (project_id, delivery_id) REFERENCES project_deliveries (project_id, delivery_id) ON DELETE CASCADE,
    FOREIGN KEY (project_id, source_id) REFERENCES project_source_items (project_id, source_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS run_pull_requests (
    run_id TEXT PRIMARY KEY REFERENCES runs(run_id) ON DELETE CASCADE,
    project_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('PENDING', 'PUBLISHING', 'OPENED', 'FAILED')),
    "commit" TEXT NOT NULL,
    head_branch TEXT NOT NULL,
    base_branch TEXT NOT NULL,
    pr_number INTEGER,
    pr_url TEXT,
    outcome TEXT,
    error TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    requested_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS milestone_reports (
    report_id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    brain_id TEXT NOT NULL,
    title TEXT NOT NULL,
    summary_md TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_milestone_reports_run ON milestone_reports (run_id, report_id);

CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    title TEXT NOT NULL,
    task_type TEXT NOT NULL,
    priority INTEGER NOT NULL DEFAULT 50,
    target_agent TEXT NOT NULL,
    dispatcher TEXT,
    routing_rationale TEXT,
    spec_json TEXT NOT NULL,
    status TEXT NOT NULL,
    attempt_no INTEGER NOT NULL DEFAULT 1,
    max_retries INTEGER NOT NULL DEFAULT 3,
    environment_retries INTEGER NOT NULL DEFAULT 0,
    conflict_retries INTEGER NOT NULL DEFAULT 0,
    not_before REAL,
    base_commit TEXT,
    current_lease_id TEXT,
    retry_context_json TEXT,
    restart_attempt INTEGER,
    dag_approval_required INTEGER NOT NULL DEFAULT 0,
    plan_role TEXT NOT NULL DEFAULT 'none' CHECK (plan_role IN ('none', 'planned', 'added')),
    needs_operator INTEGER NOT NULL DEFAULT 0,
    escalation_reasons_json TEXT NOT NULL DEFAULT '[]',
    merge_commit TEXT,
    permission_granted TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(project_id) REFERENCES projects(project_id) ON DELETE CASCADE,
    FOREIGN KEY(run_id) REFERENCES runs(run_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_tasks_project ON tasks (project_id, status);
CREATE INDEX IF NOT EXISTS idx_tasks_run ON tasks (run_id);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks (status);

-- What the operator said to the agent at work on a task, until its next attempt takes it (docs/14 §9).
CREATE TABLE IF NOT EXISTS task_notes (
    note_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    text TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY(task_id) REFERENCES tasks(task_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_task_notes_task ON task_notes(task_id);

-- Permission levels (ma_core/permission_levels.py). The level a task asks for is in its spec;
-- `tasks.permission_granted` is the highest one the operator allowed for that task alone.
-- `accepted_json`: per level, the limits the agent cannot hold on its machine and the operator accepted once
-- ({"edit": ["network"]}). `ceiling` was the agent's in every project: read once, for `agent_project_permissions`.
CREATE TABLE IF NOT EXISTS agent_permissions (
    agent_id TEXT PRIMARY KEY,
    ceiling TEXT NOT NULL DEFAULT 'edit_net' CHECK (ceiling IN ('read', 'edit', 'edit_net', 'full')),
    accepted_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL
);

-- The highest level tasks of an agent run at in a project without asking. No row: the default, so that a new project
-- never starts with what another one allows.
CREATE TABLE IF NOT EXISTS agent_project_permissions (
    agent_id TEXT NOT NULL,
    project_id TEXT NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
    ceiling TEXT NOT NULL CHECK (ceiling IN ('read', 'edit', 'edit_net', 'full')),
    updated_at TEXT NOT NULL,
    PRIMARY KEY(agent_id, project_id)
);

CREATE TABLE IF NOT EXISTS task_deps (
    task_id TEXT NOT NULL,
    depends_on_task_id TEXT NOT NULL,
    PRIMARY KEY(task_id, depends_on_task_id),
    FOREIGN KEY(task_id) REFERENCES tasks(task_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS attempts (
    attempt_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    attempt_no INTEGER NOT NULL,
    agent_id TEXT NOT NULL,
    lease_id TEXT NOT NULL,
    status TEXT NOT NULL,
    report_json TEXT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    model_choice_json TEXT,
    permission_json TEXT,
    FOREIGN KEY(task_id) REFERENCES tasks(task_id) ON DELETE CASCADE
);

-- The page asks for the last attempt of every task: without this each task reads the whole table.
CREATE INDEX IF NOT EXISTS idx_attempts_task ON attempts (task_id, attempt_no);
CREATE INDEX IF NOT EXISTS attempts_by_task_cancellation ON attempts (task_id, attempt_no)
WHERE status = 'CANCELLED' AND report_json IS NULL;

CREATE TABLE IF NOT EXISTS leases (
    lease_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    attempt_no INTEGER NOT NULL,
    agent_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    status TEXT NOT NULL,
    worktree_branch TEXT,
    expires_at REAL NOT NULL,
    last_heartbeat_at REAL NOT NULL,
    stage TEXT,
    progress_json TEXT,
    outside_attempt_budget INTEGER NOT NULL DEFAULT 0,
    branch_deleted_at TEXT,
    FOREIGN KEY(task_id) REFERENCES tasks(task_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_leases_task ON leases (task_id);

CREATE TABLE IF NOT EXISTS worker_nodes (
    node_id TEXT PRIMARY KEY,
    registration_json TEXT NOT NULL,
    last_seen_at REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'ONLINE'
);

CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT UNIQUE NOT NULL,
    project_id TEXT NOT NULL,
    run_id TEXT,
    task_id TEXT,
    event_type TEXT NOT NULL,
    severity TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    event_json TEXT NOT NULL
);

-- Installed on startup for both new and existing databases.
CREATE TABLE IF NOT EXISTS attempt_progress (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    attempt_no INTEGER NOT NULL,
    occurred_at TEXT NOT NULL,
    event_json TEXT NOT NULL,
    FOREIGN KEY(task_id) REFERENCES tasks(task_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS attempt_progress_by_attempt ON attempt_progress (task_id, attempt_no, seq);
CREATE INDEX IF NOT EXISTS attempt_progress_by_task_time ON attempt_progress (task_id, occurred_at, seq);
CREATE INDEX IF NOT EXISTS events_by_task_time ON events (task_id, occurred_at, seq);
CREATE INDEX IF NOT EXISTS attempt_progress_by_project ON attempt_progress (project_id, seq);
CREATE INDEX IF NOT EXISTS events_by_project ON events (project_id, seq);
-- F54: a conversation's feed and last activity read its runs' events.
CREATE INDEX IF NOT EXISTS events_by_run ON events (run_id, seq);

CREATE VIEW IF NOT EXISTS event_stream AS
    SELECT seq, project_id, task_id, occurred_at, event_json FROM events
    UNION ALL
    SELECT seq, project_id, task_id, occurred_at, event_json FROM attempt_progress;

CREATE TABLE IF NOT EXISTS artifacts (
    artifact_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    attempt_no INTEGER NOT NULL,
    kind TEXT NOT NULL,
    filename TEXT NOT NULL,
    storage_path TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS idempotency_keys (
    idempotency_key TEXT PRIMARY KEY,
    endpoint TEXT NOT NULL,
    response_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pairing_tokens (
    token_hash TEXT PRIMARY KEY,
    label TEXT,
    suggested_node_id TEXT,
    network_hint TEXT,
    created_at TEXT NOT NULL,
    expires_at REAL NOT NULL,
    used_at TEXT,
    used_by_node_id TEXT,
    fixed_node INTEGER NOT NULL DEFAULT 0  -- the node is `suggested_node_id`, whatever the computer that pairs says
);

-- Computers that joined over Tailscale (`scheduling/tailnet.py`): the same BrainSwat on the same device keeps its node ID,
-- another one never takes it over. `joined_at` is empty until it has paired.
CREATE TABLE IF NOT EXISTS tailnet_nodes (
    node_id TEXT PRIMARY KEY,
    instance_id TEXT NOT NULL,
    stable_id TEXT NOT NULL,
    name TEXT NOT NULL,
    joined_at TEXT,
    UNIQUE (instance_id, stable_id)
);

-- Phones that may open the workbench over Tailscale (`scheduling/phones.py`): the hash of what each one holds, and the
-- Tailscale device it was given to.
CREATE TABLE IF NOT EXISTS phones (
    credential_hash TEXT PRIMARY KEY,
    stable_id TEXT NOT NULL,
    name TEXT NOT NULL,
    added_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS node_credentials (
    node_id TEXT PRIMARY KEY,
    worker_token TEXT NOT NULL,
    hmac_secret TEXT NOT NULL,
    issued_at TEXT NOT NULL,
    revoked_at TEXT
);

CREATE TABLE IF NOT EXISTS node_executor_configs (
    node_id TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    config_json TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL,
    account_label TEXT,
    PRIMARY KEY (node_id, agent_id)
);

-- Kept separately so locally configured executors have the same durable recovery state.
CREATE TABLE IF NOT EXISTS executor_recovery (
    node_id TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    paused_at TEXT,
    paused_reason TEXT,
    PRIMARY KEY (node_id, agent_id)
);

-- Operator decisions about a node that outlive its registration rows (F05/F07): whether its executor list is
-- managed from the Broker (so an empty list means "none", not "use local config") and whether it is retired.
CREATE TABLE IF NOT EXISTS node_admin (
    node_id TEXT PRIMARY KEY,
    executors_managed INTEGER NOT NULL DEFAULT 0,
    retired_at TEXT,
    retired_reason TEXT
);

CREATE TABLE IF NOT EXISTS merge_checks (
    check_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    attempt_no INTEGER NOT NULL,
    status TEXT NOT NULL,
    node_id TEXT,
    diag_id TEXT,
    task_branch TEXT NOT NULL,
    stage_branch TEXT,
    base_commit TEXT,
    candidate_commit TEXT,
    merge_strategy TEXT,
    review_summary TEXT,
    actor_id TEXT,
    deadline_ts REAL,
    rebuilds INTEGER NOT NULL DEFAULT 0,
    result_json TEXT,
    created_at TEXT NOT NULL,
    finished_at TEXT
);

-- B100 ②: the closing check of a run (full verification of the integration head once every task finished).
CREATE TABLE IF NOT EXISTS run_checks (
    check_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    status TEXT NOT NULL,
    node_id TEXT,
    diag_id TEXT,
    commit_sha TEXT NOT NULL,
    deadline_ts REAL,
    result_json TEXT,
    counts_toward_bound INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    finished_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_run_checks_run ON run_checks(run_id, created_at);
CREATE INDEX IF NOT EXISTS idx_run_checks_diag ON run_checks(diag_id);

-- B136: each "Sync" that had to merge the project's baseline (its source's newest commit) into the integration
-- branch. status: MERGED (merged; `verified` says whether post-merge verification ran), VERIFYING (the merge result
-- is being verified on a Worker, `diag_id`, bounded by `deadline_ts`), FAILED / ERROR (verification failed or could
-- not run: the integration branch did not move), CONFLICT (nothing moved; `task_id` once a conflict-resolution task
-- was dispatched for it), RESOLVED (the integration branch has contained the commit since),
-- SUPERSEDED (several sources: a later sync, or an undo at the source, left nothing of the conflict). `pin_branch` keeps the
-- commit reachable for that task; `folder_json` names the plain folder a snapshot came from.
CREATE TABLE IF NOT EXISTS baseline_syncs (
    sync_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    label TEXT NOT NULL,
    baseline_commit TEXT NOT NULL,
    pin_branch TEXT NOT NULL,
    status TEXT NOT NULL,
    verified INTEGER NOT NULL DEFAULT 0,
    base_commit TEXT,
    candidate_commit TEXT,
    stage_branch TEXT,
    node_id TEXT,
    diag_id TEXT,
    deadline_ts REAL,
    task_id TEXT,
    folder_json TEXT,
    result_json TEXT,
    created_at TEXT NOT NULL,
    finished_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_baseline_syncs_project ON baseline_syncs(project_id, created_at);
CREATE INDEX IF NOT EXISTS idx_baseline_syncs_diag ON baseline_syncs(diag_id);

-- F85: taking an accepted task's change out of the integration branch (UNDO) and putting it back (RESTORE). `target_commit`
-- is the commit that is reverted, `commit` the one that does it. READY: made and allowed, the branch moves next, so that
-- a crash in between is finished afterwards. `helper_task_id`: the task that takes it out by hand after a conflict.
CREATE TABLE IF NOT EXISTS task_undos (
    undo_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    attempt_no INTEGER NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('UNDO', 'RESTORE')),
    status TEXT NOT NULL CHECK (status IN ('VERIFYING', 'READY', 'DONE', 'CONFLICT', 'FAILED', 'ERROR')),
    target_commit TEXT NOT NULL,
    base_commit TEXT,
    "commit" TEXT,
    stage_branch TEXT,
    node_id TEXT,
    diag_id TEXT,
    deadline_ts REAL,
    rebuilds INTEGER NOT NULL DEFAULT 0,
    unchecked INTEGER NOT NULL DEFAULT 0,
    verified INTEGER NOT NULL DEFAULT 0,
    helper_task_id TEXT,
    result_json TEXT,
    created_at TEXT NOT NULL,
    finished_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_task_undos_project ON task_undos(project_id, status);
CREATE INDEX IF NOT EXISTS idx_task_undos_task ON task_undos(task_id);

CREATE TABLE IF NOT EXISTS node_diagnostics (
    diag_id TEXT PRIMARY KEY,
    node_id TEXT NOT NULL,
    agent_id TEXT,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    payload_json TEXT,
    result_json TEXT,
    created_at TEXT NOT NULL,
    finished_at TEXT
);
-- Every managed Brain turn leaves a row here for good; each Worker's poll wants the open ones, the node list the newest.
CREATE INDEX IF NOT EXISTS idx_node_diagnostics_open ON node_diagnostics (node_id, created_at)
    WHERE status IN ('PENDING', 'RUNNING');
CREATE INDEX IF NOT EXISTS idx_node_diagnostics_node ON node_diagnostics (node_id, created_at);
CREATE INDEX IF NOT EXISTS idx_node_diagnostics_kind ON node_diagnostics (kind, node_id, created_at);

-- Each Worker asks for work every 2 seconds, and only the open leases matter to it.
CREATE INDEX IF NOT EXISTS leases_active ON leases (status) WHERE status = 'ACTIVE';

-- F49: timer rules. The operator's goal, opened as a new conversation and run at each slot of the schedule
-- (`scheduling/timer_rules.py`). `last_slot` is the newest scheduled slot handled; `floor_at` is when the rule was
-- created, enabled or rescheduled: slots before it are never fired.
CREATE TABLE IF NOT EXISTS timer_rules (
    rule_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
    name TEXT NOT NULL CHECK (name <> '' AND length(name) <= 80),
    schedule_json TEXT NOT NULL,
    goal TEXT NOT NULL CHECK (goal <> ''),
    autonomy TEXT NOT NULL DEFAULT 'suggest' CHECK (autonomy IN ('suggest', 'semi', 'full')),
    failure_limit INTEGER NOT NULL DEFAULT 3 CHECK (failure_limit >= 1),
    enabled INTEGER NOT NULL DEFAULT 1,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    disabled_reason TEXT,
    floor_at TEXT NOT NULL,
    last_slot TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_timer_rules_project ON timer_rules (project_id);

-- F49: one row per slot a rule fired for (a scheduled slot, or `manual:<time>` for "run now"); the unique key is
-- what makes a rule fire at most once per slot. `run_result` is set once, when the run it opened has finished.
CREATE TABLE IF NOT EXISTS timer_rule_fires (
    fire_id TEXT PRIMARY KEY,
    rule_id TEXT NOT NULL REFERENCES timer_rules(rule_id) ON DELETE CASCADE,
    project_id TEXT NOT NULL,
    slot TEXT NOT NULL,
    trigger TEXT NOT NULL CHECK (trigger IN ('schedule', 'manual')),
    fired_at TEXT NOT NULL,
    outcome TEXT NOT NULL,
    reason TEXT,
    sync_json TEXT,
    conversation_id TEXT,
    run_id TEXT,
    run_result TEXT,
    run_result_at TEXT,
    dismissed_at TEXT,
    UNIQUE (rule_id, slot)
);

CREATE INDEX IF NOT EXISTS idx_timer_rule_fires_rule ON timer_rule_fires (rule_id, fired_at);

-- Env lock: one row per `exec_on_env` call that holds (HELD) or waits for (WAITING) an Env, in a reader-writer
-- lock per Env (shared or exclusive). `seq` orders the queue. Every row is leased (`expires_at`, refreshed by the
-- caller's polls and heartbeats) and belongs to an ACTIVE task lease; expired rows are reclaimed.
-- F76: what should outlast a session. `service`: the operator's preferences, for every project (no project_id; only
-- the operator writes them). `project`: the rules and lessons of one project, by the operator or one of its Brains
-- (`author`: 'operator' or a brain_id). `suggestion`: a Brain thinks its note holds everywhere ('pending'); the
-- operator moves it up or keeps it in the project ('declined').
CREATE TABLE IF NOT EXISTS memory_notes (
    note_id TEXT PRIMARY KEY,
    scope TEXT NOT NULL CHECK (scope IN ('service', 'project')),
    project_id TEXT,
    text TEXT NOT NULL,
    author TEXT NOT NULL,
    source_conversation_id TEXT,
    suggestion TEXT CHECK (suggestion IN ('pending', 'declined')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_memory_notes_layer ON memory_notes(scope, project_id);

-- F89: a note as it was before the operator deleted or moved it (`before_json`) and what that left (`after_json`, null
-- after a delete), kept for a few minutes so that they can take it back. No Brain reads it. `project_id`: the project it left or went to.
CREATE TABLE IF NOT EXISTS memory_undo (
    note_id TEXT PRIMARY KEY,
    project_id TEXT,
    before_json TEXT NOT NULL,
    after_json TEXT,
    changed_at TEXT NOT NULL
);

-- F90: the skills the operator added to a project. The files are one bundle, `<data-dir>/skills/<hash>.json`.
CREATE TABLE IF NOT EXISTS skills (
    skill_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    name TEXT NOT NULL,
    description TEXT NOT NULL,
    hash TEXT NOT NULL,
    source_json TEXT NOT NULL,
    added_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (project_id, name)
);

-- F90: which agent (a card, by its agent ID) gets which of them.
CREATE TABLE IF NOT EXISTS skill_uses (
    project_id TEXT NOT NULL,
    skill_id TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    PRIMARY KEY (skill_id, agent_id)
);

CREATE TABLE IF NOT EXISTS env_locks (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    hold_id TEXT NOT NULL UNIQUE,
    env_id TEXT NOT NULL,
    mode TEXT NOT NULL CHECK (mode IN ('shared', 'exclusive')),
    state TEXT NOT NULL CHECK (state IN ('WAITING', 'HELD')),
    task_id TEXT NOT NULL,
    lease_id TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    requested_at REAL NOT NULL,
    acquired_at REAL,
    expires_at REAL NOT NULL,
    relay_diag TEXT
);

CREATE INDEX IF NOT EXISTS idx_env_locks_env ON env_locks (env_id, seq);

-- F72: what each managed Brain turn used, as its CLI reported it. `run_id`: the run the turn worked on, if one.
CREATE TABLE IF NOT EXISTS brain_turn_usage (
    diag_id TEXT PRIMARY KEY,
    brain_id TEXT NOT NULL,
    run_id TEXT,
    conversation_id TEXT,
    usage_json TEXT NOT NULL,
    context_tokens INTEGER,
    finished_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_brain_turn_usage_run ON brain_turn_usage (run_id);

-- F84: what the operator added to a message; the content is a file under `attachments/`. Without a `message_id` it was
-- uploaded and not sent yet. `given`: 1 once the conversation's session was told of it, 2 when it was compacted since.
CREATE TABLE IF NOT EXISTS message_files (
    file_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    conversation_id TEXT,
    message_id TEXT,
    name TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('picture', 'file')),
    media_type TEXT NOT NULL,
    size INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    given INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_message_files_conversation ON message_files (conversation_id);
CREATE INDEX IF NOT EXISTS idx_message_files_message ON message_files (message_id);

-- A Brain's instructions (its duties and the canvas topology), compiled by Studio at every canvas publish and keyed
-- by its Agent. The Broker hands them to the Brain's sessions; nothing writes them into a working directory.
CREATE TABLE IF NOT EXISTS brain_instructions (
    agent_id TEXT PRIMARY KEY,
    markdown TEXT NOT NULL,
    prompt_hash TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


class BrokerStorage:
    """Thread-safe SQLite WAL repository."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._conn.executescript(SCHEMA_SQL)
            with self.transaction() as conn:
                conn.execute("BEGIN IMMEDIATE")
                columns = {row["name"] for row in conn.execute("PRAGMA table_info(tasks)")}
                if "environment_retries" not in columns:
                    conn.execute("ALTER TABLE tasks ADD COLUMN environment_retries INTEGER NOT NULL DEFAULT 0")
                if "conflict_retries" not in columns:
                    conn.execute("ALTER TABLE tasks ADD COLUMN conflict_retries INTEGER NOT NULL DEFAULT 0")
                if "not_before" not in columns:
                    conn.execute("ALTER TABLE tasks ADD COLUMN not_before REAL")
                if "retry_context_json" not in columns:
                    conn.execute("ALTER TABLE tasks ADD COLUMN retry_context_json TEXT")
                if "restart_attempt" not in columns:
                    # B163: attempts below this number were given up; a later attempt never continues their branches.
                    conn.execute("ALTER TABLE tasks ADD COLUMN restart_attempt INTEGER")
                if "dispatcher" not in columns:
                    conn.execute("ALTER TABLE tasks ADD COLUMN dispatcher TEXT")
                # Keep the approval requirement if an unapproved task is cancelled or dropped.
                if "dag_approval_required" not in columns:
                    conn.execute("ALTER TABLE tasks ADD COLUMN dag_approval_required INTEGER NOT NULL DEFAULT 0")
                # F57: whether a task is in its run's original plan or was added later (`scheduling/plan_growth.py`).
                if "plan_role" not in columns:
                    conn.execute(
                        "ALTER TABLE tasks ADD COLUMN plan_role TEXT NOT NULL DEFAULT 'none' "
                        "CHECK (plan_role IN ('none', 'planned', 'added'))"
                    )
                    # What a run already had at the upgrade is its plan, whoever dispatched it.
                    conn.execute("UPDATE tasks SET plan_role = 'planned'")
                if "needs_operator" not in columns:
                    conn.execute("ALTER TABLE tasks ADD COLUMN needs_operator INTEGER NOT NULL DEFAULT 0")
                if "escalation_reasons_json" not in columns:
                    conn.execute("ALTER TABLE tasks ADD COLUMN escalation_reasons_json TEXT NOT NULL DEFAULT '[]'")
                # B107 ③: the commit this task's own merge made on the integration branch.
                if "merge_commit" not in columns:
                    conn.execute("ALTER TABLE tasks ADD COLUMN merge_commit TEXT")
                brain_columns = {row["name"] for row in conn.execute("PRAGMA table_info(brains)")}
                for name, definition in (
                    ("managed", "INTEGER NOT NULL DEFAULT 0"),
                    ("managed_workdir", "TEXT"),
                    ("driver_state", "TEXT"),
                    ("driver_detail", "TEXT"),
                    # F39: driver_detail as a message (JSON), rendered in the reader's language; NULL: plain text.
                    ("driver_detail_i18n", "TEXT"),
                    ("session_id", "TEXT"),
                    ("short_id", "TEXT"),
                    ("driver_updated_at", "TEXT"),
                    ("managed_node_id", "TEXT"),
                    ("driver_diag_id", "TEXT"),
                    # F35: event-driven turns for CLIs without a background mode (Codex, AGY).
                    ("turn_executor", "TEXT"),
                    ("lease_holder", "TEXT"),
                    ("lease_expires_at", "REAL"),
                    ("turn_failures", "INTEGER NOT NULL DEFAULT 0"),
                    ("turn_seq", "INTEGER NOT NULL DEFAULT 0"),
                    ("turn_wake", "INTEGER NOT NULL DEFAULT 0"),
                    ("turn_finished_at", "REAL"),
                    # B65: when the Brain last called await_events, and whether it stopped doing so.
                    ("last_await_at", "REAL"),
                    ("last_await_seq", "INTEGER"),
                    ("last_wake_at", "REAL"),
                    ("stalled_since", "REAL"),
                    # B65 step 2: a wake already sent in this stall episode, and a provider limit seen at its end.
                    ("stall_woken_at", "REAL"),
                    ("quota_detail", "TEXT"),
                    ("quota_resume_at", "REAL"),
                    # Managed turns in a row that ended on a used-up provider limit (bounded, invariant 7).
                    ("turn_quota_waits", "INTEGER NOT NULL DEFAULT 0"),
                    # F54: the conversation the running managed turn handles (none: the Brain's other events).
                    ("turn_conversation_id", "TEXT"),
                    # F55: the running managed turn's latest steps, reported by its Worker while it runs.
                    ("turn_steps_json", "TEXT"),
                ):
                    if name not in brain_columns:
                        conn.execute(f"ALTER TABLE brains ADD COLUMN {name} {definition}")
                run_columns = {row["name"] for row in conn.execute("PRAGMA table_info(runs)")}
                if "owner_brain_id" not in run_columns:
                    conn.execute("ALTER TABLE runs ADD COLUMN owner_brain_id TEXT")
                # B58: a resume restarts the run's duration clock.
                if "budget_started_at" not in run_columns:
                    conn.execute("ALTER TABLE runs ADD COLUMN budget_started_at TEXT")
                # F57: the managed Brain turn that first dispatched tasks to the run (NULL: it was in no such turn).
                if "plan_turn" not in run_columns:
                    conn.execute("ALTER TABLE runs ADD COLUMN plan_turn TEXT")
                if "attempt_budget_baseline" not in run_columns:
                    conn.execute("ALTER TABLE runs ADD COLUMN attempt_budget_baseline INTEGER NOT NULL DEFAULT 0")
                if "autonomy" not in run_columns:
                    conn.execute(
                        "ALTER TABLE runs ADD COLUMN autonomy TEXT NOT NULL DEFAULT 'semi' "
                        "CHECK (autonomy IN ('suggest', 'semi', 'full'))"
                    )
                # F54: the conversation a run was started in (none for runs started elsewhere).
                if "conversation_id" not in run_columns:
                    conn.execute("ALTER TABLE runs ADD COLUMN conversation_id TEXT")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_runs_conversation ON runs (conversation_id)")
                # F54: the Brain proposal a run was started from; a proposal starts one run.
                if "started_from_message_id" not in run_columns:
                    conn.execute("ALTER TABLE runs ADD COLUMN started_from_message_id TEXT")
                conn.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS idx_runs_started_from_message ON runs (started_from_message_id) "
                    "WHERE started_from_message_id IS NOT NULL"
                )
                # F54: the agents a conversation's runs may use and their default verification, chosen by the
                # operator on the conversation and copied to each run it starts (NULL: all agents / the project's).
                conversation_columns = {row["name"] for row in conn.execute("PRAGMA table_info(conversations)")}
                for table, existing in (("runs", run_columns), ("conversations", conversation_columns)):
                    for column in ("allowed_agents_json", "verification_json"):
                        if column not in existing:
                            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT")
                # F61: the canvas a conversation or run was created on (NULL: not recorded). Rows from before this
                # are filled once by `backfill_canvas_ids`, from the canvas governing each project at that time.
                for table, existing in (("runs", run_columns), ("conversations", conversation_columns)):
                    if "canvas_id" not in existing:
                        conn.execute(f"ALTER TABLE {table} ADD COLUMN canvas_id TEXT")
                # F49: the timer rule that opened a conversation (NULL: the operator opened it).
                if "rule_id" not in conversation_columns:
                    conn.execute("ALTER TABLE conversations ADD COLUMN rule_id TEXT")
                # F72: how large the context of the conversation's CLI session was at its last request.
                if "context_tokens" not in conversation_columns:
                    conn.execute("ALTER TABLE conversations ADD COLUMN context_tokens INTEGER")
                # Archived rows are hidden from default listings and kept otherwise (F8).
                for table in ("projects", "runs", "tasks"):
                    if "archived_at" not in {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}:
                        conn.execute(f"ALTER TABLE {table} ADD COLUMN archived_at TEXT")
                diag_columns = {row["name"] for row in conn.execute("PRAGMA table_info(node_diagnostics)")}
                if "dispatched_at" not in diag_columns:
                    conn.execute("ALTER TABLE node_diagnostics ADD COLUMN dispatched_at REAL")
                if "dispatch_count" not in diag_columns:
                    conn.execute("ALTER TABLE node_diagnostics ADD COLUMN dispatch_count INTEGER NOT NULL DEFAULT 0")
                    # Jobs left RUNNING by older versions may be stale or side-effecting: fail them, never rerun.
                    conn.execute("UPDATE node_diagnostics SET dispatch_count = 3 WHERE status = 'RUNNING'")
                # B66: operator read state of Brain messages, and notices that need no answer.
                message_columns = {row["name"] for row in conn.execute("PRAGMA table_info(brain_messages)")}
                # F54: the conversation a message belongs to, and what kind of message it is.
                if "conversation_id" not in message_columns:
                    conn.execute("ALTER TABLE brain_messages ADD COLUMN conversation_id TEXT")
                if "kind" not in message_columns:
                    conn.execute("ALTER TABLE brain_messages ADD COLUMN kind TEXT")
                if "proposal_json" not in message_columns:  # a Brain reply's `propose_run`
                    conn.execute("ALTER TABLE brain_messages ADD COLUMN proposal_json TEXT")
                if "steps_json" not in message_columns:  # F55: the steps of the managed turn a reply ended
                    conn.execute("ALTER TABLE brain_messages ADD COLUMN steps_json TEXT")
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_brain_messages_conversation ON brain_messages (conversation_id)"
                )
                if "notify_only" not in message_columns:
                    conn.execute("ALTER TABLE brain_messages ADD COLUMN notify_only INTEGER NOT NULL DEFAULT 0")
                if "read_at" not in message_columns:
                    conn.execute("ALTER TABLE brain_messages ADD COLUMN read_at TEXT")
                    # Older versions treated a later operator message as the read mark: keep those read.
                    conn.execute(
                        """
                        UPDATE brain_messages SET read_at = created_at
                        WHERE direction = 'from_brain' AND EXISTS (
                            SELECT 1 FROM brain_messages o
                            WHERE o.direction = 'to_brain' AND o.brain_id = brain_messages.brain_id
                              AND o.project_id = brain_messages.project_id AND o.run_id IS brain_messages.run_id
                              AND (o.created_at, o.rowid) > (brain_messages.created_at, brain_messages.rowid)
                        )
                        """
                    )
                # The few messages the operator has not read, among all there ever were.
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_brain_messages_unread ON brain_messages (run_id) "
                    "WHERE direction = 'from_brain' AND read_at IS NULL"
                )
                # F38: the latest executor progress summary from Worker heartbeats.
                lease_columns = {row["name"] for row in conn.execute("PRAGMA table_info(leases)")}
                if "progress_json" not in lease_columns:
                    conn.execute("ALTER TABLE leases ADD COLUMN progress_json TEXT")
                if "outside_attempt_budget" not in lease_columns:
                    conn.execute("ALTER TABLE leases ADD COLUMN outside_attempt_budget INTEGER NOT NULL DEFAULT 0")
                # B107 ③: when the attempt's task branch was cleaned up.
                if "branch_deleted_at" not in lease_columns:
                    conn.execute("ALTER TABLE leases ADD COLUMN branch_deleted_at TEXT")
                if "fixed_node" not in {row["name"] for row in conn.execute("PRAGMA table_info(pairing_tokens)")}:
                    conn.execute("ALTER TABLE pairing_tokens ADD COLUMN fixed_node INTEGER NOT NULL DEFAULT 0")
                executor_columns = {row["name"] for row in conn.execute("PRAGMA table_info(node_executor_configs)")}
                if "account_label" not in executor_columns:
                    conn.execute("ALTER TABLE node_executor_configs ADD COLUMN account_label TEXT")
                # F72: whether a Brain may lower a task's effort, and what an attempt was given.
                brain_columns = {row["name"] for row in conn.execute("PRAGMA table_info(brains)")}
                if "self_approve_after_review" not in brain_columns:
                    conn.execute("ALTER TABLE brains ADD COLUMN self_approve_after_review INTEGER NOT NULL DEFAULT 0")
                if "allow_effort_choice" not in brain_columns:
                    conn.execute("ALTER TABLE brains ADD COLUMN allow_effort_choice INTEGER NOT NULL DEFAULT 0")
                    # An unreleased build stored `difficulty` in specs; a retry would now refuse such a spec.
                    conn.execute(
                        "UPDATE tasks SET spec_json = json_remove(spec_json, '$.difficulty')"
                        " WHERE json_extract(spec_json, '$.difficulty') IS NOT NULL"
                    )
                # The instructions version a session has read: the Brain's own session and each conversation's are
                # separate slots. `turn_instructions_hash`: what the turn in flight was given.
                for column in ("instructions_hash", "turn_instructions_hash"):
                    if column not in brain_columns:
                        conn.execute(f"ALTER TABLE brains ADD COLUMN {column} TEXT")
                if "instructions_hash" not in conversation_columns:
                    conn.execute("ALTER TABLE conversations ADD COLUMN instructions_hash TEXT")
                if "stops_json" not in conversation_columns:  # F86: what the operator stopped since the last finished turn
                    conn.execute("ALTER TABLE conversations ADD COLUMN stops_json TEXT")
                # How large the Brain's own session was at its last turn (a conversation's is on its row).
                if "context_tokens" not in brain_columns:
                    conn.execute("ALTER TABLE brains ADD COLUMN context_tokens INTEGER")
                # The relayed command that runs under this hold (`scheduling/env_calls.py`).
                if "relay_diag" not in {row["name"] for row in conn.execute("PRAGMA table_info(env_locks)")}:
                    conn.execute("ALTER TABLE env_locks ADD COLUMN relay_diag TEXT")
                attempt_columns = {row["name"] for row in conn.execute("PRAGMA table_info(attempts)")}
                if "model_choice_json" not in attempt_columns:
                    conn.execute("ALTER TABLE attempts ADD COLUMN model_choice_json TEXT")
                if "permission_json" not in attempt_columns:
                    conn.execute("ALTER TABLE attempts ADD COLUMN permission_json TEXT")
                if "permission_granted" not in {row["name"] for row in conn.execute("PRAGMA table_info(tasks)")}:
                    conn.execute("ALTER TABLE tasks ADD COLUMN permission_granted TEXT")
                conn.execute(
                    "INSERT OR IGNORE INTO node_admin (node_id, executors_managed) "
                    "SELECT DISTINCT node_id, 1 FROM node_executor_configs"
                )
                # Once: the projects there are keep the ceiling each agent had in all of them. Here and not in the
                # server's start, which goes on after an error: an agent held at `read` would then change code.
                if not conn.execute("SELECT 1 FROM broker_meta WHERE key = 'project_ceiling_backfill'").fetchone():
                    conn.execute(
                        "INSERT OR IGNORE INTO agent_project_permissions (agent_id, project_id, ceiling, updated_at)"
                        " SELECT a.agent_id, p.project_id, a.ceiling, a.updated_at FROM agent_permissions a, projects p"
                        " WHERE a.ceiling != ?", (DEFAULT_CEILING,),
                    )
                    conn.execute(
                        "INSERT INTO broker_meta (key, value) VALUES ('project_ceiling_backfill', ?)", (utc_now_iso(),),
                    )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            try:
                yield self._conn
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def query_all(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        with self._lock:
            cur = self._conn.execute(sql, params)
            return [dict(row) for row in cur.fetchall()]

    def query_one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        with self._lock:
            cur = self._conn.execute(sql, params)
            row = cur.fetchone()
            return dict(row) if row is not None else None

    @contextmanager
    def reading(self) -> Iterator[sqlite3.Connection]:
        """A connection of its own that only reads, for a long query on another thread: nobody waits for its lock."""
        conn = sqlite3.connect(f"{self.db_path.resolve().as_uri()}?mode=ro", uri=True)
        try:
            conn.row_factory = sqlite3.Row
            yield conn
        finally:
            conn.close()

    @staticmethod
    def loads(raw: str | None, default: Any = None) -> Any:
        if not raw:
            return default
        return json.loads(raw)

    @staticmethod
    def dumps(obj: Any) -> str:
        return json.dumps(obj, ensure_ascii=False)
