"""Operator conversations through Studio, the Broker, and the Brain MCP server."""

from __future__ import annotations

import asyncio
from functools import partial

import httpx
import pytest

from ma_brain import mcp_server
from ma_brain.handoff_policy import compact_event
from mcp.server.mcpserver.exceptions import ToolError
from ma_broker.scheduling import brains
from test_brains import OTHER, PROJECT, RPC, anyio_backend, bearer, broker, create_brain  # noqa: F401


TARGET = "chat-target"
PEER = "chat-peer"
MESSAGES = f"/api/live/brains/{TARGET}/messages"
AWAIT = f"{RPC}/events/await"


@pytest.mark.anyio
async def test_operator_message_wakes_only_target_brain(broker):
    app, client, _, operator = broker
    target = bearer(await create_brain(client, operator, TARGET, [PROJECT]))
    peer = bearer(await create_brain(client, operator, PEER, [PROJECT]))
    wait = {"project_id": PROJECT, "timeout_sec": 0.5, "coalesce_ms": 0}
    async with asyncio.TaskGroup() as group:
        target_wait = group.create_task(client.post(AWAIT, headers=target, json=wait))
        peer_wait = group.create_task(client.post(AWAIT, headers=peer, json=wait))
        async with asyncio.timeout(0.5):
            while app.state.brain_waiting < 2:
                await asyncio.sleep(0)
        body = {"project_id": PROJECT, "text": "进" * 4000, "run_id": "run-chat"}
        sent = await client.post(MESSAGES, headers=operator, json=body)
        assert sent.status_code == 200, sent.text
        message = sent.json()
        assert message["direction"] == "to_brain"
        assert {key: message[key] for key in body} == body
        assert not peer_wait.done()

    (event,) = target_wait.result().json()["events"]
    assert event["event_type"] == "brain.message"
    assert event["actor"] == {"kind": "human", "id": "operator"}
    assert event["payload"] == {
        "message_id": message["message_id"], "target_brain_id": TARGET, "run_id": body["run_id"], "text": body["text"],
    }
    compact = compact_event(event)
    assert (compact["message_id"], compact["run_id"], compact["text"]) == (
        message["message_id"], body["run_id"], body["text"][:2000],
    )
    assert peer_wait.result().json() == {"events": [], "last_event_seq": event["seq"], "timed_out": True}

    backlog = {**wait, "timeout_sec": 0, "event_types": ["*"]}
    assert (await client.post(AWAIT, headers=target, json=backlog)).json()["events"] == [event]
    for auth in (peer, operator):
        assert (await client.post(AWAIT, headers=auth, json=backlog)).json()["events"] == []


@pytest.mark.parametrize("in_process", [False, True])
@pytest.mark.anyio
async def test_mcp_reply_can_be_read_in_studio_and_does_not_wake_brain(broker, monkeypatch, in_process):
    app, client, _, operator = broker
    token = await create_brain(client, operator, TARGET, [PROJECT])
    sent = await client.post(MESSAGES, headers=operator, json={"project_id": PROJECT, "text": "进度？"})
    message = sent.json()
    wait = {"project_id": PROJECT, "timeout_sec": 0}
    incoming = await client.post(AWAIT, headers=bearer(token), json=wait)
    mcp = mcp_server.create_mcp_server(mcp_server.BrokerBrainClient(
        broker_url="http://broker", token=token, scheduler=app.state.scheduler if in_process else None,
    ))
    (tool,) = [tool for tool in await mcp.list_tools() if tool.name == "reply_to_operator"]
    assert tool.description == (
        "Write to the operator: an answer, a question, a risk or a changed plan. They see the state of every task "
        "without it. Use `in_reply_to` to reference their message ID, and `notify_only` when you need no answer. In a "
        "conversation without a running batch, set `propose_run` (`goal`, optional `title`) to begin what they asked "
        "for: the run starts at once when this answers their message in a managed turn; otherwise the operator starts it."
    )
    transport = httpx.ASGITransport(app=app, client=("10.1.2.3", 50000))
    with monkeypatch.context() as patch:
        patch.setattr(mcp_server.httpx, "AsyncClient", partial(httpx.AsyncClient, transport=transport))
        reply = await mcp.call_tool("reply_to_operator", {
            "project_id": PROJECT, "text": "已完成", "in_reply_to": message["message_id"], "run_id": "run-chat",
        })
    assert not reply.is_error
    stored = reply.structured_content
    assert stored["brain_id"] == TARGET and stored["direction"] == "from_brain"
    assert stored["in_reply_to"] == message["message_id"]
    assert stored["text"] == "已完成" and stored["run_id"] == "run-chat"

    history = await client.get(MESSAGES, headers=operator)
    assert history.json()["messages"] == [message, stored]
    after = incoming.json()["last_event_seq"]
    (event,) = app.state.scheduler.list_events_since(project_id=PROJECT, after_seq=after)
    assert event["event_type"] == "brain.reply"
    assert event["actor"] == {"kind": "claude_brain", "id": TARGET}
    assert event["payload"]["message_id"] == stored["message_id"]
    response = await client.post(AWAIT, headers=bearer(token), json={**wait, "after_event_seq": after})
    assert response.json() == {"events": [], "last_event_seq": event["seq"], "timed_out": True}
    assert stored["notify_only"] == 0

    with monkeypatch.context() as patch:
        patch.setattr(mcp_server.httpx, "AsyncClient", partial(httpx.AsyncClient, transport=transport))
        notice = await mcp.call_tool("reply_to_operator", {
            "project_id": PROJECT, "text": "t1 已合入", "run_id": "run-chat", "notify_only": True,
        })
    assert not notice.is_error
    assert notice.structured_content["notify_only"] == 1

    with monkeypatch.context() as patch:  # `propose_run` reaches the Broker, which wants a conversation for it
        patch.setattr(mcp_server.httpx, "AsyncClient", partial(httpx.AsyncClient, transport=transport))
        with pytest.raises(ToolError, match="propose_run needs a conversation"):
            await mcp.call_tool("reply_to_operator", {
                "project_id": PROJECT, "text": "建议开工", "propose_run": {"goal": "登录页改两栏"},
            })


@pytest.mark.anyio
async def test_list_messages_paginates_same_timestamp_and_filters_projects(broker, monkeypatch):
    app, client, _, operator = broker
    await create_brain(client, operator, TARGET, [PROJECT, OTHER])
    await create_brain(client, operator, PEER, [PROJECT])
    monkeypatch.setattr(brains, "utc_now_iso", lambda: "2026-12-06T00:00:00Z")
    sched = app.state.scheduler
    first = sched.post_operator_message(TARGET, PROJECT, "First")
    other = sched.post_operator_message(TARGET, OTHER, "Other project")
    second = sched.reply_from_brain(TARGET, PROJECT, "Second", in_reply_to=first["message_id"])
    peer = sched.post_operator_message(PEER, PROJECT, "Other Brain")

    async def list_messages(**params):
        result = await client.get(MESSAGES, headers=operator, params=params)
        assert result.status_code == 200, result.text
        return result.json()["messages"]

    assert await list_messages() == [first, other, second]
    assert await list_messages(project_id=PROJECT, limit=1) == [first]
    assert await list_messages(project_id=PROJECT, after=first["message_id"]) == [second]
    assert await list_messages(after=second["message_id"]) == []
    assert (await client.get(MESSAGES, headers=operator, params={"after": peer["message_id"]})).status_code == 400


@pytest.mark.anyio
async def test_chat_permissions_validation_and_reply_identity(broker):
    app, client, _, operator = broker
    payload = {"project_id": PROJECT, "text": "Hello"}
    inactive = await client.post(MESSAGES, headers=operator, json=payload)
    assert inactive.status_code == 409 and "not active" in inactive.json()["detail"]

    auth = bearer(await create_brain(client, operator, TARGET, [PROJECT]))
    await create_brain(client, operator, PEER, [PROJECT])
    assert (await client.post(MESSAGES, json=payload)).status_code == 401
    assert (await client.post(MESSAGES, headers=auth, json=payload)).status_code == 401
    assert (await client.get(MESSAGES, headers=auth)).status_code == 401
    conflict = await client.post(MESSAGES, headers=operator, json={**payload, "project_id": OTHER})
    assert conflict.status_code == 409 and OTHER in conflict.json()["detail"]

    reply_path = f"{RPC}/messages"
    assert (await client.post(reply_path, json=payload)).status_code == 401
    assert (await client.post(reply_path, headers=operator, json=payload)).status_code == 403
    assert (await client.post(reply_path, headers=auth, json={**payload, "project_id": OTHER})).status_code == 403
    for text in ("", " \n ", "x" * 4001):
        invalid = {**payload, "text": text}
        assert (await client.post(MESSAGES, headers=operator, json=invalid)).status_code == 400
        assert (await client.post(reply_path, headers=auth, json=invalid)).status_code == 400
    assert app.state.scheduler.list_brain_messages(TARGET) == []

    reply = await client.post(reply_path, headers=auth, json={**payload, "brain_id": PEER})
    assert reply.status_code == 200 and reply.json()["brain_id"] == TARGET
    assert app.state.scheduler.list_brain_messages(PEER) == []
    assert (await client.post(f"/api/live/brains/{TARGET}/revoke", headers=operator)).status_code == 200
    assert (await client.post(reply_path, headers=auth, json=payload)).status_code == 401
    revoked = await client.post(MESSAGES, headers=operator, json=payload)
    assert revoked.status_code == 409 and "revoked" in revoked.json()["detail"]
