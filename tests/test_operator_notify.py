"""OBS-08: the operator's phone hears about what starts waiting for them, once, and the address stays a secret."""

from __future__ import annotations

import json
import time
from types import SimpleNamespace

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from helpers import make_report, sample_task
from test_invariants import PID, WORKER, InvariantTestCase

from ma_core import integrations, phone_notify
from ma_core.serve_routes import live_integrations

URL = "https://open.feishu.example/hook/s3cret-token"


class OperatorNotifyTests(InvariantTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.sent: list[dict] = []
        self.answer = httpx.Response(200, json={"code": 0})

        def handler(request: httpx.Request) -> httpx.Response:
            self.sent.append({"url": str(request.url), **json.loads(request.content)})
            return self.answer

        self.sched._phone_transport = httpx.MockTransport(handler)
        self.now = time.time()

    def save(self, provider: str = "feishu", lang: str = "zh") -> None:
        phone_notify.save_settings(self.sched.config, phone_notify.checked_settings(provider, URL, lang=lang))

    def tick(self) -> bool:
        self.now += 61
        return self.sched.notify_operator(now_ts=self.now)

    def finish(self, task_id: str) -> None:
        (claim,) = self.claim()
        self.sched.submit_report(make_report(claim, idempotency_key=f"{task_id}-a1"))

    def test_new_items_become_one_message_and_are_told_once(self) -> None:
        self.submit("t1")
        self.finish("t1")
        self.assertFalse(self.tick(), "no address, nothing sent")
        self.save()
        self.assertFalse(self.tick(), "what waited before it was set up is not sent")
        self.submit("t2")
        self.finish("t2")
        self.submit("t3")
        self.finish("t3")
        self.assertTrue(self.tick())
        (message,) = self.sent
        text = message["card"]["elements"][0]["content"]
        self.assertIn("2 条新消息", message["card"]["header"]["title"]["content"])
        self.assertIn("等你验收：Task t2", text)
        self.assertNotIn("Task t1", text)
        self.assertFalse(self.tick())
        self.assertEqual(len(self.sent), 1)
        for task_id in ("t1", "t2", "t3"):
            self.sched.cancel_task(project_id=PID, task_id=task_id)
        self.assertTrue(self.tick())
        self.assertIn("批次完成", self.sent[-1]["card"]["elements"][0]["content"])

    def test_a_grown_plan_is_told_with_its_numbers_and_a_proposed_plan_as_before(self) -> None:
        self.sched.create_brain("planner", "Planner", [PID])
        self.sched.set_run_owner(self.run_id, "planner")
        self.sched.set_topology_policy(PID, {"brain_dispatch": {"planner": [WORKER]}})

        def told(*task_ids: str) -> str:
            self.sched.submit_task_dag(project_id=PID, run_id=self.run_id, brain_id="planner", tasks=[
                sample_task(project_id=PID, run_id=self.run_id, task_id=t, title=f"Task {t}") for t in task_ids
            ])
            return self.sent[-1]["card"]["elements"][0]["content"] if self.tick() else ""

        self.save()
        self.tick()
        self.sched.set_run_autonomy(self.run_id, "suggest")
        self.assertTrue(told("p1").endswith("计划等你批准：Automated Run"))
        self.sched.approve_run_dag(self.run_id)
        self.sched.set_run_autonomy(self.run_id, "semi")
        self.assertEqual(told("a1", "a2"), "")
        self.assertIn("计划变大，等你批准：Automated Run（原计划 1 个任务，已追加 2 个，这次再加 2 个）", told("b1", "b2"))
        self.save(lang="en")
        self.assertIn("Automated Run (tasks planned: 1, added since: 2, waiting now: 3)", told("c1"))

    def test_a_refused_message_is_tried_again_and_shown_and_then_given_up(self) -> None:
        from ma_broker.scheduling.operator_notify import MAX_FAILED_SENDS

        self.save("dingtalk")
        self.tick()
        self.submit("t1")
        self.finish("t1")
        self.answer = httpx.Response(200, json={"errcode": 310000, "errmsg": f"keywords not in content {URL}"})
        self.assertFalse(self.tick())
        status = phone_notify.status(self.sched.config)
        self.assertEqual((status["state"], status["reason"]), ("error", "not_delivered"))
        self.assertIn("keywords not in content", status["message"])
        self.assertNotIn("s3cret", json.dumps(status))
        for _ in range(MAX_FAILED_SENDS):
            self.tick()
        self.assertEqual(len(self.sent), MAX_FAILED_SENDS)
        self.answer = httpx.Response(200, json={"errcode": 0, "errmsg": "ok"})
        self.submit("t2")
        self.finish("t2")
        self.assertTrue(self.tick())
        self.assertEqual(phone_notify.status(self.sched.config)["state"], "connected")
        self.assertNotIn("s3cret", "".join(
            row["value"] for row in self.storage.query_all("SELECT value FROM broker_meta")
        ))

    def test_an_address_is_saved_only_after_a_test_message_and_is_never_returned(self) -> None:
        app = FastAPI()
        config = SimpleNamespace(data_dir=self.sched.config.data_dir)
        live_integrations.register_live_integration_routes(app, cfg=config)
        taken: list[str] = []
        original = phone_notify.send

        def send(settings, title, lines, **kw):
            taken.append(title)
            original(settings, title, lines, transport=self.sched._phone_transport)

        phone_notify.send = send
        self.addCleanup(setattr, phone_notify, "send", original)
        base = "/api/live/integrations/phone_notify"
        with TestClient(app) as client:
            self.answer = httpx.Response(200, json={"code": 19021, "msg": "sign match fail"})
            refused = client.post(f"{base}/save", json={"provider": "feishu", "url": URL})
            self.assertEqual(refused.status_code, 400)
            self.assertIn("sign match fail", refused.json()["error"])
            self.assertIsNone(phone_notify.read_settings(config))
            self.assertEqual(client.post(f"{base}/save", json={"provider": "feishu", "url": "http://x/y"}).status_code, 400)
            self.answer = httpx.Response(200, json={"code": 0})
            saved = client.post(f"{base}/save", json={"provider": "feishu", "url": URL})
            self.assertEqual(saved.status_code, 200)
            self.assertNotIn("s3cret", saved.text + client.get("/api/live/integrations").text)
            self.assertEqual(client.post(f"{base}/test", json={}).status_code, 200)
            client.post(f"{base}/remove", json={})
        self.assertEqual(len(taken), 3)
        self.assertIsNone(phone_notify.read_settings(config))
        self.assertEqual(integrations.PHONE_NOTIFY.status(config)["state"], "not_connected")
