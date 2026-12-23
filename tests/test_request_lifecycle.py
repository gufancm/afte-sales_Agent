"""API, approval and delivery invariants. TEST_REQUEST_DSN points at a disposable migrated DB."""

import asyncio
import os
import uuid

import pytest
from fastapi.testclient import TestClient

from app.config import Settings, get_settings
from app.db.memory import InMemoryPersistence
from app.db.requests import RequestConflict
from app.main import app
from app.saga.results import publish_results


@pytest.fixture
def client(monkeypatch):
    for key, value in dict(
        APP_ENV="test",
        DATABASE_URL="memory://",
        CHECKPOINT_BACKEND="memory",
        WORKFLOW_V4_ENABLED="false",
        APPROVAL_ALLOWED_ROLES="reviewer",
    ).items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    with TestClient(app, headers={"x-tenant-id": "tenant_demo", "x-user-id": "u_demo"}) as c:
        yield c
    get_settings.cache_clear()


def test_owner_and_idempotency(client):
    key = {"Idempotency-Key": "create-once"}
    body = {"initial_message": "你好"}
    ticket = client.post("/api/v1/tickets", json=body, headers=key).json()
    assert client.post("/api/v1/tickets", json=body, headers=key).json() == ticket
    assert client.post("/api/v1/tickets", json={}, headers=key).status_code == 409
    url = "/api/v1/tickets/" + ticket["ticket_id"]
    for other in ({"x-user-id": "other"}, {"x-tenant-id": "other"}):
        assert client.get(url, headers=other).status_code == 404
        assert client.get(url + "/events", headers=other).status_code == 404
        assert client.post(url + "/messages", json={"text": "你好"}, headers=other).status_code == 404
    url += "/messages"
    assert client.post(url, json={"text": "退款", "claim_at": "2025-01-01"}).status_code == 422
    key = {"Idempotency-Key": "one-message", "If-Match": "0"}
    first = client.post(url, json={"text": "你好"}, headers=key)
    assert first.status_code == 200
    assert client.post(url, json={"text": "你好"}, headers=key).json() == first.json()
    assert client.post(url, json={"text": "退款"}, headers=key).status_code == 409
    assert client.post(url, json={"text": "退款"}, headers={"If-Match": "0"}).status_code == 409
    assert len(app.state.deps.persistence.runs) == 1


def test_approval_role_and_resume(client):
    from test_worker_and_hitl import StubLLM

    deps = app.state.deps
    # Recompile the graph with the deterministic test model.
    from app.graph.build import build_graph

    deps.llm = StubLLM(order_id="o_1002", sku_id="sku_a1")
    deps.graph = build_graph(deps, app.state.checkpointer.saver)

    def new_ticket():
        return "/api/v1/tickets/" + client.post("/api/v1/tickets", json={}).json()["ticket_id"]

    url, other = new_ticket(), new_ticket()
    result = client.post(url + "/messages", json={"text": "订单 o_1002 衣服坏了，我要退货退款"}).json()
    assert result["return_case"]["stage"] == "AWAITING_SHIPMENT"
    assert not deps.persistence.quotes and not deps.persistence.approvals
    warehouse = {"x-user-id": "warehouse1", "x-reviewer-role": "warehouse"}

    def change(action, headers=None):
        return client.post(
            url + "/case",
            json={"run_id": result["run_id"], "action": action, "note": "receipt-123"},
            headers=headers or {},
        )

    assert change("PASS", warehouse).status_code == 409
    assert change("SHIP").status_code == 200
    assert change("RECEIVE").status_code == 403
    assert change("RECEIVE", warehouse).status_code == 200
    assert not deps.persistence.quotes
    result = change("PASS", warehouse).json()
    assert result["run_status"] == "WAITING_APPROVAL", result
    assert client.post(url + "/messages", json={"text": "补充"}).status_code == 409
    body = {
        "approval_id": result["approval"]["approval_id"],
        "decision": "APPROVED",
        "reviewer_role": "reviewer",
    }
    headers = {"x-user-id": "staff", "x-reviewer-role": "reviewer"}
    assert client.get("/api/v1/review").status_code == 200
    assert client.get("/api/v1/review/queue").status_code == 403
    queue = client.get("/api/v1/review/queue", headers=headers).json()["items"]
    assert len(queue) == 1 and queue[0]["approval_id"] == body["approval_id"]
    assert queue[0]["amount_minor"] == 1000
    assert client.post(url + "/approval", json=body, headers={"x-user-id": "staff"}).status_code == 403
    assert (
        client.post(url + "/approval", json=body, headers={"x-reviewer-role": "reviewer"}).status_code == 403
    )
    assert client.post(other + "/approval", json=body, headers=headers).status_code == 409
    accepted = client.post(url + "/approval", json=body, headers=headers).json()
    assert accepted["resumed"] and accepted["run_status"] == "WAITING_EXTERNAL", accepted
    assert client.post(url + "/approval", json=body, headers=headers).status_code == 409
    assert len(deps.persistence.commands) == 1


async def test_finance_port_defaults_closed(monkeypatch):
    from app.mcp.client import HttpFinance
    from app.saga.dispatcher import SagaDispatcher

    calls = []

    async def post(*args):
        calls.append(args)
        return {"status": "SUCCEEDED"}

    monkeypatch.setattr("app.mcp.client._post", post)
    port = HttpFinance("https://finance.invalid")
    with pytest.raises(PermissionError):
        await port.calculate_refund_amount(
            tenant_id="t",
            refund_request_id="r",
            order_id="o",
            items=[],
            policy_decision_id="p",
            order_version="1",
        )
    cmd = dict(action="REQUEST_REFUND_ONLY", tenant_id="t", idempotency_key="k", order_id="o")
    dispatcher = SagaDispatcher(orders=None, logistics=None, finance=port)
    assert (await dispatcher.dispatch(cmd))["status"] == "FAILED_CONFIRMED"
    assert not calls
    dispatcher.finance = HttpFinance("https://finance.invalid", writes_enabled=True)
    assert (await dispatcher.dispatch(cmd))["status"] == "SUCCEEDED"
    assert len(calls) == 1 and calls[0][2]["order_id"] == "o"


@pytest.fixture(params=["memory"] + (["postgres"] if os.getenv("TEST_REQUEST_DSN") else []))
async def store(request):
    if request.param == "memory":
        yield InMemoryPersistence()
        return
    from app.db.engine import make_engine, make_sessionmaker
    from app.db.persistence import SqlPersistence

    engine = make_engine(Settings(_env_file=None, database_url=os.environ["TEST_REQUEST_DSN"]))
    try:
        yield SqlPersistence(make_sessionmaker(engine))
    finally:
        await engine.dispose()


@pytest.mark.parametrize("terminal", ["SUCCEEDED", "FAILED_CONFIRMED"])
async def test_concurrent_admission_and_late_result(store, terminal):
    from app.bootstrap import build_deps

    tenant = "tenant_demo"
    key = str(uuid.uuid4())
    kw = dict(
        tenant_id=tenant,
        user_id="u_demo",
        intent="UNKNOWN",
        order_id=None,
        message="first",
        key=key,
        digest="payload",
        workflow_version="v4",
    )
    first, second = await asyncio.gather(store.open_ticket(**kw), store.open_ticket(**kw))
    assert first == second
    tid = first["ticket_id"]
    with pytest.raises(RequestConflict):
        await store.open_ticket(**{**kw, "digest": "different"})
    message = dict(
        tenant_id=tenant,
        ticket_id=tid,
        user_id="u_demo",
        thread_id="th",
        content="refund",
        message_id=None,
        expected="0",
        key=key,
        digest="same",
    )
    pair = await asyncio.gather(store.begin_message(**message), store.begin_message(**message))
    (rid,) = [r for r, replay in pair if r]
    assert next(replay["run_id"] for r, replay in pair if replay) == rid
    with pytest.raises(RequestConflict):
        await store.begin_message(**{**message, "key": "other"})
    scope = dict(tenant_id=tenant, ticket_id=tid, run_id=rid)
    approval = await store.ensure_approval_task(
        tenant_id=tenant, ticket_id=tid, plan_id=None, plan_hash=key, quote_id=None, expected_version=None
    )
    aid = approval["approval_id"]
    await store.finish_run(
        **scope,
        status="WAITING_APPROVAL",
        ticket_status="PENDING_APPROVAL",
        event_type="approval_required",
        approval_id=aid,
        payload={},
        response={"run_id": rid},
    )
    assert any(r["approval_id"] == aid for r in await store.review_queue(tenant))
    review = dict(**scope, approval_id=aid, reviewer_id="agent", decision="APPROVED")
    assert not await store.decide_approval(**{**review, "ticket_id": str(uuid.uuid4())})
    assert sum(await asyncio.gather(store.decide_approval(**review), store.decide_approval(**review))) == 1
    rrid = await store.create_refund_request(
        tenant_id=tenant,
        ticket_id=tid,
        order_id="o_1001",
        policy_decision_id=None,
        currency="CNY",
        idempotency_key=key,
        payload_hash="ph",
    )
    cmd = dict(
        **scope,
        action="REQUEST_REFUND_ONLY",
        refund_request_id=rrid,
        order_id="o_1001",
        idempotency_key=key,
        payload_hash="ph",
        payload={},
    )
    cid = await store.enqueue_command(**cmd)
    assert await store.enqueue_command(**cmd) == cid
    with pytest.raises(RequestConflict):
        await store.enqueue_command(**{**cmd, "payload_hash": "other"})
    await store.finish_run(
        **scope,
        status="WAITING_EXTERNAL",
        ticket_status="PROCESSING",
        event_type="message",
        payload={},
        response={"run_id": rid},
        command_ids=[cid],
    )
    assert (await store.claim_next_command(command_id=cid))["command_id"] == cid
    await store.mark_command_result(tenant_id=tenant, command_id=cid, result={"status": "UNKNOWN"})
    await store.reconcile_command_result(command_id=cid, result={"status": terminal})
    deps = build_deps(Settings(_env_file=None, app_env="test", database_url="memory://"))
    deps.persistence = store
    deps.tools.finance.refunds[rrid] = {"status": terminal}
    await asyncio.gather(publish_results(deps), publish_results(deps))
    ticket = await store.get_ticket(tenant_id=tenant, ticket_id=tid)
    assert ticket["status"] == ("COMPLETED" if terminal == "SUCCEEDED" else "MANUAL")
    events = await store.list_events(tenant_id=tenant, ticket_id=tid, after_sequence=0)
    assert sum(e["type"] == "business_result" for e in events) == 1
    _, replay = await store.begin_message(**message)
    assert replay["run_status"] == ("COMPLETED" if terminal == "SUCCEEDED" else "FAILED")


async def test_requote_and_approval_expiry(store):
    from datetime import datetime, timezone
    from sqlalchemy import text
    from app.db.engine import system_transaction

    key = str(uuid.uuid4())
    tenant = "tenant_demo"
    t = await store.open_ticket(
        tenant_id=tenant,
        user_id="u_demo",
        order_id=None,
        intent="UNKNOWN",
        message=None,
        key=key,
        digest="initial",
        workflow_version="v4",
    )
    scope = dict(tenant_id=tenant, ticket_id=t["ticket_id"])
    msg = dict(
        **scope,
        user_id="u_demo",
        thread_id="th",
        content="refund",
        message_id=None,
        expected=None,
        key=key,
        digest="first",
    )
    rid, _ = await store.begin_message(**msg)
    spec = dict(**scope, plan_hash=key, plan_id=None, expected_version=None, quote_id=None)
    task = await store.ensure_approval_task(**spec)
    assert (await store.ensure_approval_task(**spec))["approval_id"] == task["approval_id"]
    new = await store.ensure_approval_task(**{**spec, "plan_id": str(uuid.uuid4())})
    assert new["approval_id"] != task["approval_id"]
    aid = new["approval_id"]
    await store.finish_run(
        **scope,
        run_id=rid,
        status="WAITING_APPROVAL",
        ticket_status="PENDING_APPROVAL",
        approval_id=aid,
        event_type="approval_required",
        payload={},
        response={},
    )
    if isinstance(store, InMemoryPersistence):
        store.approvals[aid]["expires_at"] = datetime(2000, 1, 1, tzinfo=timezone.utc).isoformat()
    else:
        async with system_transaction(store.sf) as session:
            await session.execute(
                text("UPDATE approval_tasks SET expires_at=now()-interval '1 day' WHERE approval_id=:aid"),
                {"aid": aid},
            )
    assert any(r["approval_id"] == aid for r in await store.escalate_expired_approvals())
    assert (await store.get_ticket(**scope))["status"] == "MANUAL"
    assert (await store.begin_message(**{**msg, "key": "after-expiry"}))[0] != rid


async def test_dialogue_persistence_is_scoped_to_active_run(store):
    tenant = "tenant_demo"
    ticket = await store.open_ticket(
        tenant_id=tenant,
        user_id="u_demo",
        intent="UNKNOWN",
        order_id="o_1001",
        message=None,
        key=None,
        digest="open",
        workflow_version="v4",
    )
    scope = dict(tenant_id=tenant, ticket_id=ticket["ticket_id"])
    msg = dict(
        **scope,
        user_id="u_demo",
        thread_id="t1",
        content="refund",
        key=None,
        message_id=None,
        digest="user",
        expected=None,
    )
    rid, _ = await store.begin_message(**msg)
    assert await store.load_dialogue(**scope, run_id=rid) == {"slots": {"order_id": "o_1001"}}
    draft = {"intent": "REFUND_ONLY", "slots": {"order_id": "o_1002", "quantity": 2}}
    finish = dict(
        **scope,
        run_id=rid,
        status="WAITING_USER",
        ticket_status="NEED_INFO",
        event_type="message",
        payload={},
        response={},
    )
    await store.finish_run(**finish, dialogue=draft)
    ticket = await store.get_ticket(**scope)
    assert "dialogue_state" not in ticket and ticket["order_id"] == "o_1002"
    rid2, _ = await store.begin_message(**{**msg, "thread_id": "t2"})
    await store.finish_run(**finish, dialogue={"slots": {"order_id": "stale"}})
    assert await store.load_dialogue(**scope, run_id=rid2) == draft
    await store.finish_run(**{**finish, "run_id": rid2}, dialogue={"slots": {}})
    assert (await store.get_ticket(**scope))["order_id"] is None


async def queued_ticket(store):
    key = str(uuid.uuid4())
    ticket = await store.open_ticket(
        tenant_id="tenant_demo",
        user_id="u_demo",
        intent="UNKNOWN",
        order_id=None,
        message=None,
        key=key,
        digest="create",
        workflow_version="v4",
    )
    scope = dict(tenant_id="tenant_demo", ticket_id=ticket["ticket_id"])
    rid, _ = await store.begin_message(
        **scope,
        user_id="u_demo",
        thread_id=key,
        content="refund",
        message_id=None,
        expected="0",
        key=key,
        digest="1",
        deferred=True,
        job={"kind": "message", "text": "refund"},
    )
    return {**scope, "run_id": rid}


async def test_durable_claim_recovery_and_fence(store):
    from app.db.operations import lease

    scope = await queued_ticket(store)
    args = {"tenant_id": scope["tenant_id"], "run_id": scope["run_id"]}
    results = await asyncio.gather(store.claim_job(**args), store.claim_job(**args))
    (first,) = [r for r in results if r]
    assert first["job"]["text"] == "refund" and not first["recovery"]
    assert await store.renew_job(first, -1)
    second = await store.claim_job(**args)
    assert second["recovery"] and not await store.renew_job(first, 60)
    finish = dict(
        **scope, status="FAILED", ticket_status="MANUAL", response={}, event_type="test", payload={}
    )
    token = lease.set(first["lease_owner"])
    try:
        with pytest.raises(RequestConflict):
            await store.finish_run(**finish)
        lease.set(second["lease_owner"])
        await store.finish_run(**finish)
    finally:
        lease.reset(token)
    assert not await store.claim_job(**args)

    async def operate(action, who="staff", **kw):
        return await store.update_case(**scope, action=action, actor=who, note="test", **kw)

    await operate("CLAIM")
    with pytest.raises(RequestConflict):
        await operate("CLAIM", "other")
    await operate("TRANSFER", target="other")
    await operate("REPLY", "other")
    await operate("HAND_BACK", "other")
    assert (await store.get_ticket(tenant_id=scope["tenant_id"], ticket_id=scope["ticket_id"]))[
        "status"
    ] == "NEED_INFO"


@pytest.mark.parametrize("decision", ["FAIL", "PASS"])
async def test_warehouse_state_and_resume(store, decision):
    scope = await queued_ticket(store)
    args = {"tenant_id": scope["tenant_id"], "run_id": scope["run_id"]}
    await store.claim_job(**args)
    case = dict(stage="AWAITING_SHIPMENT", return_id=scope["run_id"], order_id="o_1002")
    await store.finish_run(
        **scope,
        status="WAITING_USER",
        ticket_status="PROCESSING",
        response={},
        event_type="return_required",
        payload={},
        return_case=case,
    )
    for action in ("SHIP", "RECEIVE", decision):
        result = await store.update_case(**scope, action=action, actor="warehouse", note="evidence")
    with pytest.raises(RequestConflict):
        await store.update_case(**scope, action="PASS", actor="warehouse", note="duplicate")
    if decision == "PASS":
        assert (await store.claim_job(**args))["job"]["kind"] == "inspection"
        await store.finish_run(
            **scope, status="COMPLETED", ticket_status="COMPLETED", response={}, event_type="test", payload={}
        )
    else:
        assert result["status"] == "MANUAL" and not await store.claim_job(**args)


def test_reviewer_claim_reply_and_close(client):
    ticket = client.post("/api/v1/tickets", json={}).json()["ticket_id"]
    url = "/api/v1/tickets/" + ticket
    rid = client.post(url + "/messages", json={"text": "我要人工处理"}).json()["run_id"]

    def operate(user, action):
        return client.post(
            url + "/case",
            headers={"x-user-id": user, "x-reviewer-role": "reviewer"},
            json={"action": action, "run_id": rid, "note": "已联系客户"},
        )

    assert operate("u_demo", "CLAIM").status_code == 403
    assert operate("staff", "CLAIM").status_code == 200
    assert operate("other", "CLOSE").status_code == 409
    assert operate("staff", "REPLY").status_code == 200
    assert operate("staff", "CLOSE").json()["status"] == "CLOSED"
    assert client.get(url + "/history").json()["messages"][-1]["role"] == "reviewer"
    assert client.get(url + "/history", headers={"x-user-id": "other"}).status_code == 404


def test_api_quota_is_scoped_and_replays_are_free(client):
    settings = app.state.deps.settings
    settings.api_user_per_minute = 2
    settings.api_tenant_per_minute = 3
    path = "/api/v1/tickets"
    key = {"Idempotency-Key": "same"}
    first = client.post(path, json={}, headers=key).json()
    post = path + "/" + first["ticket_id"] + "/messages"
    body = {"text": "查询进度", "message_id": "a"}
    response = client.post(post, json=body)
    assert response.status_code == 200
    assert client.post(path, json={}, headers=key).json() == first
    assert client.post(post, json=body).json() == response.json()
    busy = client.post(path, json={})
    assert busy.status_code == 429 and busy.headers["Retry-After"] == "60"
    assert busy.json()["detail"] == "USER_RATE_LIMIT"
    assert client.post(path, json={}, headers={"x-user-id": "u2"}).status_code == 200
    assert client.post(path, json={}, headers={"x-user-id": "u3"}).json()["detail"] == "TENANT_RATE_LIMIT"
    assert client.post(path, json={}, headers={"x-tenant-id": "other"}).status_code == 200
    assert len(app.state.deps.persistence.tickets) == 3


async def test_concurrent_quota_rollback_and_replay(store):
    from app.db.admission import Busy

    limits = Settings(_env_file=None, api_user_per_minute=2, api_tenant_per_minute=100000)
    args = dict(tenant_id="tenant_demo", user_id=str(uuid.uuid4()), intent="UNKNOWN",
                order_id=None, message=None, digest="same", workflow_version="v4", limits=limits)
    results = await asyncio.gather(
        *(store.open_ticket(**args, key=str(n)) for n in range(4)), return_exceptions=True
    )
    assert sum(isinstance(r, Busy) for r in results) == 2, results
    for n, r in enumerate(results):
        if isinstance(r, dict):
            assert await store.open_ticket(**args, key=str(n)) == r
        else:
            assert r.reason == "USER_RATE_LIMIT"
    limits.api_user_per_minute = 3
    rejected = next(i for i, value in enumerate(results) if isinstance(value, Busy))
    assert (await store.open_ticket(**args, key=str(rejected)))["status"] == "NEW"


async def test_capacity_does_not_consume_message_or_version():
    from app.db.admission import Busy

    store = InMemoryPersistence()
    limits = Settings(_env_file=None, agent_tenant_capacity=1)
    actor = dict(tenant_id="t", user_id="u")
    first, second = [
        (await store.create_ticket(**actor, order_id=None, intent="UNKNOWN"))["ticket_id"] for _ in range(2)
    ]
    message = dict(**actor, content="hi", thread_id="t", key="k", message_id=None, digest="x",
                   expected="0", deferred=True, job={"kind": "message"}, limits=limits)
    rid, _ = await store.begin_message(ticket_id=first, **message)
    assert (await store.begin_message(ticket_id=first, **message))[1]["run_id"] == rid
    with pytest.raises(Busy, match="TENANT_QUEUE_FULL"):
        await store.begin_message(ticket_id=second, **message)
    assert not store.messages[second] and store.tickets[second]["version"] == 0
    await store.finish_run(tenant_id="t", ticket_id=first, run_id=rid, status="COMPLETED",
                                ticket_status="CLOSED", event_type="message", response={}, payload={})
    assert (await store.begin_message(ticket_id=second, **message))[0]


def test_queue_filters_before_paging_and_restricts_warehouse_fields(client):
    store = app.state.deps.persistence
    ids = [client.post("/api/v1/tickets", json={}).json()["ticket_id"] for _ in range(3)]
    for i, tid in enumerate(ids):
        store.tickets[tid].update(status="PROCESSING" if i else "MANUAL", active_run_id=tid)
        store.runs[tid] = dict(run_id=tid, ticket_id=tid, case_data={
            "stage": "SHIPPED" if i else "FAILED", "reply": "private", "tracking": "abc"
        })
    warehouse = {"x-user-id": "w", "x-reviewer-role": "warehouse"}
    url = "/api/v1/review/queue?limit=1"
    page = client.get(url, headers=warehouse).json()
    assert page["has_more"] and page["items"][0]["ticket_id"] == ids[1]
    assert "amount_minor" not in page["items"][0] and "reply" not in page["items"][0]["case_data"]
    page = client.get(url + "&offset=1", headers=warehouse).json()
    assert not page["has_more"] and page["items"][0]["ticket_id"] == ids[2]
    reviewer = {"x-user-id": "r", "x-reviewer-role": "reviewer"}
    assert client.get(url + "&status=PROCESSING", headers=reviewer).json()["items"][0]["ticket_id"] == ids[1]
    assert client.get(url + "&offset=-1", headers=warehouse).status_code == 422


def test_trace_id_and_private_responses(client):
    for value in ("caller-123", "bad id with spaces", "x" * 65):
        response = client.post("/api/v1/tickets", json={}, headers={"X-Trace-Id": value})
        assert response.headers["cache-control"] == "no-store"
        trace = response.headers["x-trace-id"]
        if value == "caller-123":
            assert trace == value
        else:
            assert uuid.UUID(trace)
    assert client.post("/api/v1/tickets", json={"initial_message": "x"*8001}).status_code == 422
