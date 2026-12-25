"""Unit tests for ma_core and ma_network."""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import chdir
from pathlib import Path

from ma_core.events import JsonlEventLedger, build_audit_event
from ma_core.schemas import SchemaValidationError, validate_payload
from ma_core.security import (
    SECRET_PATTERNS,
    SecretResolutionError,
    redact_secrets,
    resolve_secret_ref,
    sign_hmac_headers,
    verify_hmac_headers,
)
from ma_network.acl_and_routing_gen import (
    generate_internal_ca_and_node_cert,
    generate_private_subnet_routing_rules,
    generate_tailscale_acl,
)
from ma_network.tailscale_doctor import check_tailscale_health


class MaCoreTests(unittest.TestCase):
    def test_secret_ref_and_redaction(self) -> None:
        os.environ["MA_TEST_SECRET"] = "dummy-env-secret-value"
        try:
            self.assertEqual(resolve_secret_ref("env:MA_TEST_SECRET"), "dummy-env-secret-value")
            with self.assertRaises(SecretResolutionError):
                resolve_secret_ref("env:NON_EXISTENT_VAR_999")
            fake_key = "sk-" + "ant-testvalue1234567890"  # split: secret scanners read this file too
            redacted = redact_secrets("Authorization: Bearer supersecretvalue12345 and " + fake_key)
            self.assertNotIn("supersecretvalue12345", redacted)
            self.assertNotIn(fake_key, redacted)
        finally:
            os.environ.pop("MA_TEST_SECRET", None)

    def test_secret_scan_and_redaction_flag_credential_literals(self) -> None:
        # Build the assignments at runtime so the fixtures don't trip the diff scan.
        for prefix, value in (
            ("token = ", '"abcd1234efgh5678"'),
            ("API_KEY: ", "'sk_live_xxxxxxxxxxxx'"),
            ("secret = ", "abcd1234efgh5678"),
            ("password: ", "abcd1234-efgh.5678"),
            ("token = ", "123456789012"),
        ):
            assignment = prefix + value
            with self.subTest(assignment=assignment):
                self.assertTrue(any(pattern.search(assignment) for pattern in SECRET_PATTERNS))
                self.assertEqual(redact_secrets(assignment), "[REDACTED_SECRET]")

    def test_secret_scan_and_redaction_preserve_code_expressions(self) -> None:
        for assignment in (
            'token = request.headers.get("authorization", "").strip()',
            'token = self.sched.create_pairing_token(label="worker")["token"]',
            "secret = resolve_secret_ref(ref)",
            "password=args.password_file",
            "password = settings2.password_file",
            "token = get_token_v2 (ref)",
            'token = cached_tokens2 ["worker"]',
            "token = default_token",
        ):
            with self.subTest(assignment=assignment):
                self.assertFalse(any(pattern.search(assignment) for pattern in SECRET_PATTERNS))
                self.assertEqual(redact_secrets(assignment), assignment)

    def test_hmac_anti_replay(self) -> None:
        secret = "hmac-secret-123"
        body = b'{"ok":true}'
        headers = sign_hmac_headers(secret, "POST", "/api/v1/worker/claim", body, timestamp=1_700_000_000)

        ok, msg = verify_hmac_headers(
            secret,
            "POST",
            "/api/v1/worker/claim",
            body,
            headers["X-MA-Timestamp"],
            headers["X-MA-Signature"],
            now=1_700_000_020,
        )
        self.assertTrue(ok, msg)

        # Replay outside ±60s must fail
        ok_old, _ = verify_hmac_headers(
            secret,
            "POST",
            "/api/v1/worker/claim",
            body,
            headers["X-MA-Timestamp"],
            headers["X-MA-Signature"],
            now=1_700_000_200,
        )
        self.assertFalse(ok_old)

        # Body tampering must fail
        ok_tamper, _ = verify_hmac_headers(
            secret,
            "POST",
            "/api/v1/worker/claim",
            b'{"ok":false}',
            headers["X-MA-Timestamp"],
            headers["X-MA-Signature"],
            now=1_700_000_010,
        )
        self.assertFalse(ok_tamper)

    def test_schema_validation_and_jsonl_ledger(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = JsonlEventLedger(Path(tmp))
            evt = build_audit_event(
                event_type="run.started",
                severity="INFO",
                project_id="demo-proj",
                actor_kind="broker",
                actor_id="scheduler",
                summary="Started demo run",
            )
            log_file = ledger.append(evt)
            self.assertTrue(log_file.is_file())
            parsed = json.loads(log_file.read_text(encoding="utf-8").splitlines()[0])
            self.assertEqual(parsed["project_id"], "demo-proj")

            with self.assertRaises(SchemaValidationError):
                validate_payload("project.schema.json", {"schema_version": "1.0"})


class MaNetworkTests(unittest.TestCase):
    def test_tailscale_doctor_blocks_exit_node_and_accept_dns(self) -> None:
        def bad_runner(cmd: list[str]) -> tuple[int, str, str]:
            if cmd[1] == "status":
                return (
                    0,
                    json.dumps(
                        {
                            "Self": {"TailscaleIPs": ["100.100.10.1"]},
                            "ExitNodeStatus": {"ID": "node-exit-1"},
                        }
                    ),
                    "",
                )
            if cmd[1] == "debug":
                return 0, json.dumps({"CorpDNS": True, "RouteAll": True, "ExitNodeID": "node-exit-1"}), ""
            return 0, "pong from 100.100.10.2 in 14.2ms", ""

        report = check_tailscale_health(peer_ip="100.100.10.2", runner=bad_runner)
        self.assertFalse(report.public_route_preserved)
        self.assertTrue(report.exit_node_active)
        self.assertTrue(report.accept_dns_enabled)
        self.assertTrue(report.accept_routes_enabled)
        self.assertIsNotNone(report.remediation)

    def test_tailscale_doctor_passes_clean_split_tunnel_direct(self) -> None:
        def clean_runner(cmd: list[str]) -> tuple[int, str, str]:
            if cmd[1] == "status":
                return 0, json.dumps({"Self": {"TailscaleIPs": ["100.100.10.1"]}}), ""
            if cmd[1] == "debug":
                return 0, json.dumps({"CorpDNS": False, "RouteAll": False, "ExitNodeID": ""}), ""
            return 0, "pong from 100.100.10.2 (1.2.3.4:41641) via UDP in 9.4ms", ""

        report = check_tailscale_health(peer_ip="100.100.10.2", runner=clean_runner)
        self.assertTrue(report.public_route_preserved)
        self.assertEqual(report.link_mode, "direct")
        self.assertAlmostEqual(report.rtt_ms or 0.0, 9.4)

    def test_tailscale_doctor_reports_relayed_peer_as_derp(self) -> None:
        # Real `tailscale ping` output (1.106.4, 2026-12-07): relayed pongs, then exit 1.
        relayed = (
            "pong from desktop (100.100.10.2) via DERP(sfo) in 543ms\n"
            "pong from desktop (100.100.10.2) via DERP(sfo) in 539ms\n"
        )

        def runner(cmd: list[str]) -> tuple[int, str, str]:
            if cmd[1:] == ["status", "--json"]:
                return 0, json.dumps({"Self": {"TailscaleIPs": ["100.100.10.1"]}}), ""
            if cmd[1] == "ping":
                return 1, relayed, "direct connection not established"
            return 0, json.dumps({"CorpDNS": False, "RouteAll": False}), ""

        report = check_tailscale_health(peer_ip="100.100.10.2", runner=runner)
        self.assertEqual((report.link_mode, report.rtt_ms), ("derp", 539.0))
        self.assertTrue(report.public_route_preserved)
        self.assertIn("DERP relay", " ".join(report.warnings))

        def silent(cmd: list[str]) -> tuple[int, str, str]:
            return (1, "", "timeout") if cmd[1] == "ping" else runner(cmd)

        report = check_tailscale_health(peer_ip="100.100.10.2", runner=silent)
        self.assertEqual(report.link_mode, "unreachable")

    def test_acl_routing_and_tls_generation(self) -> None:
        acl = generate_tailscale_acl(brain_port=8443)
        self.assertEqual(acl["acls"][0]["dst"], ["tag:ma-remote-brain:8443"])
        routing = generate_private_subnet_routing_rules()
        self.assertIn("IP-CIDR,100.64.0.0/10,DIRECT", routing["direct_cidr_rules"])

        with tempfile.TemporaryDirectory() as tmp:
            certs = generate_internal_ca_and_node_cert(Path(tmp), node_cn="brain", san_ips=["100.100.10.1"])
            for path in certs.values():
                self.assertTrue(path.is_file())
                self.assertGreater(path.stat().st_size, 100)


if __name__ == "__main__":
    unittest.main()


class ManagedProcessLongLineTests(unittest.TestCase):
    def test_readline_accepts_lines_longer_than_asyncio_default(self) -> None:
        import asyncio
        import sys

        from ma_worker.win_job import spawn_managed_process

        async def _run() -> int:
            managed = await spawn_managed_process(
                [sys.executable, "-c", "print('x' * 200000)"],
                cwd=Path(tempfile.gettempdir()),
            )
            line = await managed.proc.stdout.readline()
            await managed.proc.wait()
            return len(line.rstrip())

        self.assertEqual(asyncio.run(_run()), 200000)


    def test_windows_children_start_without_a_console_window(self) -> None:
        """B132: executors and verification commands get a hidden console, which what they start inherits."""
        import asyncio
        from unittest.mock import AsyncMock, patch

        from ma_worker import win_job

        started = AsyncMock(side_effect=OSError("not started"))
        with (
            patch.object(win_job, "IS_WINDOWS", True), patch.object(win_job, "NO_WINDOW", 0x08000000),
            patch.object(win_job.subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200, create=True),
            patch.object(win_job.asyncio, "create_subprocess_exec", started), self.assertRaises(OSError),
        ):
            asyncio.run(win_job.spawn_managed_process(["git"], cwd=Path(".")))
        self.assertEqual(started.call_args.kwargs["creationflags"], 0x08000200)


class AdapterStreamErrorReapsProcessTests(unittest.TestCase):
    """A read error mid-stream must kill the executor process, not leave it running unsupervised."""

    def test_stream_read_error_kills_executor_process(self) -> None:
        import asyncio
        import sys

        from ma_worker.adapters.agy_adapter import AgyCliOrSdkAdapter
        from ma_worker.adapters.base import ExecutionHandle, ExecutionInvocation
        from ma_worker.adapters.codex_adapter import CodexCliAdapter
        from ma_worker.adapters.custom_cli_adapter import CustomCliAdapter
        from ma_worker.win_job import spawn_managed_process

        adapters = [
            CodexCliAdapter(),
            AgyCliOrSdkAdapter(),
            CustomCliAdapter("local-custom-1", command_template="true"),
        ]

        async def _run(adapter) -> int | None:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                managed = await spawn_managed_process(
                    [sys.executable, "-c", "import time; time.sleep(60)"], cwd=root
                )

                async def _boom() -> bytes:
                    raise ValueError("Separator is found, but chunk is longer than limit")

                managed.proc.stdout.readline = _boom  # type: ignore[method-assign]
                inv = ExecutionInvocation(
                    task_id="t-reap", attempt_no=1, lease_id="l", worktree_path=root,
                    prompt_file=root / "p.md", output_summary_path=root / "s.json",
                    artifact_dir=root / "art", timeout_sec=60,
                )
                handle = ExecutionHandle(
                    execution_id="e", agent_id=adapter.agent_id, invocation=inv, backend_ref={"managed": managed}
                )
                adapter.current_load = 1
                with self.assertRaises(ValueError):
                    async for _ in adapter.stream_events(handle):
                        pass
                self.assertEqual(adapter.current_load, 0)
                return managed.proc.returncode

        for adapter in adapters:
            with self.subTest(adapter=type(adapter).__name__):
                self.assertIsNotNone(asyncio.run(_run(adapter)))


class ReportFindingsNormalizationTests(unittest.TestCase):
    """Executor-written findings with extra fields must not make the Worker drop a finished attempt."""

    def test_extra_fields_are_folded_into_a_schema_valid_report(self) -> None:
        from ma_worker.daemon import normalize_report_blockers, normalize_report_findings

        raw = [
            {
                "id": "F-1",
                "severity": "high",
                "file": "src/x.py",
                "line_start": "12",
                "message": "run cannot be removed",
                "root_cause": "no route",
                "suggested_fix": "add archive",
                "disposition": "archive",
            },
            {"severity": "BLOCKER", "description": "d" * 2000},
            "plain string finding",
        ]
        findings = normalize_report_findings(raw)
        blockers = normalize_report_blockers(["b" * 900, "", 3])
        self.assertEqual(findings[0], {
            "severity": "HIGH", "file": "src/x.py", "line_start": 12,
            "message": "run cannot be removed", "suggestion": "add archive",
        })
        self.assertEqual(findings[1]["severity"], "INFO")
        self.assertEqual(len(findings[1]["message"]), 1000)
        self.assertEqual(findings[2]["message"], "plain string finding")
        validate_payload(
            "task-report.schema.json",
            {
                "schema_version": "1.0", "project_id": "p1", "run_id": "r", "task_id": "t1", "attempt_no": 1,
                "idempotency_key": "k" * 16, "lease_id": "l", "agent_id": "w", "status": "SUCCESS",
                "started_at": "2026-12-04T00:00:00Z", "finished_at": "2026-12-04T00:00:01Z",
                "local_fix_rounds_used": 0,
                "git": {"base_commit": "a" * 40, "branch": "agent/p1/t1", "head_commit": "a" * 40, "pushed": False,
                        "changed_files": [], "diff_stats": {"files_changed": 0, "total_additions": 0, "total_deletions": 0}},
                "verification_results": [],
                "hygiene_checks": {"path_policy_passed": True, "path_violations": [], "secret_scan_passed": True,
                                   "secret_findings_count": 0, "diff_size_passed": True},
                "summary": "s", "review_findings": findings, "blockers": blockers, "artifacts": [],
            },
        )


class HeartbeatConflictCancelsExecutionTests(unittest.TestCase):
    """A heartbeat rejected with 409 (lease cancelled/expired/reassigned) must stop the running executor."""

    def test_409_heartbeat_cancels_the_active_handle(self) -> None:
        import asyncio

        import httpx

        from ma_core.config import WorkerConfig
        from ma_worker.adapters.base import ExecutionHandle, ExecutionInvocation
        from ma_worker.adapters.mock_adapter import MockAdapter
        from ma_worker.daemon import WorkerDaemon

        cancelled: list[str] = []

        class RecordingMock(MockAdapter):
            async def cancel(self, handle, reason):  # type: ignore[override]
                handle.cancelled = True
                cancelled.append(reason)

        def respond(request: httpx.Request) -> httpx.Response:
            status = 409 if request.url.path.endswith("/heartbeat") and "t-gone" in request.url.path else 200
            return httpx.Response(status, json={"detail": "lease cancelled"})

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = WorkerConfig(
                node_id="node-a", broker_url="http://broker.test", local_root=root,
                worker_token_ref="literal:tok", hmac_secret_ref="literal:hmac", allow_loopback_dev=True,
            )
            adapter = RecordingMock("mock-1")
            daemon = WorkerDaemon(cfg, adapters={"mock-1": adapter}, transport=httpx.MockTransport(respond))
            inv = ExecutionInvocation(
                task_id="t-gone", attempt_no=1, lease_id="l", worktree_path=root, prompt_file=root / "p.md",
                output_summary_path=root / "s.json", artifact_dir=root / "art",
            )
            for tid in ("t-gone", "t-live"):
                daemon._active_handles[tid] = ExecutionHandle(execution_id=tid, agent_id="mock-1", invocation=inv)

            asyncio.run(daemon._send_heartbeat("t-live", "l", "EXECUTING_AGENT"))
            self.assertEqual(cancelled, [])
            asyncio.run(daemon._send_heartbeat("t-gone", "l", "EXECUTING_AGENT"))
            self.assertEqual(len(cancelled), 1)
            self.assertTrue(daemon._active_handles["t-gone"].cancelled)
            # A second rejected heartbeat does not cancel twice.
            asyncio.run(daemon._send_heartbeat("t-gone", "l", "EXECUTING_AGENT"))
            self.assertEqual(len(cancelled), 1)

    def test_a_poll_ends_what_was_cancelled_without_waiting_for_a_heartbeat(self) -> None:
        import asyncio
        from dataclasses import replace

        import httpx

        from ma_core.config import WorkerConfig
        from ma_worker.adapters.base import ExecutionHandle, ExecutionInvocation
        from ma_worker.adapters.mock_adapter import MockAdapter
        from ma_worker.daemon import WorkerDaemon

        def respond(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"cancelled_leases": ["l-gone", "l-of-an-earlier-attempt"]})

        async def poll(daemon) -> None:
            await daemon.sync_remote_config_and_diagnostics()
            await asyncio.gather(*daemon._background_tasks)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = WorkerConfig(
                node_id="node-a", broker_url="http://broker.test", local_root=root,
                worker_token_ref="literal:tok", hmac_secret_ref="literal:hmac", allow_loopback_dev=True,
            )
            daemon = WorkerDaemon(cfg, adapters={"mock-1": MockAdapter("mock-1")}, transport=httpx.MockTransport(respond))
            inv = ExecutionInvocation(
                task_id="t", attempt_no=2, lease_id="l-gone", worktree_path=root, prompt_file=root / "p.md",
                output_summary_path=root / "s.json", artifact_dir=root / "art",
            )
            for tid, lease in (("t-gone", "l-gone"), ("t-live", "l-live")):
                daemon._active_handles[tid] = ExecutionHandle(tid, "mock-1", replace(inv, lease_id=lease))
            asyncio.run(poll(daemon))
            self.assertEqual({tid: h.cancelled for tid, h in daemon._active_handles.items()}, {"t-gone": True, "t-live": False})


class ClaimReservesExecutorSlotTests(unittest.TestCase):
    """A claimed task holds its executor slot from the claim, not only once the executor process starts."""

    def test_second_poll_does_not_claim_past_max_concurrency(self) -> None:
        import asyncio

        import httpx

        from ma_core.config import WorkerConfig
        from ma_worker.adapters.mock_adapter import MockAdapter
        from ma_worker.daemon import WorkerDaemon

        claims: list[dict] = []
        registrations: list[dict] = []

        def respond(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/claim"):
                body = json.loads(request.content)
                claims.append(body)
                n = len(claims)
                return httpx.Response(200, json={"tasks": [
                    {"task_spec": {"task_id": f"t{n}", "target_agent": "mock-1"}, "lease_id": f"lease-{n}"},
                ]})
            if request.url.path.endswith("/register"):
                registrations.append(json.loads(request.content))
            return httpx.Response(200, json={})

        with tempfile.TemporaryDirectory() as tmp:
            cfg = WorkerConfig(
                node_id="node-a", broker_url="http://broker.test", local_root=Path(tmp),
                worker_token_ref="literal:tok", hmac_secret_ref="literal:hmac", allow_loopback_dev=True,
            )
            daemon = WorkerDaemon(
                cfg, adapters={"mock-1": MockAdapter("mock-1", max_concurrency=1)}, transport=httpx.MockTransport(respond)
            )
            first = asyncio.run(daemon.claim_available_tasks())
            self.assertEqual(len(first), 1)
            self.assertEqual(claims[0]["max_items"], 1)
            # The executor has not started yet (current_load is still 0), but its slot is taken.
            self.assertEqual(asyncio.run(daemon.claim_available_tasks()), [])
            self.assertEqual(len(claims), 1)
            asyncio.run(daemon.register_node())
            self.assertEqual(registrations[-1]["active_lease_ids"], ["lease-1"])

            async def _done(item):
                return {}

            daemon._process_claimed_task = _done  # type: ignore[method-assign]
            asyncio.run(daemon.process_claimed_task(first[0]))
            asyncio.run(daemon.register_node())
            self.assertEqual(registrations[-1]["active_lease_ids"], [])
            self.assertEqual(len(asyncio.run(daemon.claim_available_tasks())), 1)


class VerificationProgramLookupTests(unittest.TestCase):
    def test_absolute_paths_must_reference_executable_files(self) -> None:
        from ma_worker.harness import _missing_verification_programs

        with tempfile.TemporaryDirectory() as tmp, chdir(tmp):
            tool = Path(f"test tool{Path(sys.executable).suffix}")
            shutil.copy2(sys.executable, tool)
            commands = [{"cmd": f'"{tool.resolve()}"'}]
            self.assertEqual(_missing_verification_programs(commands), [])
            if os.name != "nt":
                tool.chmod(0o644)
                self.assertEqual(_missing_verification_programs(commands), [str(tool.resolve())])
            tool.unlink()
            self.assertEqual(_missing_verification_programs(commands), [str(tool.resolve())])

    @unittest.skipIf(os.name == "nt", "POSIX shell syntax")
    def test_shell_prefix_words_are_not_programs(self) -> None:
        from ma_core.verification_commands import verification_program_candidates

        for command, expected in (
            ("test ! -e x && ! grep -rn y src", ["grep"]),
            ("if grep -q a f; then echo ok; fi", ["grep"]),
            ("FOO=1 ! time python -V", ["python"]),
        ):
            self.assertEqual(verification_program_candidates(command, host_os="linux", shell=True), expected)

    def test_relative_paths_are_deferred_to_the_harness(self) -> None:
        from unittest.mock import patch

        from ma_worker.harness import _missing_verification_programs

        with tempfile.TemporaryDirectory() as tmp, chdir(tmp), patch.dict(os.environ, {"PATH": ""}):
            relative_program = ".\\run.cmd" if os.name == "nt" else "./tool"
            missing_bare_program = "ma-missing-verification-tool"
            commands = [{"cmd": f'"{relative_program}" && scripts/check.sh && {missing_bare_program}', "shell": True}]
            self.assertEqual(_missing_verification_programs(commands), [missing_bare_program])


def test_self_url_follows_a_specific_bind_address():
    # B50: bound to a Tailscale IP, nothing listens on 127.0.0.1, so the embedded Worker and MCP hint use the bind host.
    from ma_core.config import BrokerConfig, self_url

    for host, expected in (
        ("127.0.0.1", "http://127.0.0.1:8551"), ("0.0.0.0", "http://127.0.0.1:8551"), ("::", "http://127.0.0.1:8551"),
        ("100.100.10.5", "http://100.100.10.5:8551"), ("fd7a:115c::1", "http://[fd7a:115c::1]:8551"),
    ):
        cfg = BrokerConfig()
        cfg.host, cfg.port = host, 8551
        assert self_url(cfg) == expected
