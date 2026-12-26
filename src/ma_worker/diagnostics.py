"""Worker diagnostic handlers and local environment provisioning."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Coroutine
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from ma_core.messages import english, msg
from ma_core.security import redact_secrets
from ma_network.tailscale_doctor import check_tailscale_health
from ma_worker.adapters.agy_adapter import AGY_ENV_MCP_GLOBAL_NOTE, AgyCliOrSdkAdapter
from ma_worker.adapters.base import ENV_MCP_NAME, EnvMcpServer, ExecutionInvocation, env_mcp_server
from ma_worker.adapters.claude_code_adapter import ClaudeCodeCliAdapter
from ma_worker.adapters.codex_adapter import CodexCliAdapter
from ma_worker.adapters.custom_cli_adapter import CustomCliAdapter
from ma_worker.brain_provision import BRAIN_ID_PATTERN, provision_brain, remove_brain_registration
from ma_worker.brain_supervisor import supervise_brain
from ma_worker.brain_turns import AGY_TURN_NOTE, TurnTranscript, code_prompt, review_prompt, run_brain_turn, stopped_result
from ma_worker.cli_install import InstallSteps
from ma_worker.discovery import discover_host_tools, probe_host_environment
from ma_worker.env_lock import write_env_lock_context
from ma_worker.env_mcp import env_out_of_reach, probe_env_from_worker
from ma_worker.env_probe import codex_sandbox_reads_commits, codex_sandbox_reads_file
from ma_worker.env_remote import RELAY_START_SEC, relay_command_sec
from ma_worker.harness import _missing_verification_programs
from ma_worker.skills import SkillsNotFetched
from ma_worker.turn_files import fetch_turn_files, files_dir, files_prompt
from ma_worker.workspace_git import remove_instruction_block, write_instruction_file


# F55: how often a running Brain turn's latest steps go to the Broker (Studio refreshes every few seconds too).
TURN_PROGRESS_INTERVAL_SEC = 3.0
INSTALL_PROGRESS_INTERVAL_SEC = 1.0
# B149: the code a turn reads and reviews is prepared first, out of the turn's own time limit; all of it together.
TURN_REVIEW_FETCH_SEC = 300
_COMMIT = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


@dataclass
class DiagnosticResult:
    checks: list[dict[str, Any]] = field(default_factory=list)
    logs: list[str] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)


class _CodeReadyUnconfirmed(RuntimeError):
    """The Broker may still allow dispatch for a copy the Brain will not receive."""


async def _on_a_thread_of_its_own(work: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    """Relayed commands take minutes: on the loop's shared threads a few of them would hold up git and everything else."""
    pool = ThreadPoolExecutor(1, thread_name_prefix="env")
    try:
        return await asyncio.get_running_loop().run_in_executor(pool, work)
    finally:
        pool.shutdown(wait=False)


class WorkerDiagnostics:
    """Diagnostic handlers sharing the daemon's adapter, harness and workspace state."""

    @property
    def env_policy_path(self) -> Path:
        return self.config.local_root / "env_policy.json"

    @staticmethod
    def _strip_codex_mcp_server(text: str, name: str) -> str:
        """`text` (a Codex config.toml) without the `[mcp_servers.<name>]` table and its sub-tables."""
        pattern = (
            rf"(?m)^[ \t]*\[mcp_servers\.(?:{re.escape(name)}|\"{re.escape(name)}\")(?:\.[^\]\r\n]+)?\][^\r\n]*(?:\r?\n|$)"
            r"(?:(?![ \t]*\[)[^\r\n]*(?:\r?\n|$))*"
        )
        return re.sub(pattern, "", text)

    @staticmethod
    def _upsert_codex_mcp_server(
        name: str,
        command: str,
        args: list[str],
        *,
        env: dict[str, str] | None = None,
        env_vars: list[str] | None = None,
        cfg_path: Path | None = None,
    ) -> Path:
        """Register or update an MCP server in `~/.codex/config.toml` with headless auto-approval enabled."""
        target_cfg = cfg_path or (Path.home() / ".codex" / "config.toml")
        target_cfg.parent.mkdir(parents=True, exist_ok=True)
        existing = target_cfg.read_text(encoding="utf-8") if target_cfg.is_file() else ""
        cleaned = WorkerDiagnostics._strip_codex_mcp_server(existing, name).rstrip()

        cmd_json = json.dumps(command)
        args_json = json.dumps(args)
        lines = [
            f"[mcp_servers.{name}]",
            f"command = {cmd_json}",
            f"args = {args_json}",
            'default_tools_approval_mode = "approve"',
            "tool_timeout_sec = 180",
        ]
        if env_vars:
            lines.append(f"env_vars = {json.dumps(env_vars)}")
        if env:
            lines.extend(["", f"[mcp_servers.{name}.env]"])
            for k, v in env.items():
                lines.append(f"{k} = {json.dumps(v)}")

        merged = (cleaned + "\n\n" + "\n".join(lines)).lstrip() + "\n"
        target_cfg.write_text(merged, encoding="utf-8")
        return target_cfg

    def _agent_holds_env(self, agent_id: str) -> bool:
        if not agent_id or not self.env_policy_path.is_file():
            return False
        try:
            policy = json.loads(self.env_policy_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        agent_envs = policy.get("agent_envs") if isinstance(policy, dict) else None
        return isinstance(agent_envs, dict) and any(not env_out_of_reach(env, policy) for env in agent_envs.get(agent_id) or [])

    def _env_mcp_for_agent(
        self, agent_id: str, *, worktree: Path | None = None, lock_context: Path | None = None,
    ) -> EnvMcpServer | None:
        """The per-task `ma-env` launch spec when `agent_id` holds at least one Env on this Worker, else None (B63)."""
        if not self._agent_holds_env(agent_id):
            return None
        return env_mcp_server(
            self.env_policy_path.resolve(), agent_id=agent_id, worktree=worktree.resolve() if worktree else None,
            lock_context=lock_context,
        )

    def _env_lock_context_for(
        self, agent_id: str, *, task_id: str, lease_id: str, attempt_no: int | None = None,
    ) -> Path | None:
        """Env lock: the task's lock context file when its agent holds an Env here (`ma_worker/env_lock.py`)."""
        if not self._agent_holds_env(agent_id):
            return None
        return write_env_lock_context(
            self.config.local_root,
            task_id=task_id,
            lease_id=lease_id,
            hmac_secret=self._hmac_secret,
            attempt_no=attempt_no,
        )

    def _global_env_mcp_clis(self) -> set[str]:
        """Local CLIs that cannot take `ma-env` per task, so the Worker still registers it in their global config."""
        return {kind for adp in self.adapters.values() if (kind := self._global_env_mcp_cli(adp))}

    @staticmethod
    def _global_env_mcp_cli(adapter: Any) -> str | None:
        if getattr(adapter, "per_task_env_mcp", False):
            return None
        if isinstance(adapter, AgyCliOrSdkAdapter):
            return "agy"
        if isinstance(adapter, CustomCliAdapter):
            low = (adapter.probe_binary or adapter.command_template or "").lower()
            if "cursor" in low or low.startswith("agent "):
                return "cursor"
        return None

    def _env_tools_attached(self, adapter: Any, sandbox_mode: str) -> bool:
        """B62: whether this run's CLI really gets the `ma-env` tools, so the prompt promises nothing else."""
        if getattr(adapter, "per_task_env_mcp", False):
            # A read-only Claude Code run starts without any MCP server (`ClaudeCodeCliAdapter.build_command`).
            return not (isinstance(adapter, ClaudeCodeCliAdapter) and sandbox_mode == "read-only")
        return self._global_env_mcp_cli(adapter) in self._env_mcp_registered

    def _env_mcp_sig(self) -> str:
        return f"v4|{sorted(self._global_env_mcp_clis())}|{env_mcp_server(self.env_policy_path.resolve())}"

    @staticmethod
    def _run_cli(argv: list[str], timeout: int = 20) -> subprocess.CompletedProcess:
        return subprocess.run(
            argv, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, check=False,
        )

    def _provision_env_mcp_for_local_clis(self, *, force: bool = False) -> tuple[list[dict[str, Any]], list[str]]:
        """Register the Worker-local `ma-env` MCP server globally, only on CLIs without a per-run MCP option.

        B63: Codex and Claude Code get it with each task that has an Env (`ExecutionInvocation.env_mcp`); nothing is
        written to `~/.codex/config.toml` and `claude mcp add` is never run. AGY has no per-run option, so it is the
        one CLI still registered globally, and its check says so.
        """
        checks: list[dict[str, Any]] = []
        logs: list[str] = []
        spec = env_mcp_server(self.env_policy_path.resolve())
        cli_types = self._global_env_mcp_clis()

        sig = self._env_mcp_sig()
        if not force and self._last_env_mcp_sig == sig:
            return checks, logs

        self._env_mcp_registered = set()
        for cli_kind in sorted(cli_types):
            try:
                if cli_kind == "agy":
                    agy_exe = shutil.which("agy")
                    if agy_exe:
                        self._run_cli([agy_exe, "mcp", "remove", spec.name], timeout=10)
                        res = self._run_cli([agy_exe, "mcp", "add", *spec.cli_add_args()])
                        ok = res.returncode == 0
                        detail = f"Registered ma-env in agy. {AGY_ENV_MCP_GLOBAL_NOTE}" if ok else (res.stderr or res.stdout)[:160]
                        checks.append({"name": "agy_ma_env", "passed": ok, "detail": detail})
                        logs.append(f"[ma-env] agy mcp add exit={res.returncode}")
                        logs.append(f"[ma-env] {AGY_ENV_MCP_GLOBAL_NOTE}")
                elif cli_kind == "cursor":
                    mcp_file = Path.home() / ".cursor" / "mcp.json"
                    mcp_file.parent.mkdir(parents=True, exist_ok=True)
                    existing_j = json.loads(mcp_file.read_text(encoding="utf-8")) if mcp_file.is_file() else {}
                    entry = spec.claude_mcp_config()["mcpServers"][spec.name]
                    entry.pop("type", None)
                    existing_j.setdefault("mcpServers", {})[spec.name] = entry
                    mcp_file.write_text(json.dumps(existing_j, ensure_ascii=False, indent=2), encoding="utf-8")
                    checks.append({"name": "cursor_ma_env", "passed": True, "detail": f"Registered ma-env in {mcp_file}"})
                    logs.append(f"[ma-env] updated {mcp_file}")
            except Exception as exc:
                checks.append({"name": f"{cli_kind}_ma_env", "passed": False, "detail": str(exc)})
                logs.append(f"[ma-env] {cli_kind} error: {exc}")

        self._env_mcp_registered = {c["name"].removesuffix("_ma_env") for c in checks if c["passed"]}
        self._last_env_mcp_sig = sig
        return checks, logs

    def _per_task_env_mcp_checks(self) -> list[dict[str, Any]]:
        """Diagnostic lines for the CLIs that take `ma-env` per task (nothing global is written for them)."""
        checks: list[dict[str, Any]] = []
        for kind in sorted({type(adp).__name__ for adp in self.adapters.values() if getattr(adp, "per_task_env_mcp", False)}):
            how = {
                CodexCliAdapter.__name__: "`-c mcp_servers.ma-env.*` overrides",
                "AcpAdapter": "the ACP session's `mcpServers`",
                "DshAdapter": "the run's overlay file",
            }.get(kind, "`--mcp-config` file")
            checks.append({
                "name": f"{kind}_ma_env",
                "passed": True,
                "detail": f"Passed per task through {how} only for tasks whose agent holds an Env; no global config written",
            })
        return checks

    def _clear_env_mcp_globals(self) -> tuple[list[dict[str, Any]], list[str]]:
        """Remove the global `ma-env` entries earlier Workers wrote, leaving every other user setting alone.

        Runs only when an operator asks (diagnostic `provision_env_mcp` with `action: clear_globals`).
        """
        checks: list[dict[str, Any]] = []
        logs: list[str] = []
        name = ENV_MCP_NAME

        codex_cfg = Path.home() / ".codex" / "config.toml"
        try:
            if codex_cfg.is_file():
                text = codex_cfg.read_text(encoding="utf-8")
                stripped = self._strip_codex_mcp_server(text, name)
                if stripped != text:
                    codex_cfg.write_text(stripped.rstrip() + "\n" if stripped.strip() else "", encoding="utf-8")
                    detail = f"Removed [mcp_servers.{name}] from {codex_cfg}"
                else:
                    detail = f"No {name} entry in {codex_cfg}"
            else:
                detail = f"{codex_cfg} does not exist"
            checks.append({"name": "codex_clear_ma_env", "passed": True, "detail": detail})
        except OSError as exc:
            checks.append({"name": "codex_clear_ma_env", "passed": False, "detail": str(exc)})
        logs.append(f"[ma-env] codex: {checks[-1]['detail']}")

        for cli in ("claude", "agy"):
            exe = shutil.which(cli)
            if not exe:
                checks.append({"name": f"{cli}_clear_ma_env", "passed": True, "detail": f"`{cli}` not on PATH; nothing to remove"})
                continue
            try:
                res = self._run_cli([exe, "mcp", "remove", name])
            except (OSError, subprocess.SubprocessError) as exc:
                checks.append({"name": f"{cli}_clear_ma_env", "passed": False, "detail": str(exc)[:160]})
                continue
            # A non-zero exit usually means the entry was not there; that is the desired end state.
            output = (res.stdout or res.stderr or "").strip()[:160]
            checks.append({
                "name": f"{cli}_clear_ma_env",
                "passed": True,
                "detail": f"`{cli} mcp remove {name}` exit={res.returncode}" + (f": {output}" if output else ""),
            })
            logs.append(f"[ma-env] {cli} mcp remove exit={res.returncode}")

        # Do not re-register AGY on the next poll; that happens again only when the Envs or executors change or an
        # operator runs `provision_env_mcp` itself.
        self._env_mcp_registered = set()
        self._last_env_mcp_sig = self._env_mcp_sig()
        return checks, logs

    def _sync_env_policy_and_mcp(self, env_policy: dict[str, Any]) -> None:
        enriched = {**env_policy, "broker_url": self.config.broker_url}
        if not self.home:  # the other computer's entrance relays nothing for a paired one (`ma_core/tailnet_gate.py`)
            enriched["relay"] = False
        digest = hashlib.sha256(json.dumps(enriched, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
        if digest != self._last_env_policy_hash:
            self.env_policy_path.parent.mkdir(parents=True, exist_ok=True)
            self.env_policy_path.write_text(json.dumps(enriched, ensure_ascii=False, indent=2), encoding="utf-8")
            self._last_env_policy_hash = digest
        env_count = len(env_policy.get("envs") or {})
        if env_count >= 1 and os.environ.get("MA_SKIP_HOST_MCP_PROVISION", "").strip() != "1":
            checks, _ = self._provision_env_mcp_for_local_clis(force=False)
            if checks:
                ok_clis = [c["name"] for c in checks if c["passed"]]
                print(
                    f"[ma-worker] Auto-provisioned `ma-env` MCP for {env_count} Env(s) on {ok_clis}",
                    flush=True,
                )

    async def _verify_merge(self, payload: dict[str, Any]) -> tuple[bool, list[dict[str, Any]], dict[str, Any]]:
        """B22: run the post-merge commands on the Broker's staged merge result; never pushes anything."""
        pid = str(payload["project_id"])
        task_id = str(payload["task_id"])
        commands = list(payload.get("commands") or [])
        project = self._project_setup(payload, pid)
        # F59: programs a project's prepare commands install exist only after they ran.
        missing = [] if project is not None else _missing_verification_programs(commands)
        if missing:
            return False, [], {"environment_error": f"Verification programs not found on this node: {', '.join(missing)}"}
        try:
            wt_path = await self.workspace.prepare_merge_check(pid, payload)
        except Exception as exc:
            return False, [], {"environment_error": f"Could not check out the merge result: {exc}"[:500]}
        try:
            if project is not None:
                prepared = await self._prepare_project(
                    project, project_id=pid, task_id=f"{task_id}.merge-check",
                    attempt_no=int(payload.get("attempt_no") or 1), worktree_path=wt_path,
                )
                if not prepared.passed:
                    return False, [], {"environment_error": f"Project prepare failed on the merge result: {prepared.summary}"[:500]}
            outcome = await self.harness.run_checks(
                project_id=pid,
                task_id=f"{task_id}.merge-check",
                attempt_no=int(payload.get("attempt_no") or 1),
                worktree_path=wt_path,
                commands=commands,
                extra_env=project.env.env() if project is not None else None,
                interpreter=project.env.python() if project is not None else None,
            )
        finally:
            await asyncio.to_thread(self.workspace.cleanup_worktree, pid, wt_path)
        checks = [
            {
                "name": r["name"],
                "passed": bool(r["passed"]),
                "exit_code": r.get("exit_code"),
                "detail": str(r.get("output_tail") or "")[-800:],
            }
            for r in outcome.results
        ]
        return bool(commands) and outcome.all_required_passed, checks, {}

    async def _diag_ping(self, diag: dict[str, Any], result: DiagnosticResult) -> bool:
        checks = result.checks
        logs = result.logs
        t0 = time.perf_counter()
        async with self._broker_client(8.0) as client:
            h_resp = await client.get("/api/health")
            rtt_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        broker_ok = h_resp.status_code == 200
        checks.append({"name": "broker_reachability", "passed": broker_ok, "detail": f"HTTP {h_resp.status_code}, RTT={rtt_ms}ms"})
        logs.append(f"[ping] GET {self.config.broker_url}/api/health -> HTTP {h_resp.status_code} ({rtt_ms} ms)")

        net = check_tailscale_health(
            peer_ip=self.config.peer_tailscale_ip,
            allow_loopback_dev=not self.config.requires_tailscale_check,
        )
        checks.append({"name": "network_baseline", "passed": net.public_route_preserved, "detail": f"mode={self.config.network_mode}, link={net.link_mode}"})
        logs.append(f"[network] mode={self.config.network_mode}, link={net.link_mode}, public_route_preserved={net.public_route_preserved}")

        env = probe_host_environment(self.config.local_root, self.config.worktrees_dir)
        checks.append({"name": "local_root_writable", "passed": env["local_root_writable"], "detail": f"{env['local_root']} (free {env['disk_free_mb']} MB)"})
        checks.append({"name": "worktree_rewrite", "passed": env["worktree_rewrite"], "detail": env["worktree_rewrite_detail"]})
        logs.append(f"[storage] root={env['local_root']} writable={env['local_root_writable']} free={env['disk_free_mb']}MB")
        logs.append(f"[storage] rewrite an existing file in the worktree directory: {env['worktree_rewrite_detail']}")
        passed = all(c["passed"] for c in checks)
        return passed

    async def _diag_probe(self, diag: dict[str, Any], result: DiagnosticResult) -> bool:
        target_agent = diag.get("agent_id")
        checks = result.checks
        logs = result.logs
        env = probe_host_environment(self.config.local_root, self.config.worktrees_dir)
        checks.append({"name": "git_available", "passed": env["git_available"], "detail": env["git_version"] or "git missing"})
        checks.append({"name": "local_root_writable", "passed": env["local_root_writable"], "detail": env["local_root"]})
        checks.append({"name": "worktree_rewrite", "passed": env["worktree_rewrite"], "detail": env["worktree_rewrite_detail"]})
        logs.append(f"[env] os={env['host_os']} python={env['python']} git={env['git_version']}")

        discovered = await asyncio.to_thread(discover_host_tools)
        if hasattr(self, "_reregister_due"):
            self._reregister_due = True
        avail_names = [t["name"] for t in discovered if t["available"]]
        logs.append(f"[discovery] available CLIs: {', '.join(avail_names) or 'none'}")

        targets = (
            {target_agent: self.adapters[target_agent]}
            if target_agent and target_agent in self.adapters
            else self.adapters
        )
        if target_agent and target_agent not in self.adapters:
            checks.append({"name": f"executor:{target_agent}", "passed": False, "detail": "Executor not loaded on this node"})
            logs.append(f"[probe] target worker '{target_agent}' not loaded on node '{self.config.node_id}'")
        else:
            for wid, adp in targets.items():
                prof = await adp.probe()
                ok = prof.health == "READY"
                checks.append({"name": f"executor:{wid}", "passed": ok, "detail": f"{prof.health} ({prof.health_detail})"})
                logs.append(f"[probe] {wid} ({prof.executor_type}/{prof.adapter_mode}): {prof.health} - {prof.health_detail}")
        passed = all(c["passed"] for c in checks)
        return passed

    async def _diag_smoke_test(self, diag: dict[str, Any], result: DiagnosticResult) -> bool:
        diag_id = diag["diag_id"]
        target_agent = diag.get("agent_id")
        checks = result.checks
        logs = result.logs
        with tempfile.TemporaryDirectory(prefix="ma-node-smoke-") as tmp:
            tmp_dir = Path(tmp)
            wt_dir = tmp_dir / "wt"
            art_dir = tmp_dir / "art"
            wt_dir.mkdir(parents=True, exist_ok=True)
            art_dir.mkdir(parents=True, exist_ok=True)

            git_init = self.workspace.init_smoke_repo(wt_dir)
            git_ok = git_init.returncode == 0
            checks.append({"name": "sandbox_git_init", "passed": git_ok, "detail": "Temporary git sandbox ready" if git_ok else git_init.stderr.strip()})
            logs.append(f"[smoke] git init exit={git_init.returncode}")

            harness_out = await self.harness.run_checks(
                project_id="_diag",
                task_id=diag_id,
                attempt_no=1,
                worktree_path=wt_dir,
                commands=[{"name": "python-smoke", "cmd": f'"{sys.executable}" -c "print(\'MA_DIAG_OK\')"', "required": True, "timeout_sec": 30}],
            )
            checks.append(
                {
                    "name": "verification_harness",
                    "passed": harness_out.all_required_passed,
                    "detail": harness_out.results[0]["output_tail"].strip() if harness_out.results else "no output",
                }
            )
            logs.append(f"[harness] passed={harness_out.all_required_passed} output={harness_out.results[0]['output_tail'].strip() if harness_out.results else ''}")

            adp = self.adapters.get(target_agent) if target_agent else None
            if adp is None and self.adapters:
                adp = self.adapters.get("local-mock-1") or next(iter(self.adapters.values()))
            if adp is not None:
                prof = await adp.probe()
                if prof.health == "READY":
                    prompt_file = art_dir / "prompt.md"
                    prompt_file.write_text("# Diagnostic Smoke Test\nRespond cleanly and do not break workspace.\n", encoding="utf-8")
                    out_summary = art_dir / "executor-summary.json"
                    inv = ExecutionInvocation(
                        task_id=diag_id,
                        attempt_no=1,
                        lease_id=f"diag-{diag_id}",
                        worktree_path=wt_dir,
                        prompt_file=prompt_file,
                        output_summary_path=out_summary,
                        artifact_dir=art_dir,
                        sandbox_mode="read-only",
                        timeout_sec=45,
                        title=f"Diagnostic smoke test ({adp.agent_id})",
                    )
                    handle = await adp.start(inv)
                    async for ev in adp.stream_events(handle):
                        logs.append(f"[adapter:{adp.agent_id}] {ev.kind}: {ev.message}")
                    summary = await adp.collect_summary(handle)
                    adp_ok = summary.executor_status == "SUCCESS"
                    checks.append({"name": f"adapter_dry_run:{adp.agent_id}", "passed": adp_ok, "detail": f"{summary.executor_status}: {summary.summary[:160]}"})
                else:
                    checks.append({"name": f"adapter_dry_run:{adp.agent_id}", "passed": False, "detail": f"{prof.health}: {prof.health_detail}"})
                    logs.append(f"[adapter:{adp.agent_id}] skipped dry-run because health={prof.health} ({prof.health_detail})")
        passed = all(c["passed"] for c in checks)
        return passed

    async def _diag_brain_session(self, diag: dict[str, Any], result: DiagnosticResult) -> bool:
        state = await supervise_brain(
            diag["payload"], local_root=self.config.local_root, broker_url=self.config.broker_url,
        )
        result.extra.update(state)
        passed = state["driver_state"] in ("RUNNING", "STOPPED")
        result.checks.append({"name": "brain_session", "passed": passed, "detail": state["driver_detail"]})
        return passed

    async def _prepared_unless_stopped(self, brain_id: str, work: Coroutine[Any, Any, Any], stop: asyncio.Event) -> Any:
        """The result of preparing a turn, or None once the operator stops it. The preparation is not cut off then, since
        a checkout may be changing the code copy: it ends by itself, and the Brain's next turn waits for it."""
        async def in_turn(before: asyncio.Task[Any] | None) -> Any:
            if before is not None:
                await asyncio.wait({before})
            return await work

        preparing = asyncio.create_task(in_turn(self._preparing_turns.get(brain_id)), name="prepare_turn")
        self._preparing_turns[brain_id] = preparing
        self._background_tasks.add(preparing)
        preparing.add_done_callback(self._background_tasks.discard)
        stopping = asyncio.create_task(stop.wait())
        try:
            await asyncio.wait({preparing, stopping}, return_when=asyncio.FIRST_COMPLETED)
            if not stop.is_set():
                return preparing.result()
            # Nobody waits for it any more; without this its error would be logged as lost.
            preparing.add_done_callback(lambda done: done.cancelled() or done.exception())
            return None
        except asyncio.CancelledError:
            preparing.cancel()
            raise
        finally:
            stopping.cancel()

    async def _diag_brain_turn(self, diag: dict[str, Any], result: DiagnosticResult) -> bool:
        """Run one event-driven turn with the Brain Agent's CLI."""
        payload = diag.get("payload") or {}
        stop = self._turn_stops.setdefault(diag["diag_id"], asyncio.Event())
        try:
            return await self._run_turn(diag, payload, result, stop)
        finally:
            self._turn_stops.pop(diag["diag_id"], None)

    async def _run_turn(
        self, diag: dict[str, Any], payload: dict[str, Any], result: DiagnosticResult, stop: asyncio.Event,
    ) -> bool:
        adapter = self.adapters.get(diag.get("agent_id") or "")
        if adapter is None:
            state = {"turn_state": "FAILED", "turn_detail": f"Agent '{diag.get('agent_id')}' is not on this node",
                     "session_id": payload.get("session_id")}
        else:
            transcript = TurnTranscript()
            try:
                prepared = await self._prepared_unless_stopped(
                    str(payload.get("brain_id") or ""), self._prepare_turn(diag["diag_id"], payload, adapter, transcript), stop,
                )
            except _CodeReadyUnconfirmed as exc:
                result.extra.update(turn_state="FAILED", turn_detail=str(exc), session_id=payload.get("session_id"),
                                    **transcript.fields(finished=True))
                result.checks.append({"name": "brain_turn", "passed": False, "detail": str(exc)})
                return False
            if prepared is None:
                result.extra.update(stopped_result(payload.get("session_id"), transcript))
                result.checks.append({"name": "brain_turn", "passed": True, "detail": result.extra["turn_detail"]})
                return True
            payload, review_dirs = prepared
            told: list[str] = []
            pictures: tuple[Path, ...] = ()
            files = None
            if payload.get("files") and BRAIN_ID_PATTERN.fullmatch(str(payload.get("brain_id") or "")):
                fetching = asyncio.create_task(self._prepare_turn_files(diag["diag_id"], payload, transcript))
                stopping = asyncio.create_task(stop.wait())
                try:
                    await asyncio.wait({fetching, stopping}, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    stopping.cancel()
                    if not fetching.done():  # a stop: half a file is of no use to anybody
                        fetching.cancel()
                        await asyncio.wait({fetching})
                if not fetching.cancelled():
                    payload, pictures, told = fetching.result()
                    files = files_dir(self.config.local_root, payload["brain_id"])
            reporter = asyncio.create_task(self._report_progress(diag["diag_id"], transcript))
            try:
                try:
                    skills = await self._fetch_skills(payload.get("skills") or [])
                except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError, KeyError) as exc:
                    raise SkillsNotFetched(english(msg("skills.not_fetched", error=str(exc)[:200]))) from exc
                state = await run_brain_turn(
                    payload, adapter, local_root=self.config.local_root, broker_url=self.config.broker_url,
                    transcript=transcript, review_dirs=review_dirs, stop=stop, pictures=pictures, files=files, skills=skills,
                )
            except SkillsNotFetched as exc:
                state = {"turn_state": "FAILED", "turn_detail": str(exc), "session_id": payload.get("session_id")}
            finally:
                reporter.cancel()
                await asyncio.gather(reporter, return_exceptions=True)
            if told:
                state["files_told"] = told
            quota = state.get("quota")
            if quota and not quota["resets_at"]:
                quota["resets_at"] = self._exhausted_window_reset(adapter)
            # The turn used quota (and a Claude turn reported it): send the Broker a fresh account (B97).
            self._queue_account_probe(adapter, after_task=True)
        result.extra.update(state)
        passed = state["turn_state"] in ("IDLE", "STOPPED")
        result.checks.append({"name": "brain_turn", "passed": passed, "detail": state["turn_detail"]})
        return passed

    async def _prepare_turn(
        self, diag_id: str, payload: dict[str, Any], adapter: Any, transcript: TurnTranscript,
    ) -> tuple[dict[str, Any], tuple[Path, ...]]:
        """The code a turn reads and the changes it reviews, within one time limit and one fetch per project."""
        deadline = time.monotonic() + TURN_REVIEW_FETCH_SEC
        fetched: set[str] = set()
        code_dirs: tuple[Path, ...] = ()
        review_dirs: tuple[Path, ...] = ()
        brain_id = str(payload.get("brain_id") or "")
        review_files: Path | None = None
        if BRAIN_ID_PATTERN.fullmatch(brain_id):
            # Every turn, whatever its CLI and whether it reviews: files of an earlier turn must not pass as current.
            if await asyncio.to_thread(self.workspace.clear_review_files, brain_id):
                review_files = self.workspace.review_files_path(brain_id)
            else:
                print(f"[ma-worker] Could not delete the old review files of Brain {brain_id}", flush=True)
        if payload.get("cli") == "agy":
            payload = {**payload, "prompt": f"{payload.get('prompt') or ''}\n{AGY_TURN_NOTE}"}
        if isinstance(payload.get("code"), list) and BRAIN_ID_PATTERN.fullmatch(brain_id):
            payload, code_dirs = await self._prepare_turn_code(
                diag_id, payload, adapter, transcript, deadline=deadline, fetched=fetched,
            )
        if payload.get("review"):
            payload, review_dirs = await self._prepare_turn_review(
                diag_id, payload, adapter, deadline=deadline, fetched=fetched, review_files=review_files,
            )
        return payload, tuple(dict.fromkeys((*code_dirs, *review_dirs)))

    async def _prepare_turn_files(
        self, diag_id: str, payload: dict[str, Any], transcript: TurnTranscript,
    ) -> tuple[dict[str, Any], tuple[Path, ...], list[str]]:
        """F84: the payload with what the prompt says of the operator's files, the pictures that go with it, and the files
        the session is told of. A session hears of a file once, or again when it had been deleted here meanwhile."""
        items = payload["files"]
        paths, came, missing = await fetch_turn_files(self, diag_id, payload["brain_id"], items)
        now = [item for item in items if item["new"] or item["file_id"] in came]
        earlier = [item for item in items if item not in now and item["file_id"] in paths]
        for item in now:
            if item["file_id"] in missing:
                note = msg("brain.file_missing", name=item["name"], reason=missing[item["file_id"]])
                transcript.step(english(note), note)
        shown = payload.get("cli") == "codex"
        return (
            {**payload, "prompt": f"{payload.get('prompt') or ''}{files_prompt(now, paths, missing, shown=shown)}",
             "earlier_files": files_prompt(earlier, paths, {}, shown=False)},
            tuple(paths[item["file_id"]] for item in now if item["show"] and item["file_id"] in paths) if shown else (),
            [item["file_id"] for item in now if item["file_id"] in paths],
        )

    async def _prepare_turn_code(
        self, diag_id: str, payload: dict[str, Any], adapter: Any, transcript: TurnTranscript, *, deadline: float,
        fetched: set[str],
    ) -> tuple[dict[str, Any], tuple[Path, ...]]:
        """Check out the integration commit the Broker pinned for each project of the turn, and tell the Broker which
        are ready: it refuses new tasks for the others. Only uncertain dispatch permission stops the turn.

        Only the fetch may outlive its time limit, and it touches no copy. The checkout ends at the limit by itself and
        is awaited, so nothing changes a copy once it is given to the Brain or deleted.
        """
        started = time.monotonic()
        brain_id = payload["brain_id"]
        items = [item for item in payload["code"] if BRAIN_ID_PATTERN.fullmatch(str(item["project_id"]))]
        await asyncio.to_thread(self.workspace.drop_code_copies, brain_id, payload.get("project_ids") or [])
        copies: dict[str, Path] = {}
        missing: dict[str, Any] = {}  # why, as a message or plain text
        for item in items:
            project_id, commit = item["project_id"], str(item["integration_commit"])
            try:
                if not _COMMIT.fullmatch(commit) or not await self.workspace.fetch_for_code(
                    project_id, item["git_remote_path"], commit, fetched, deadline=deadline,
                ):
                    missing[project_id] = msg("brain.code_no_commit", commit=commit)
                    continue
                copy = await self.workspace.refresh_code_copy(brain_id, project_id, commit, deadline=deadline)
                if isinstance(adapter, CodexCliAdapter):
                    file = await asyncio.to_thread(self.workspace.a_tracked_file, copy)
                    if not await asyncio.to_thread(
                        codex_sandbox_reads_file, adapter.codex_bin, Path(str(payload["workdir"])).expanduser(),
                        self.config.repos_dir.resolve() / project_id / ".git", file,
                        max(1.0, min(30.0, deadline - time.monotonic())),
                    ):
                        missing[project_id] = msg("brain.code_sandbox")
                        continue
                copies[project_id] = copy
            except TimeoutError:
                missing[project_id] = msg("brain.code_timeout")
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                missing[project_id] = self._code_failure(exc, self.workspace.code_copy_path(brain_id, project_id))
        clear_confirmed = True
        if copies:
            ready = {item["project_id"]: item["integration_commit"] for item in items if item["project_id"] in copies}
            try:
                await self._report_turn_ready(diag_id, {"code_ready": ready})
            except httpx.HTTPError as exc:
                detail = f"HTTP {exc.response.status_code}" if isinstance(exc, httpx.HTTPStatusError) else type(exc).__name__
                missing.update(dict.fromkeys(copies, msg("brain.code_unreported", detail=detail)))
                copies = {}
                # The report may have arrived and only its answer was lost.
                for attempt in range(3):
                    try:
                        await self._report_turn_ready(diag_id, {"code_ready": {}})
                        break
                    except httpx.HTTPError:
                        if attempt < 2:
                            await asyncio.sleep(0.2 * (attempt + 1))
                else:
                    clear_confirmed = False
        for project_id, reason in missing.items():
            if not await asyncio.to_thread(self.workspace.remove_code_copy, brain_id, project_id):
                missing[project_id] = reason = msg("brain.code_left", reason=reason)
            note = msg("brain.code_missing", project=project_id, reason=reason)
            transcript.step(english(note), note)
            line = f"[ma-worker] {english(note)}"
            try:
                print(line, flush=True)
            except UnicodeEncodeError:
                print(line.encode("ascii", "backslashreplace").decode("ascii"), flush=True)
        if not clear_confirmed:
            raise _CodeReadyUnconfirmed("The Broker did not confirm clearing code_ready after 3 attempts. CLI not started.")
        # AGY reads the copies with its file tools and runs no git, so it never gets the repository cache.
        agy = payload.get("cli") == "agy"
        git_dirs = {} if agy else {
            project_id: self.config.repos_dir.resolve() / project_id / ".git" for project_id in copies
        }
        prompt = str(payload.get("prompt") or "")
        if items:
            reasons = {project_id: english(reason) for project_id, reason in missing.items()}
            prompt += "\n" + code_prompt(items, copies, git_dirs, reasons, resumed=bool(payload.get("session_id")))
        return {
            **payload, "prompt": prompt,
            "timeout_sec": max(60, int(payload.get("timeout_sec") or 900) - int(time.monotonic() - started)),
        }, tuple((copies if agy else git_dirs).values())

    def _code_failure(self, exc: Exception, copy: Path) -> str:
        """A git or file error for the prompt and the chat: one line, without credentials or the copy's path."""
        text = str(exc) or type(exc).__name__
        for path in (str(copy), copy.as_posix()):
            text = text.replace(path, "<copy>")
        text = re.sub(r"://[^/\s@]+@", "://", redact_secrets(text, [self._worker_token]))
        return " ".join(text.split())[:300]

    async def _report_turn_ready(self, diag_id: str, ready: dict[str, Any]) -> None:
        """Tell the Broker, before the CLI starts, what this turn really has. Raises httpx.HTTPError."""
        async with self._broker_client(10.0) as client:
            response = await self._post_signed(
                client, f"/api/v1/worker/diagnostics/{diag_id}/progress", ready, accepted_status=(404, 409),
            )
        response.raise_for_status()

    async def _prepare_turn_review(
        self, diag_id: str, payload: dict[str, Any], adapter: Any, *, deadline: float | None = None,
        fetched: set[str] | None = None, review_files: Path | None = None,
    ) -> tuple[dict[str, Any], tuple[Path, ...]]:
        """B149: fetch the changes this turn may review and tell the Broker which ones are here, so it lets the Brain
        merge only those. AGY gets them as files in `review_files`, an empty directory (None: not available). A failure
        never fails the turn: the Brain can still plan and answer."""
        items = payload["review"]
        started = time.monotonic()
        deadline = started + TURN_REVIEW_FETCH_SEC if deadline is None else deadline
        fetched = set() if fetched is None else fetched
        dirs: dict[str, Path] = {}
        ready: set[str] = set()
        agy = payload.get("cli") == "agy"
        files: dict[tuple[str, str], tuple[Path, int]] = {}
        projects = dict.fromkeys(item["project_id"] for item in items)
        for project_id in () if agy and review_files is None else projects:
            own = [item for item in items if item["project_id"] == project_id]
            try:
                async with asyncio.timeout(max(1.0, deadline - time.monotonic())):
                    dirs[project_id], found = await self.workspace.fetch_for_review(
                        project_id, own[0]["git_remote_path"], own, fetched,
                    )
                    if found and isinstance(adapter, CodexCliAdapter) and not await asyncio.to_thread(
                        codex_sandbox_reads_commits, adapter.codex_bin, Path(str(payload["workdir"])).expanduser(),
                        dirs[project_id], sorted(found),
                    ):
                        raise RuntimeError("Codex's sandbox cannot read the repository cache")
                if agy:
                    await self._write_review_files(review_files, own, found, files, deadline=deadline)
                ready |= found
            except (TimeoutError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
                print(f"[ma-worker] Could not fetch {project_id} for the Brain's review: {exc or type(exc).__name__}",
                      flush=True)
        if agy:
            # The Broker allows merges by commit, so every task with that commit must have its file.
            ready -= {item["head"] for item in items if (item["project_id"], item["task_id"]) not in files}
        if ready:
            try:
                await self._report_turn_ready(diag_id, {"review_ready": sorted(ready)})
            except httpx.HTTPError as exc:
                print(f"[ma-worker] Could not report the fetched review commits: {exc}", flush=True)
                ready = set()  # the Broker will not let the Brain merge them, so do not tell it otherwise
        spent = int(time.monotonic() - started)
        return {
            **payload,
            "prompt": f"{payload.get('prompt') or ''}\n{review_prompt(items, dirs, ready, files if agy else None)}",
            "timeout_sec": max(60, int(payload.get("timeout_sec") or 900) - spent),
        }, ((review_files,) if ready else ()) if agy else tuple(dirs.values())

    async def _write_review_files(
        self, directory: Path, items: list[dict[str, Any]], found: set[str],
        files: dict[tuple[str, str], tuple[Path, int]], *, deadline: float,
    ) -> None:
        """Write one file per change of a project that is `found`, adding the complete ones to `files`. What waits for
        the operator is not written: the Brain does not review it."""
        for item in items:
            if item.get("with_operator") or item["head"] not in found:
                continue
            # The number keeps names apart; nothing of the task ID can lead out of the directory.
            name = re.sub(r"[^A-Za-z0-9_-]+", "_", item["task_id"])[:60]
            target = directory / f"{len(files) + 1:02d}-{name}.diff"
            try:
                count = await self.workspace.write_review_file(
                    item["project_id"], target, item["base"], item["head"], deadline=deadline,
                )
                files[item["project_id"], item["task_id"]] = (target, count)
            except (TimeoutError, OSError, subprocess.SubprocessError) as exc:
                print(f"[ma-worker] Could not write the review file of {item['task_id']}: {type(exc).__name__}", flush=True)

    async def _report_progress(
        self, diag_id: str, source: TurnTranscript | InstallSteps, interval_sec: float | None = None,
    ) -> None:
        """F55: send a running turn's latest steps, or an installation's, every few seconds, when they changed. Best
        effort: a refusal (404 from an older Broker, 409 once the turn is over, any other 4xx but 408 and 429) stops the
        reports; other failures retry next time."""
        sent = 0
        path = f"/api/v1/worker/diagnostics/{diag_id}/progress"
        async with self._broker_client(10.0) as client:
            while True:
                await asyncio.sleep(interval_sec or TURN_PROGRESS_INTERVAL_SEC)
                version = source.version
                if version == sent:
                    continue
                try:
                    response = await self._post_signed(client, path, source.live(), accepted_status=(404, 409))
                except httpx.HTTPError:
                    continue
                if 400 <= response.status_code < 500 and response.status_code not in (408, 429):
                    return
                if response.is_success:
                    sent = version

    async def _diag_provision_brain(self, diag: dict[str, Any], result: DiagnosticResult) -> bool:
        target_agent = diag.get("agent_id")
        checks = result.checks
        logs = result.logs
        extra_result = result.extra
        payload = diag.get("payload") or {}
        cli_hint = str(payload.get("cli_type") or "").lower()
        adp = self.adapters.get(target_agent) if target_agent else None
        if not cli_hint and adp is not None:
            cli_hint = (await adp.probe()).executor_type
            if cli_hint == "claude_code" or (
                isinstance(adp, CustomCliAdapter)
                and "claude" in (adp.probe_binary or adp.command_template).lower()
            ):
                cli_hint = "claude"
        provisioned = await asyncio.to_thread(
            provision_brain,
            cli_type=cli_hint,
            broker_url=str(payload.get("broker_url") or self.config.broker_url),
            scope=str(payload.get("scope") or "user"),
            project_dir=str(payload.get("project_dir") or "") or None,
            brain_id=str(payload.get("brain_id") or "") or None,
            brain_token=str(payload.get("brain_token") or "") or None,
            gateway_url=str(payload.get("gateway_url") or "") or None,
            local_root=self.config.local_root,
        )
        checks.extend(provisioned.checks)
        logs.extend(provisioned.logs)
        if provisioned.registered_command:
            logs.insert(0, f"[provision] registered command: {provisioned.registered_command}")
            extra_result["registered_command"] = provisioned.registered_command
            extra_result["config_location"] = provisioned.config_location
        passed = provisioned.passed
        return passed

    async def _diag_unprovision_brain(self, diag: dict[str, Any], result: DiagnosticResult) -> bool:
        """B178: the operator revoked a Brain that was activated on this machine."""
        payload = diag.get("payload") or {}
        if BRAIN_ID_PATTERN.fullmatch(str(payload.get("brain_id") or "")):
            await asyncio.to_thread(shutil.rmtree, files_dir(self.config.local_root, payload["brain_id"]), ignore_errors=True)
        removed = await asyncio.to_thread(
            remove_brain_registration, brain_id=str(payload.get("brain_id") or ""),
            registrations=payload.get("registrations") or [], local_root=self.config.local_root,
        )
        result.checks.extend(removed.checks)
        result.logs.extend(f"[unprovision] {check['detail']}" for check in removed.checks)
        return removed.passed

    async def _diag_probe_env(self, diag: dict[str, Any], result: DiagnosticResult) -> bool:
        checks = result.checks
        logs = result.logs
        env_payload = (diag.get("payload") or {}).get("env") or {}
        probe_res = await _on_a_thread_of_its_own(lambda: probe_env_from_worker(env_payload))
        passed = bool(probe_res.get("ok"))
        checks.append(
            {
                "name": "worker_env_dial",
                "passed": passed,
                "detail": probe_res.get("detail", ""),
                "probe": probe_res,
            }
        )
        logs.append(f"[probe_env] node={self.config.node_id} env={probe_res.get('env_id')} ok={passed} rtt={probe_res.get('latency_ms')}ms: {probe_res.get('detail')}")
        return passed

    async def _diag_exec_env(self, diag: dict[str, Any], result: DiagnosticResult) -> bool:
        checks = result.checks
        logs = result.logs
        from ma_worker.env_mcp import execute_on_env_from_worker

        pl = diag.get("payload") or {}
        env_payload = pl.get("env") or {}

        def run() -> dict[str, Any]:
            # The Broker counts from when it handed the command out, which was after `asked_at`. One that starts too late
            # (a slow connection, a busy Worker) could still run when nobody holds the Env's lock for it any more.
            if time.monotonic() - diag.get("asked_at", time.monotonic()) > RELAY_START_SEC:
                return {
                    "ok": False, "env_id": env_payload.get("id") or "", "ran": "no",
                    "error": f"The command was not run: it reached node '{self.config.node_id}' too late.",
                }
            return execute_on_env_from_worker(
                env_payload, str(pl.get("command") or ""), permission=str(pl.get("permission") or "inspect-only"),
                timeout_sec=relay_command_sec(pl.get("timeout_sec")),
            )

        exec_res = await _on_a_thread_of_its_own(run)
        passed = bool(exec_res.get("ok"))
        checks.append(
            {
                "name": "worker_env_exec",
                "passed": passed,
                "detail": f"exit={exec_res.get('exit_code')}",
                "exec_result": exec_res,
            }
        )
        logs.append(f"[exec_env] node={self.config.node_id} env={exec_res.get('env_id')} ok={passed} exit={exec_res.get('exit_code')}")
        return passed

    async def _diag_remove_instructions(self, diag: dict[str, Any], result: DiagnosticResult) -> bool:
        """Remove the topology block an older version wrote into an instruction file (the operator asked for it)."""
        path = str((diag.get("payload") or {}).get("path") or "")
        try:
            done, detail = await asyncio.to_thread(remove_instruction_block, path)
        except OSError as exc:
            done, detail = False, f"{path}: {exc}"
        result.checks.append({"name": "remove_instructions", "passed": done, "detail": detail})
        result.logs.append(f"[remove_instructions] {detail}")
        return done

    async def _diag_write_instructions(self, diag: dict[str, Any], result: DiagnosticResult) -> bool:
        """Write the canvas topology into a Brain's instruction file in its working directory (U5). Only a Broker
        older than session delivery asks for this.

        The Broker side fills directory, file name and content from its own state; the Worker still re-checks them
        (absolute existing directory, plain .md name, never a checked-in file).
        """
        payload = diag.get("payload") or {}
        directory = str(payload.get("directory") or "")
        filename = str(payload.get("filename") or "")
        markdown = str(payload.get("markdown") or "")
        if not directory or not markdown:
            result.checks.append({"name": "write_instructions", "passed": False, "detail": "directory and markdown are required"})
            return False
        delivery = await asyncio.to_thread(write_instruction_file, Path(directory), filename, markdown)
        detail = f"{delivery.path}: {delivery.reason}" if delivery.path else delivery.reason
        result.checks.append({"name": "write_instructions", "passed": delivery.written, "detail": detail})
        result.logs.append(f"[write_instructions] {detail}")
        if delivery.path:
            result.extra["path"] = str(delivery.path)
        return delivery.written

    async def _diag_provision_env_mcp(self, diag: dict[str, Any], result: DiagnosticResult) -> bool:
        checks = result.checks
        logs = result.logs
        action = str((diag.get("payload") or {}).get("action") or "provision")
        if action == "clear_globals":
            # B63: operator-triggered only; removes nothing but the Worker's own `ma-env` entries.
            c_checks, c_logs = await asyncio.to_thread(self._clear_env_mcp_globals)
            checks.extend(c_checks)
            logs.extend(c_logs)
            return all(c["passed"] for c in checks)
        if action != "provision":
            checks.append({"name": "env_mcp", "passed": False, "detail": f"Unknown action: {action}"})
            return False
        p_checks, p_logs = self._provision_env_mcp_for_local_clis(force=True)
        checks.extend(self._per_task_env_mcp_checks())
        checks.extend(p_checks)
        if not checks:
            checks.append({"name": "env_mcp", "passed": True, "detail": "No local CLIs needed provisioning"})
        logs.extend(p_logs)
        if any(isinstance(adp, AgyCliOrSdkAdapter) for adp in self.adapters.values()):
            result.extra["notes"] = [AGY_ENV_MCP_GLOBAL_NOTE]
        passed = all(c["passed"] for c in checks)
        return passed

    async def _diag_verify_merge(self, diag: dict[str, Any], result: DiagnosticResult) -> bool:
        checks = result.checks
        logs = result.logs
        extra_result = result.extra
        passed, merge_checks, extra = await self._verify_merge(diag.get("payload") or {})
        checks.extend(merge_checks)
        extra_result.update(extra)
        logs.extend(f"[verify_merge] {c['name']}: exit {c['exit_code']}" for c in merge_checks)
        return passed
