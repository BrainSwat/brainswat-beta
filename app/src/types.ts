// The parts of the Broker's and Studio's answers this client reads.

export interface QuotaWindow { name: string; remaining_percent: number | null; resets_at: string | null; group?: string }
export interface Account { auth_mode?: string; windows?: QuotaWindow[]; observed_at?: string; checked_at?: string }

export interface Worker {
  agent_id: string; executor_type: string; node_id: string; node_status: string; health: string;
  health_detail?: string; model_hint?: string; models_detail?: string; available_models?: string[]; effort_levels?: string[] | null; models_exhaustive?: boolean; current_load?: number; account?: Account; max_concurrency?: number;
}

export interface Task {
  task_id: string; run_id: string; title: string; status: string; target_agent: string; attempt_no: number;
  updated_at: string; explore?: boolean; needs_operator?: number | boolean;
  depends_on?: string[]; stage?: string | null; archived_at?: string | null;
  waiting?: { reason: string; agent_id?: string; resets_at?: string | null; kind?: string } | null;
  worktree_branch?: string | null; branch_deleted?: boolean; base_from_task?: string;
  progress?: { stalled?: boolean; last_action?: string | null; started_at?: string; fix_round?: number; files_changed?: number; additions?: number; deletions?: number;
    verification?: { name: string; index: number; total: number }; env_wait?: { env_id: string } } | null;
  verification?: { report_status: string | null; summary: string | null; results: { name: string; passed: boolean }[] };
  undo?: Undo;
}
/** Taking an accepted task's change out again, or putting it back (`RESTORE`): the last one of the task. */
export interface Undo {
  undo_id: string; action: "UNDO" | "RESTORE"; status: "VERIFYING" | "READY" | "DONE" | "CONFLICT" | "FAILED" | "ERROR"; checked: boolean;
  files: string[]; failed_checks: { name: string; detail?: string }[]; reason: string | null; helper: { task_id: string; status: string } | null; at: string;
}
export interface UndoPlan {
  action: Undo["action"]; available: boolean; reason: string | null; checks: boolean; dependents: { task_id: string; title: string; status: string }[]; last: Undo | null;
}

export interface Run { run_id: string; title: string; status: string; started_at: string; tasks: Task[] }

export interface Command { name: string; cmd: string; required?: boolean }

export interface Project {
  project_id: string; name: string; integration_commit: string | null; archived_at: string | null;
  config: {
    git: { integration_branch: string; protected_branches: string[] };
    default_verification_commands?: Command[];
    guardrails?: { protected_paths?: string[]; max_run_duration_sec?: number; default_task_timeout_sec?: number };
    prepare_commands?: Command[]; land_verification_commands?: Command[]; closing_check_node_id?: string; cross_review?: { paths: string[] }; scope_overlap_policy?: string;
    quota_policy?: QuotaPolicy;
  };
}

export type Schedule = { kind: "daily"; time: string } | { kind: "weekly"; time: string; days: number[] } | { kind: "hours"; every: number };
export interface TimerRule {
  rule_id: string; name: string; goal: string; autonomy: string; schedule: Schedule; enabled: boolean; failure_limit: number;
  consecutive_failures: number; disabled_reason: string | null; next_fire_local: string | null;
  recent_fires: { fired_at: string; outcome: string; reason: string | null; run_result: string | null }[];
}
export interface Note { note_id: string; text: string; author: string; author_name?: string; updated_at: string; suggestion: "pending" | "declined" | null; source: { conversation_id: string; project_id: string; title: string | null } | null }
export interface Memory { service: Note[]; project: Note[]; limits: { service: number; project: number }; max_chars: number }
export interface SyncPlan {
  kind: string | null; available: boolean; reason_code: string | null; reason: string | null; behind: number | null; ahead: number | null;
  details: { path?: string; branch?: string; url?: string; node_id?: string; uncommitted?: number };
  open_sync: { sync_id: string; status: string; conflict_files?: string[]; task?: { task_id: string; status: string } | null } | null;
}

export type QuotaPolicy = "ask" | "move" | "wait";

/** A command that runs on an environment, or waits for its turn there; `since` in seconds. */
export interface EnvHold { task_id?: string; agent_id?: string; mode?: string; since?: number }
export interface Snapshot {
  connected: boolean; network_mode: string; broker_url: string; project_id: string | null; projects: Project[]; project_index: Project[]; workers: Worker[]; canvas_revision: number; winding_down?: boolean;
  folder_dialog?: boolean; // the server can show its computer's own folder dialog to whoever looks at this page
  env_locks?: Record<string, { holders?: EnvHold[]; waiting?: EnvHold[] }>; // of every project, not only the one shown
  snapshot: { runs: Run[]; last_event_seq: number; circuit_state: string; working_elsewhere?: Record<string, string[]> } | null;
}

export interface Action {
  id: string; method: string; path: string; body?: Record<string, unknown>; query?: Record<string, string>; input?: string;
}

export interface InboxItem {
  kind: string; run_id: string | null; task_id: string | null; task_title?: string; agent_id?: string; brain_id?: string;
  actions: Action[]; run_title?: string | null; resets_at?: string | null; task_count?: number; task_ids?: string[];
  task_titles?: string[]; paused_reason?: string; text?: string; conversation_id?: string; message_id?: string; note_id?: string; rule_id?: string;
  reason?: { summary?: string; kind?: string; blockers?: string[]; conflict_files?: string[] } | string; resume_at?: string | null;
  scope_outside?: { count: number; files: string[] }; explore?: boolean; own_work?: boolean; no_changes?: boolean; sort_at?: string | null;
}

export interface Brain {
  brain_id: string; name: string; managed: boolean; driver_state: string; driver_detail: string | null;
  allow_self_approve: boolean; allow_effort_choice?: boolean; self_approve_after_review?: boolean; revoked_at: string | null; project_ids: string[];
  lease_holder: string | null; quota_resume_at: string | null;
}

export interface Entity {
  id: string; kind: string; name: string; agent_id?: string; brain_id?: string; role?: string; path?: string; task_language?: string;
  project_id?: string; provider?: { type: string }; brain_ready?: boolean; visibility_depth?: string; summary_hint?: string; base_prompt?: string;
  connector?: { type: string; endpoint: string; host_env_id: null }; os?: string;
  env_type?: string; host?: string; port?: number | null; credential_ref?: string; work_dir?: string; worker_node_id?: string; exclusive_only?: boolean;
  status?: { state?: string; detail?: string; last_probed_at?: string; ssh_auth_ok?: boolean | null };
}
export interface Card { entity_id: string; kind: string; x: number; y: number; canvas_prompt_override?: string }
export interface Edge { id: string; source: string; target: string; permission: string; direction?: string; note?: string }
export interface Canvas { id: string; name: string; cards: Card[]; edges: Edge[] }
export interface StudioState {
  canvases: Canvas[]; project_canvas?: Record<string, string>;
  inventory: Record<string, Entity[]>; _computed: { revision: number };
}

export interface Conversation {
  conversation_id: string; project_id: string; brain_id: string | null; title: string | null; state: string; autonomy: string; unread: number;
  active_run_id: string | null; read_only: boolean; archived_at: string | null; last_activity_at: string;
  run_ids: string[]; legacy: boolean; allowed_agents?: string[]; verification?: Command[];
}

export interface TaskLine { task_id: string; title: string | null; target_agent: string | null; explore?: boolean }
export interface FeedCard {
  seq: number; at: string; kind: string; run_id: string | null; text?: string; truncated?: boolean; summary?: string;
  tasks?: TaskLine[]; task?: TaskLine; title?: string; goal?: string; message_id?: string; feedback?: string; reason?: string;
  reasons?: string[]; failed_checks?: string[]; started_by?: string; from_message_id?: string | null;
  counts?: { accepted: number; failed: number; cancelled: number; explored?: number; undone?: number };
  proposal?: { title?: string; goal?: string; tasks?: { title?: string }[]; run_id: string | null; startable: boolean };
  turn?: { steps: string[]; count: number; after_reply: boolean };
  pr_url?: string; pr_number?: number; auto_merged?: boolean;
}
export interface FeedState {
  brain: { brain_id: string; driver_state: string; driver_detail: string; turn_here: boolean; managed: boolean;
    /** Whether the turn here can be stopped, or is being stopped. */ turn_stop: "can" | "too_old" | "stopping" | null;
    stopped: { reason: string; limit: boolean } | null; steps: { steps: string[] } | null } | null;
  run: { run_id: string; status: string } | null;
}
/** What became of a stop: see `stop_conversation_turn`. */
export type TurnStop = "stopping" | "stopped" | "away" | "too_old" | "own_session" | "other_work" | "idle";
export interface Feed { conversation: Conversation; cards: FeedCard[]; state: FeedState; next_seq: number; more: boolean }

export interface Offer { binary: string; name: string; executor_type: string; need: "consent" | "install" | "login" }
export interface Team {
  stage: "none" | "starting_agents" | "connecting_planner" | "ready" | "failed"; canvas_id: string | null; planner_id?: string | null;
  members?: { agent_id: string; name: string; executor_type: string }[];
  verification?: { command: Command; source: string } | null; error?: string | null; offers?: Offer[];
  source_checks?: { folder: string; command: Command; source: string }[]; // a project of several places: each one's own
  copied?: { from_project_id: string; envs: string[]; missing: string[] };
}

export interface ExecutorConfig { agent_id: string; executor_type: string; model_hint?: string; reasoning_effort?: string; max_concurrency?: number; [key: string]: unknown }
export interface Tool {
  name: string; executor_type: string; binary: string; version: string | null; available: boolean; login_state?: string; login_command?: string;
  install_supported?: boolean; update_supported?: boolean; install_command?: string; update_command?: string; docs_url?: string;
  recommended_agent_id?: string; adapter_mode?: string; command_template?: string | null; command?: string[];
}
export interface MachineNode {
  node_id: string; node_status: string; host_os: string; is_embedded: boolean; last_seen_at: number | null;
  tailnet?: boolean; // paired over Tailscale: nothing is installed or updated there from here
  executors: Worker[]; configured_executors: ExecutorConfig[]; discovered_tools: Tool[];
  worker_version: string | null; version_status: string; upgrade_available: boolean; upgrade_unavailable_reason: string | null;
  latest_upgrade: { state: string; waiting_idle?: boolean; detail?: string } | null; env_probe?: { issues: { name: string; detail: string }[] };
}

export interface Delivery {
  kind: "pull_request" | "land" | "write_back" | "node_export" | null; available: boolean; reason_code: string | null;
  reason: string | null; run_id?: string | null;
  details: { path?: string; branch?: string; repository?: string; head?: string; base?: string; node_id?: string;
    pull_request?: { status: string; pr_number: number | null; pr_url: string | null; up_to_date: boolean };
    own_branch?: { branch: string; up_to_date: boolean } };
}

export interface FileDiff { path: string; old_path: string; status: string; additions: number; deletions: number; patch: string; truncated: boolean }
export interface TaskDiff { files: FileDiff[]; total_files: number; truncated: boolean; tasks?: { task_id: string; title: string; files: string[] }[] }
export interface TaskEvent { event_id: string; occurred_at: string; event_type: string; summary?: string; attempt_no: number | null; payload?: Record<string, any> }
export interface Attempt {
  attempt_no: number; agent_id: string; status: string; started_at: string | null; finished_at: string | null; scope_outside?: string[]; verification_warnings?: string[];
  report: { session_id?: string | null; summary?: string; details?: string; needs_permission?: { level: Level; reason: string }; blockers?: string[]; model?: string; reasoning_effort?: string; status?: string; git?: { branch?: string; pushed?: boolean; changed_files?: { path: string; change_type: string }[] };
    metrics?: { output_tokens?: number }; verification_results?: { name: string; cmd?: string; passed: boolean; skipped?: boolean; exit_code?: number | null; output_tail?: string }[] } | null;
}
export interface TaskDetail {
  task: Task & { archived_at?: string | null; merge_commit?: string | null; escalation_reasons?: string[]; spec: { objective: { summary: string }; verification?: { commands?: Command[]; [key: string]: unknown }; task_type?: string; sandbox_mode?: string; permission_level?: Level }; notes?: TaskNote[] };
  attempts: Attempt[]; events: TaskEvent[];
  logs: { artifact_id: string; attempt_no: number; filename: string; content: string; truncated: boolean }[];
}

export interface Worker { default_model?: string; quota_refresh_supported?: boolean }
export interface Command { shell?: boolean; cwd_relative?: string; timeout_sec?: number }
// Handing work to an agent from a conversation, and a task shown as a conversation of its own.
export interface FeedCard { direct?: boolean; by?: string; again?: boolean; files?: string[] }
export interface FeedState { direct_agents?: string[] }
export interface TaskEvent { actor?: { id: string } }
// What was said to the agent at work, until its next attempt takes it.
export interface TaskNote { note_id: string; text: string; created_at: string }
export interface InboxItem { planner_away?: "offline" | "stopped" | "quota" }
// Where a project's code comes from: one place (`main`) or several, each in a folder of its own.
export interface PullRequestSettings {
  github_pr: { enabled: boolean; auto: boolean; repository: string; token_ref_configured: boolean };
  target: { available: boolean; reason: string | null; from_upstream: boolean; host: string | null; repository: string; base: string | null };
  credential: { host: string; set: boolean; source: string | null; login?: { name?: string; account?: string | null; state: string } | null } | null;
}
export interface PlaceDelivery {
  kind: "pull_request" | "branch" | "write_back" | "land" | "node_export" | "unknown" | "unchanged" | null; available?: boolean;
  reason_code?: string | null; reason?: string | null; repository?: string | null; branch?: string | null; base?: string | null;
}
export interface Source {
  source_id: string; folder: string | null; kind: string | null; path: string | null; url: string | null; branch: string | null; node_id: string | null;
  delivery: PlaceDelivery; pull_request: PullRequestSettings | null;
}
export interface Sources { project_id: string; several: boolean; sources: Source[] }
// Opening several places as one project.
export interface CheckedPlace {
  place: string; kind: "git_dir" | "git_url" | "folder" | null; path?: string | null; url?: string | null; folder: string; branch: string | null;
  branches?: string[] | null; repositories?: string[] | null; warnings: string[]; error: string | null;
}
export interface ImportJob {
  job_id: string; status: "RUNNING" | "DONE" | "FAILED"; project_id?: string | null; message: string | null;
  sources: { folder: string; state: "WAITING" | "FETCHING" | "READY" | "FAILED"; message: string | null }[];
}
// Delivering to several places at once.
export interface PlannedPlace extends PlaceDelivery { source_id: string; folder: string; files?: number | null; commits?: number | null }
export interface DeliveredPlace {
  source_id: string; folder: string; state: "PENDING" | "PUSHED" | "DONE" | "UNCHANGED" | "FAILED"; kind: PlaceDelivery["kind"];
  head_branch: string | null; pr_number: number | null; pr_url: string | null; error: string | null;
}
export interface JointDelivery {
  delivery_id: string; status: "PREPARING" | "CHECKING" | "PUBLISHING" | "PARTIAL" | "DELIVERED" | "FAILED" | "CANCELLED";
  message: string | null; reason_code?: string | null; items: DeliveredPlace[]; warnings?: string[]; can_retry: boolean; can_cancel: boolean;
}
export interface JointPlan {
  kind: string | null; available: boolean; reason_code: string | null; reason: string | null;
  details: { items?: PlannedPlace[]; warnings?: string[]; open?: JointDelivery | null };
}
export interface SyncedPlace { source_id: string; folder: string; new_commits?: number | null; changed?: boolean | null; state?: string | null; message?: string | null }
export interface SyncPlan { sources?: SyncedPlace[] }
// What a card of the talk says about one attempt of a task.
/** A picture or another file that the operator added to a message; what it is was decided by its content. */
export interface MessageFile { file_id: string; name: string; kind: "picture" | "file"; size: number }
export interface FeedCard { attached?: MessageFile[] }
/** Whether files get to this planner, and whether its model is known to see pictures. */
export interface PlannerFiles { state: "yes" | "too_old" | "own_session"; pictures: boolean }
export interface Brain { files?: PlannerFiles | null }
export interface FeedCard { brain_id?: string; attempt_no?: number; report_status?: string | null; digest?: { summary?: string } | null; level?: Level }
// What an agent may do while it works on a task, lowest first.
export type Level = "read" | "edit" | "edit_net" | "full";
/** An agent's ceiling in a project, the limits of each level its computer cannot hold, and those the operator accepted. A level left out cannot be used there.
 *  `looks`: its line to the project lets it read only; the server refuses it anything that changes code. */
export interface AgentPermission {
  ceiling: Level; gaps: Partial<Record<Level, string[]>>; accepted: Partial<Record<Level, string[]>>; worker_outdated: boolean; looks?: boolean;
}
export interface TaskPermission {
  level: Level;
  waiting: { reason: string; level: Level; ceiling: Level; gaps: string[] } | null;
  needs: { level: Level; reason: string } | null;
  ran: { level: Level; gaps?: string[]; not_applied?: boolean | string | null } | null;
}
export interface Usage { input_tokens?: number; output_tokens?: number; cache_read_tokens?: number; cache_write_tokens?: number }
export interface Worker { ceiling?: Level; permission_gaps?: Partial<Record<Level, string[]>> }
export interface Task { permission?: TaskPermission; usage?: Usage }
export interface Run { owner_brain_id?: string | null; brain_usage?: Usage }
export interface InboxItem { needs_permission?: { level: Level; reason: string; gaps?: string[] }; permission?: TaskPermission }
/** `amounts`: one per currency, the one with the most left first. `empty`: the provider answers no more requests. */
export interface Balance { amounts: { currency: string; amount: string }[]; state: "ok" | "low" | "empty"; read_at: string }
export interface Account { error?: string; source?: string; balance?: Balance }
export interface InboxItem { balance?: "empty" }
export interface Tool { detail?: string }
/** Where the result of a project with one source on this computer went last. */
export interface Delivery { last?: { at: string; kind: "land" | "export" | "write_back"; branch: string | null } | null }
/** Since when a planner whose batch has no task yet has nothing left to do: it waits for the operator's words. */
export interface Brain { rests_since?: string | null; stood_down?: boolean } // stood_down: it was on a computer that has left
// What the canvas shows of work under way.
export interface Task {
  task_type?: string; sandbox_mode?: string; dispatcher?: string | null;
  previous_attempt?: { status: string; failed_checks: string[] }; // how the attempt before the current one ended
}
export interface Run { owner_brain_id?: string | null; usage?: Usage; brain_usage?: Usage; finished_at?: string | null }
/** A planner's running turn: its project (null: several), the kinds of events it was started for, its latest step. */
export interface Brain { turn?: { project_id: string | null; about: string[]; started_at: string; step: string | null } | null }
// Pairing with other computers over Tailscale: `GET /api/live/tailnet`, which every action on it answers too.
export type TailscaleState = "not_installed" | "stopped" | "needs_login" | "needs_approval" | "starting" | "online" | "offline" | "userspace" | "error";
export interface TailnetPeer {
  id: string; name: string; os: string; online: boolean; same_user: boolean;
  brainswat: { instance_id: string; version: string } | null; relation: "none" | "host" | "helper" | "both"; // what that computer is to this one
}
export interface TailnetAsking {
  peer_id: string; name: string; code: string; state: "waiting" | "pairing" | "denied" | "expired" | "failed"; reason: string | null; expires_at: number;
}
export interface TailnetRequest { id: string; name: string; os: string; version: string; account: string; code: string; expires_at: number }
/** A computer this one works for. */
export interface TailnetHost {
  instance_id: string; name: string; node_id: string; state: "connecting" | "connected" | "unreachable" | "removed" | "leaving" | "failed";
  since: string; reason: string | null; version: string; version_differs: boolean; tasks: { task_id: string; title: string; project: string }[];
}
export interface Tailnet {
  enabled: boolean;
  tailscale: { state: TailscaleState; detail: string; account: string; computer: string; ip: string; login_url: string | null; command: string | null };
  install: { supported: boolean; running: boolean; step: "download" | "check" | "install" | "firewall" | null; percent: number | null; reason: string | null; message: string | null; download_bytes: number; download_page: string };
  entrance: { state: "off" | "on" | "waiting" | "error"; address: string | null; reason: string | null; firewall?: "ok" | "missing" | "not_needed" };
  phones: { enabled: boolean; entrance: { state: "off" | "on" | "waiting" | "error"; address: string | null; reason: string | null }; list: { id: string; name: string; added_at: string; last_seen_at: string | null }[]; /** This server can also be reached without it. */ by_address: boolean };
  peers: TailnetPeer[]; peers_at: string | null; looking: boolean;
  asking: TailnetAsking | null; requests: TailnetRequest[]; hosts: TailnetHost[];
  /** The computers that work for this one; how they are is in the list of computers. */ helpers: { node_id: string; instance_id: string; name: string }[];
}
export interface InboxItem { name?: string; code?: string; /** On a phone: other choices are left out. */ on_the_computer?: boolean } // `tailnet_request`: the computer that asks to join, and its code
/** Why the operator cannot make this agent a planner; null when they can. */
export interface Worker { no_planner?: { code: string; text: string } | null }

export type SkillSource = { folder?: string; commit?: string } & ({ kind: "folder"; path: string } | { kind: "git"; url: string } | { kind: "project" });
/** `why`: what keeps it from being given a skill; `here`: it runs on this computer. */
export interface SkillAgent { agent_id: string; name: string; cli: string; planner: boolean; why: "cli" | "old" | "window" | "folder" | null; here: boolean }
/** One that was added; `agents` are the ticks. */
export interface AddedSkill { skill_id: string; name: string; description: string; hash: string; source: SkillSource; agents: string[]; scripts: boolean; broken?: boolean }
/** One the agents find by themselves; `agents` says who, null where nobody has checked. */
export interface FoundSkill { kind: "project" | "home"; place: string; name: string; description: string; agents: Record<string, boolean | null>; scripts: boolean; broken?: boolean }
export interface SkillsOverview { agents: SkillAgent[]; added: AddedSkill[]; found: FoundSkill[] }
/** `text` is null for what is not text; `cut`: only its beginning. */
export interface SkillFile { path: string; size: number; script: boolean; text: string | null; cut: boolean }
/** `left_out`: what an agent is not handed. */
export interface SkillContent { hash: string; name: string; description: string; folder: string; files: SkillFile[]; left_out: string[] }
export interface SkillChange { hash: string; files: { path: string; was: SkillFile | null; now: SkillFile | null }[] }
