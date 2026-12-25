"""Notifications of the Windows application: the server says what is new for the operator, each thing once."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from helpers import NO_GAPS, make_report, sample_project_cfg, sample_task
from ma_core import desktop, phone_notify
from ma_core.config import BrokerConfig, utc_now_iso
from ma_core.serve import create_unified_app
from ma_core.serve_routes import live_app

WORKER, NODE = "local-mock-1", "node-1"
SWITCH, NEWS = "/api/live/app/notifications", "/api/live/app/news"
pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


class App:
    """One server of the application; `restart` is the next start on the same data."""

    def __init__(self, folder) -> None:
        self.folder, self.now = folder, 1_800_000_000.0
        self.app = create_unified_app(BrokerConfig(data_dir=folder), auto_seed_project=False)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://localhost")

    @property
    def sched(self):
        return self.app.state.scheduler

    def project(self, name: str) -> None:
        self.sched.register_project({**sample_project_cfg(name), "name": name})
        self.sched.create_or_update_run(project_id=name, title=f"Batch of {name}", goal="g", run_id=f"run-{name}")

    def work(self) -> None:
        self.sched.register_worker({
            "schema_version": "1.0", "node_id": NODE, "host_os": "linux", "reported_at": utc_now_iso(),
            "executors": [{"agent_id": WORKER, "executor_type": "mock", "adapter_mode": "mock", "health": "READY",
                           "permission_gaps": NO_GAPS, "capabilities": ["code_edit"], "max_concurrency": 4, "current_load": 0}],
        })

    def wait_for_operator(self, project: str, *tasks: str) -> None:
        """These tasks are done and wait for the operator's review."""
        self.sched.submit_task_dag(project_id=project, run_id=f"run-{project}", tasks=[
            sample_task(project_id=project, run_id=f"run-{project}", task_id=t, title=f"Task {t}") for t in tasks])
        while claims := self.sched.claim_tasks(node_id=NODE, executor_ids=[WORKER]):
            for claim in claims:
                self.sched.submit_report(make_report(claim, idempotency_key=claim["task_spec"]["task_id"]))

    def told(self):
        self.now += 60
        return self.sched.desktop_news("en", now_ts=self.now)

    async def close(self) -> None:
        await self.client.aclose()
        self.app.state.storage.close()


@pytest.fixture
async def app(tmp_path, monkeypatch, anyio_backend):
    monkeypatch.setenv(desktop.INSTANCE_ENV, "ours")
    monkeypatch.setattr(live_app, "windows_shows_none", lambda: False)  # not what this computer's Windows is set to
    it = App(tmp_path)
    it.work()
    it.project("shop")
    yield it
    await it.close()


async def test_each_thing_is_told_once_without_the_backlog_and_not_again_after_a_restart(app):
    app.wait_for_operator("shop", "t1")
    assert app.told() is None, "what waited before the first start is no news"
    app.wait_for_operator("shop", "t2")
    assert app.told() == {"title": "Waits for your review: Task t2", "text": "shop", "project": "shop"}
    assert app.told() is None
    await app.close()
    again = App(app.folder)
    again.now = app.now
    app.app, app.client = again.app, again.client
    assert again.told() is None, "a restart repeats nothing"
    app.work()
    app.wait_for_operator("shop", "t3")
    assert app.told()["title"].endswith("Task t3")


async def test_many_things_are_one_notification_that_goes_to_the_first_project_named(app):
    app.project("docs")
    app.told()
    app.wait_for_operator("shop", "a1", "a2")
    assert app.told() == {
        "title": "shop: 2 updates", "text": "Waits for your review: Task a1\nWaits for your review: Task a2", "project": "shop"}
    app.wait_for_operator("shop", "b1", "b2")
    app.wait_for_operator("docs", "d1", "d2", "d3")
    news = app.told()
    assert news["title"] == "5 updates" and news["project"] in ("shop", "docs")
    lines = news["text"].split("\n")
    assert len(lines) == 4 and lines[0].startswith(f"[{news['project']}] ") and lines[-1] == "2 more"


async def test_what_follows_closely_waits_for_the_next_one(app):
    app.told()
    app.wait_for_operator("shop", "t1")
    assert app.told()
    app.wait_for_operator("shop", "t2")
    app.now -= 55
    assert app.told() is None
    assert app.told()["title"].endswith("Task t2"), "told later, not lost"


async def test_a_finished_batch_is_told_once(app):
    app.wait_for_operator("shop", "t1")
    app.told()
    app.sched.cancel_task(project_id="shop", task_id="t1")
    assert app.told() == {"title": "Run finished: Batch of shop", "text": "shop", "project": "shop"}
    assert app.told() is None


async def test_switched_off_nothing_is_told_and_switched_on_it_starts_from_what_waits_then(app, monkeypatch):
    app.told()
    assert (await app.client.get(SWITCH)).json() == {"notifications": {"on": True, "blocked": False}}
    assert (await app.client.post(SWITCH, json={"on": False})).json()["notifications"]["on"] is False
    monkeypatch.setattr(live_app, "windows_shows_none", lambda: True)
    assert (await app.client.get(SWITCH)).json() == {"notifications": {"on": False, "blocked": True}}
    app.wait_for_operator("shop", "t1")
    assert app.told() is None
    await app.client.post(SWITCH, json={"on": True})
    assert app.told() is None, "the backlog"
    app.wait_for_operator("shop", "t2")
    await app.client.post(SWITCH, json={"on": True})
    assert app.told()["title"].endswith("Task t2"), "switched on twice loses nothing"


async def test_the_language_is_the_one_of_the_page(app):
    app.told()
    app.wait_for_operator("shop", "t1")
    await app.client.get(SWITCH, headers={"X-BSwat-Lang": "zh"})
    assert app.told()["title"] == "等你验收：Task t1"
    await app.client.get(SWITCH)  # no page: it says nothing about a language
    app.wait_for_operator("shop", "t2", "t3")
    assert app.told()["title"] == "shop：2 条新消息"


async def test_only_names_are_in_it_and_a_name_cannot_break_the_line(app):
    app.told()
    task = sample_task(project_id="shop", run_id="run-shop", task_id="t1", title="Fix\nthe\x07 cart")
    task["objective"]["summary"] = "SECRET, see /home/me"
    app.sched.submit_task_dag(project_id="shop", run_id="run-shop", tasks=[task])
    (claim,) = app.sched.claim_tasks(node_id=NODE, executor_ids=[WORKER])
    app.sched.submit_report(make_report(claim, idempotency_key="k", summary="SECRET summary"))
    assert app.told() == {"title": "Waits for your review: Fix the cart", "text": "shop", "project": "shop"}
    kept = json.loads(app.app.state.storage.query_one("SELECT value FROM broker_meta WHERE key = 'desktop_notify'")["value"])
    assert set(kept) == {"seen", "seq", "sent_at"} and kept["seen"] == [f"review|run-shop|t1|1|||{WORKER}||"]


async def test_the_phone_and_the_application_do_not_take_from_each_other(app, monkeypatch):
    sent = []
    monkeypatch.setattr(phone_notify, "send", lambda settings, title, lines, **_: sent.append(lines))
    phone_notify.save_settings(app.sched.config, phone_notify.checked_settings("feishu", "https://hook.example/x"))
    app.told()
    app.sched.notify_operator(now_ts=app.now)
    app.wait_for_operator("shop", "t1")
    assert app.told()["title"] == "Waits for your review: Task t1"
    assert app.sched.notify_operator(now_ts=app.now + 61) and sent == [["[shop] Waits for your review: Task t1"]]
    assert app.told() is None


async def test_the_question_waits_until_there_is_something(app, monkeypatch):
    monkeypatch.setattr(live_app, "SETTLE_SEC", 0.01)
    asked = asyncio.create_task(app.client.post(NEWS, json={"instance": "ours"}, timeout=30))
    while not app.sched._subscribers or not app.app.state.storage.query_one("SELECT 1 FROM broker_meta WHERE key = 'desktop_notify'"):
        await asyncio.sleep(0.01)
    assert not asked.done()
    app.wait_for_operator("shop", "t1")
    assert (await asked).json()["news"]["project"] == "shop"
    assert not app.sched._subscribers
    monkeypatch.setattr(live_app, "NEWS_WAIT_SEC", 0.05)
    assert (await app.client.post(NEWS, json={"instance": "ours"})).json() == {"news": None}


async def test_another_application_gets_nothing_and_a_server_of_none_has_no_switch(app, monkeypatch):
    app.told()
    app.wait_for_operator("shop", "t1")
    assert (await app.client.post(NEWS, json={"instance": "theirs"})).status_code == 409
    monkeypatch.delenv(desktop.INSTANCE_ENV)
    assert (await app.client.get(SWITCH, headers={"X-BSwat-Lang": "zh"})).json() == {"notifications": None}
    assert app.told()["title"] == "Waits for your review: Task t1", "it was not used up, nor the language noted"


async def test_a_question_nobody_waits_for_any_more_uses_nothing_up(app, monkeypatch):
    app.told()
    app.wait_for_operator("shop", "t1")

    async def gone(self):
        return True

    monkeypatch.setattr("starlette.requests.Request.is_disconnected", gone)
    assert (await app.client.post(NEWS, json={"instance": "ours"})).json() == {"news": None}
    assert app.told() is not None
