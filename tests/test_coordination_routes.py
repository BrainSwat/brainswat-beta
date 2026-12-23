"""F30 / F31 project settings through the Studio API."""

from __future__ import annotations

import httpx
import pytest

from helpers import make_report, sample_project_cfg, sample_task
from ma_core.config import BrokerConfig
from ma_core.serve import create_unified_app

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


async def test_scope_overlap_policy_and_cross_review_settings(tmp_path):
    app = create_unified_app(BrokerConfig(data_dir=tmp_path / "broker"), auto_seed_project=False)
    sched = app.state.scheduler
    sched.register_project(sample_project_cfg("demo"))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
        base = "/api/live/projects/demo"
        assert (await client.put(f"{base}/scope-overlap-policy", json={"policy": "reject"})).json() == {
            "project_id": "demo", "scope_overlap_policy": "reject",
        }
        assert (await client.put(f"{base}/scope-overlap-policy", json={"policy": "warn"})).status_code == 400
        saved = await client.put(f"{base}/cross-review", json={"paths": ["src/core/**", " "]})
        assert saved.json()["cross_review"] == {"paths": ["src/core/**"]}
        assert (await client.put(f"{base}/cross-review", json={"paths": "src/**"})).status_code == 400
        cleared = await client.put(f"{base}/cross-review", json={"paths": []})
        assert cleared.json()["cross_review"] is None
    config = sched.get_project("demo")["config"]
    assert config["scope_overlap_policy"] == "reject" and "cross_review" not in config


async def test_default_task_timeout_and_protected_paths_routes(tmp_path):
    app = create_unified_app(BrokerConfig(data_dir=tmp_path / "broker"), auto_seed_project=False)
    sched = app.state.scheduler
    sched.register_project(sample_project_cfg("demo"))
    before = dict(sched.get_project("demo")["config"]["guardrails"])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
        base = "/api/live/projects/demo"
        saved_timeout = await client.put(f"{base}/default-task-timeout", json={"seconds": 1800})
        assert saved_timeout.status_code == 200
        assert saved_timeout.json() == {"project_id": "demo", "default_task_timeout_sec": 1800}

        for bad in ({"seconds": 59}, {"seconds": 7201}, {"seconds": True}, {"seconds": 120.5}, {"seconds": "120"}, {}):
            res = await client.put(f"{base}/default-task-timeout", json=bad)
            assert res.status_code == 400, (bad, res.status_code, res.text)
        assert sched.get_project("demo")["config"]["guardrails"]["default_task_timeout_sec"] == 1800

        saved_paths = await client.put(
            f"{base}/protected-paths", json={"paths": ["  docs/** ", "", "   ", "README.md"]},
        )
        assert saved_paths.status_code == 200
        assert saved_paths.json() == {"project_id": "demo", "protected_paths": ["docs/**", "README.md"]}

        for bad in ({"paths": "docs/**"}, {"paths": [123]}, {"paths": ["docs/**", None]}, {}):
            res = await client.put(f"{base}/protected-paths", json=bad)
            assert res.status_code == 400, (bad, res.status_code, res.text)
        assert sched.get_project("demo")["config"]["guardrails"]["protected_paths"] == ["docs/**", "README.md"]

        cleared = await client.put(f"{base}/protected-paths", json={"paths": []})
        assert cleared.status_code == 200
        assert cleared.json() == {"project_id": "demo", "protected_paths": []}

    after = sched.get_project("demo")["config"]["guardrails"]
    assert after["default_task_timeout_sec"] == 1800
    assert after["protected_paths"] == []
    assert after["max_retries_per_task"] == before["max_retries_per_task"]
    assert after["max_run_duration_sec"] == before["max_run_duration_sec"]


async def test_merge_checks_view_carries_the_coordination_settings(tmp_path):
    app = create_unified_app(BrokerConfig(data_dir=tmp_path / "broker"), auto_seed_project=False)
    sched = app.state.scheduler
    sched.register_project(sample_project_cfg("demo"))
    assert sched.get_project_merge_checks("demo")["scope_overlap_policy"] == "queue"
    sched.set_cross_review("demo", ["src/**"])
    sched.set_scope_overlap_policy("demo", "reject")
    view = sched.get_project_merge_checks("demo")
    assert view["cross_review"] == {"paths": ["src/**"]} and view["scope_overlap_policy"] == "reject"


async def test_studio_dispatch_passes_review_of_to_the_broker(tmp_path):
    app = create_unified_app(BrokerConfig(data_dir=tmp_path / "broker"), auto_seed_project=False)
    sched = app.state.scheduler
    sched.register_project(sample_project_cfg("demo"))
    run_id = sched.create_or_update_run(project_id="demo", goal="review")["run_id"]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
        res = await client.post(f"/api/live/runs/{run_id}/tasks", json={
            "project_id": "demo", "title": "Review missing", "task_type": "REVIEW", "target_agent": "reviewer",
            "verify_cmd": "python -c 'print(1)'", "review_of": {"task_id": "missing", "head_commit": "abcdef0"},
        })
    assert res.status_code == 400 and "not in project" in res.json()["detail"]


async def test_studio_dispatch_error_layering_for_review_of_auth_conflict_and_commands(tmp_path):
    app = create_unified_app(BrokerConfig(data_dir=tmp_path / "broker"), auto_seed_project=False)
    sched = app.state.scheduler
    sched.register_project(sample_project_cfg("demo"))
    sched.register_project(sample_project_cfg("other"))
    run_id = sched.create_or_update_run(project_id="demo", goal="review")["run_id"]
    other_run = sched.create_or_update_run(project_id="other", goal="other")["run_id"]
    other_sha = "f00dbabe" * 5

    sched.submit_task_dag(
        project_id="demo", run_id=run_id,
        tasks=[sample_task(
            project_id="demo", run_id=run_id, task_id="impl-1", title="Impl task", target_agent="impl-agent",
        )],
    )
    (claim,) = sched.claim_tasks(node_id="node-1", executor_ids=["impl-agent"])
    report = make_report(claim, idempotency_key="impl-1-report")
    report["git"]["head_commit"] = "a" * 40
    sched.submit_report(report)
    head = report["git"]["head_commit"][:12]

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
        url = f"/api/live/runs/{run_id}/tasks"

        # Omitting review_of preserves the plain REVIEW dispatch path.
        plain_review = await client.post(url, json={
            "project_id": "demo", "task_id": "plain-review", "title": "Plain review", "task_type": "REVIEW",
            "target_agent": "reviewer", "verify_cmd": 'python -c "print(1)"',
        })
        assert plain_review.status_code == 200, plain_review.text
        assert "review_of" not in plain_review.json()["task"]

        # Explicitly supplied falsey or malformed review_of values are forwarded to schema validation -> 400.
        for idx, bad_review_of in enumerate(({}, None, "", [], "impl-1", {"task_id": "impl-1"})):
            malformed = await client.post(url, json={
                "project_id": "demo", "task_id": f"bad-review-{idx}", "title": f"Bad review {idx}",
                "task_type": "REVIEW", "target_agent": "reviewer",
                "verify_cmd": 'python -c "print(1)"', "review_of": bad_review_of,
            })
            assert malformed.status_code == 400, (bad_review_of, malformed.status_code, malformed.text)
            assert "review_of" in malformed.json()["detail"]

        # Compare the exact same request when the target task does not exist vs exists with a submitted report
        # in another project: the complete 400 responses must be identical and leak no other-project report data.
        probe_payload = {
            "project_id": "demo", "task_id": "cross-proj-probe", "title": "Review cross project",
            "task_type": "REVIEW", "target_agent": "reviewer",
            "verify_cmd": 'python -c "print(1)"',
            "review_of": {"task_id": "secret-task", "head_commit": other_sha[:12]},
        }
        absent_res = await client.post(url, json=probe_payload)

        sched.submit_task_dag(
            project_id="other", run_id=other_run,
            tasks=[sample_task(
                project_id="other", run_id=other_run, task_id="secret-task", title="Other task",
                target_agent="other-agent",
            )],
        )
        (other_claim,) = sched.claim_tasks(node_id="node-other", executor_ids=["other-agent"])
        other_report = make_report(
            other_claim, idempotency_key="other-secret-report", summary="other-project-secret-summary",
        )
        other_report["git"]["head_commit"] = other_sha
        sched.submit_report(other_report)

        cross_proj_res = await client.post(url, json=probe_payload)
        assert absent_res.status_code == 400
        assert cross_proj_res.status_code == 400
        assert cross_proj_res.json() == absent_res.json()
        assert "not in project 'demo'" in cross_proj_res.json()["detail"]
        for leaked in ("other", other_sha[:12], "other-project-secret-summary", "other-agent"):
            assert leaked not in cross_proj_res.text

        # Stale head_commit -> 400 with actionable detail.
        stale = await client.post(url, json={
            "project_id": "demo", "title": "Review stale", "task_type": "REVIEW", "target_agent": "reviewer",
            "verify_cmd": 'python -c "print(1)"', "review_of": {"task_id": "impl-1", "head_commit": "deadbeefcafe"},
        })
        assert stale.status_code == 400 and "not the current head" in stale.json()["detail"]

        # Policy/authorization violations -> 403 (self-review, writable review_of).
        self_review = await client.post(url, json={
            "project_id": "demo", "title": "Self review", "task_type": "REVIEW", "target_agent": "impl-agent",
            "verify_cmd": 'python -c "print(1)"', "review_of": {"task_id": "impl-1", "head_commit": head},
        })
        assert self_review.status_code == 403 and "another executor" in self_review.json()["detail"]

        writable = await client.post(url, json={
            "project_id": "demo", "title": "Writable review", "task_type": "REVIEW", "sandbox_mode": "workspace-write",
            "target_agent": "reviewer", "verify_cmd": 'python -c "print(1)"',
            "review_of": {"task_id": "impl-1", "head_commit": head},
        })
        assert writable.status_code == 403 and "read-only" in writable.json()["detail"]

        # State conflict (duplicate task_id with different spec) -> 409.
        conflict = await client.post(url, json={
            "project_id": "demo", "task_id": "impl-1", "title": "Conflicting title", "target_agent": "reviewer",
            "verify_cmd": 'python -c "print(1)"',
        })
        assert conflict.status_code == 409

        # New verification command validation error -> 400.
        bad_cmd = await client.post(url, json={
            "project_id": "demo", "task_id": "bad-cmd", "title": "Bad command", "target_agent": "reviewer",
            "verify_cmd": "python -V\n",
        })
        assert bad_cmd.status_code == 400 and "Split lines" in bad_cmd.json()["detail"]
