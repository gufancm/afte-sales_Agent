"""Use disposable migrated databases only for the optional cross-process exercise."""

import asyncio
import json
import os
from unittest.mock import patch

import httpx
import pytest

from app.config import Settings, get_settings
from app.mcp.client import HttpOMS, HttpTMS
from app.saga.dispatcher import SagaDispatcher


@pytest.mark.asyncio
async def test_external_actions_default_closed():
    dispatcher = SagaDispatcher(
        orders=HttpOMS("https://oms.invalid"), logistics=HttpTMS("https://tms.invalid"), finance=None
    )
    for action in ("CREATE_RESHIPMENT", "INTERCEPT_PARCEL", "EXPEDITE_DELIVERY", "REQUEST_RETURN_REFUND"):
        response = await dispatcher.dispatch(dict(action=action, tenant_id="test", idempotency_key="demo"))
        assert response["status"] == "FAILED_CONFIRMED"


async def test_reshipment_quantity_and_line_are_dispatched():
    from app.mcp.mocks.inmemory import InMemoryOMS

    result = await SagaDispatcher(orders=InMemoryOMS(), logistics=None, finance=None).dispatch(
        {
            "action": "CREATE_RESHIPMENT",
            "tenant_id": "test",
            "order_id": "o",
            "idempotency_key": "key",
            "payload": json.dumps({"sku_ids": ["sku_a"], "quantity": 2, "order_line_id": "l1"}),
        }
    )
    assert (result["sku_ids"], result["order_line_id"], result["quantity"]) == (["sku_a"], "l1", 2)


@pytest.mark.parametrize("key,expected", [(None, "WAITING"), ("old", "WAITING"), ("current", "COMPLETED")])
async def test_reshipment_requires_matching_receipt(key, expected):
    from types import SimpleNamespace
    from app.mcp.mocks.inmemory import InMemoryOMS
    from app.saga.results import verify_business_authority

    oms = InMemoryOMS()
    if key:
        await oms.create_reshipment(tenant_id="t", order_id="o", sku_ids=["sku"], idempotency_key=key)
    oms.seed_reshipment_status("o", "SHIPPED")
    command = dict(action="CREATE_RESHIPMENT", order_id="o", status="UNKNOWN", idempotency_key="current")
    assert await verify_business_authority({"tenant_id": "t"}, SimpleNamespace(orders=oms), command) == expected


@pytest.mark.parametrize("status", ["UNKNOWN", "IN_FLIGHT", "CONFIRMED"])
async def test_unrelated_tracking_receipt_requires_manual_review(status):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from app.mcp.mocks.inmemory import InMemoryTMS
    from scripts.run_worker import _reconcile_once

    logistics = InMemoryTMS()
    await logistics.expedite_delivery(tenant_id="t", waybill_no="wb", idempotency_key="previous")
    store = AsyncMock()
    store.claim_due_reconciliation.return_value = dict(
        task_id="task", tenant_id="t", command_id="cid", attempt_count=10
    )
    store.list_command_statuses.return_value = [
        dict(action="EXPEDITE_DELIVERY", waybill_no="wb", idempotency_key="new", status=status)
    ]
    assert await _reconcile_once(SimpleNamespace(persistence=store, logistics=logistics))
    store.reconcile_command_result.assert_not_awaited()
    store.complete_reconciliation.assert_awaited_once_with(
        task_id="task", status="MANUAL_RECONCILE", next_run_at_seconds=0
    )


def test_production_requires_durable_storage():
    s = Settings(_env_file=None, app_env="production", checkpoint_backend="memory")
    with pytest.raises(RuntimeError, match="Postgres"):
        s.check_deployment()
    assert s.deferred


@pytest.mark.skipif(
    not all(os.getenv(k) for k in ("TEST_APP_DSN", "TEST_REQUEST_DSN", "CHECKPOINT_TEST_DSN")),
    reason="requires isolated PostgreSQL app, worker and checkpoint roles",
)
def test_restart_after_warehouse_and_approval(monkeypatch):
    import sys

    loop = asyncio.SelectorEventLoop() if sys.platform == "win32" else asyncio.new_event_loop()
    try:
        loop.run_until_complete(_return_flow(monkeypatch))
    finally:
        loop.close()
        get_settings.cache_clear()


async def _return_flow(monkeypatch):
    from app.main import app, lifespan
    from app.mcp.mocks.server import app as mock
    from app.db.persistence import SqlPersistence
    from app.db.engine import make_engine, make_sessionmaker
    from app.api.jobs import run_job
    from app.domain.schemas import DecisionProposal
    from test_worker_and_hitl import StubLLM

    class Model(StubLLM):
        async def structured(self, **kw):
            if kw["schema_model"] is DecisionProposal:
                return DecisionProposal(
                    decision="ALLOW",
                    action="REQUEST_RETURN_REFUND",
                    order_id="o_1002",
                    sku_ids=["sku_a1"],
                    amount_minor=1000,
                    evidence_ids=json.loads(kw["messages"][-1]["content"])["evidence_ids"],
                ), {}
            return await super().structured(**kw)

    url = "http://mcp-mock:9100"
    env = dict(
        APP_ENV="development",
        DATABASE_URL=os.environ["TEST_APP_DSN"],
        WORKER_DATABASE_URL=os.environ["TEST_REQUEST_DSN"],
        AGENT_ASYNC_ENABLED="true",
        CHECKPOINT_BACKEND="postgres",
        CHECKPOINT_STRICT="true",
        CHECKPOINT_DATABASE_URL=os.environ["CHECKPOINT_TEST_DSN"],
        WORKFLOW_V4_ENABLED="true",
        LLM_MODEL="",
        LLM_MODEL_SMALL="",
        EMBEDDING_MODEL="",
        RAG_BACKEND="memory",
        OMS_MCP_URL=url,
        TMS_MCP_URL=url,
        FINANCE_MCP_URL=url,
        MCP_SERVICE_TOKEN="",
        FINANCE_REAL_WRITES_ENABLED="false",
    )
    for key, val in env.items():
        monkeypatch.setenv(key, val)
    get_settings.cache_clear()
    s = get_settings()
    engine = make_engine(s.model_copy(update={"database_url": s.worker_database_url}))
    queue = SqlPersistence(make_sessionmaker(engine))

    async def claim_ready(rid):
        from sqlalchemy import text

        async with engine.connect() as conn:
            assert await conn.scalar(
                text("SELECT lease_until IS NULL FROM ticket_runs WHERE run_id=:rid AND status='QUEUED'"),
                {"rid": rid},
            )
        return await queue.claim_job(run_id=rid)

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"x-tenant-id": "tenant_demo", "x-user-id": "u_demo"},
        ) as client:
            original = httpx.AsyncClient

            def mock_client(**kwargs):
                return original(**kwargs, transport=httpx.ASGITransport(app=mock))

            with patch("httpx.AsyncClient", mock_client):
                async with lifespan(app):
                    await queue.heartbeat("saga")
                    await queue.heartbeat("agent")
                    assert (await client.get("/ready")).status_code == 200
                    with patch.object(app.state.deps.persistence, "health", return_value={"agent": (61, {})}):
                        probe = await client.get("/ready")
                        assert probe.status_code == 503
                        assert probe.json()["stale_workers"] == ["agent", "saga"]
                    ticket = (await client.post("/api/v1/tickets", json={})).json()["ticket_id"]
                    route = "/api/v1/tickets/" + ticket
                    response = (
                        await client.post(
                            route + "/messages",
                            json={"text": "订单 o_1002 衣服破损，我要退货退款", "message_id": "once"},
                        )
                    ).json()
                    assert response["run_status"] == "QUEUED"
                    rid = response["run_id"]
                async with lifespan(app):
                    app.state.deps.llm = Model(order_id="o_1002", sku_id="sku_a1", reason_code="DAMAGED")
                    result = await run_job(app, await queue.claim_job(run_id=rid))
                    assert result["return_case"]["stage"] == "AWAITING_SHIPMENT"
                    for action in ("SHIP", "RECEIVE", "PASS"):
                        headers = (
                            {}
                            if action == "SHIP"
                            else {"x-user-id": "warehouse1", "x-reviewer-role": "warehouse"}
                        )
                        r = await client.post(
                            route + "/case",
                            json={"run_id": rid, "action": action, "note": "evidence"},
                            headers=headers,
                        )
                        assert r.status_code == 200
                    result = await run_job(app, await claim_ready(rid))
                    r = await client.post(
                        route + "/approval",
                        json={"approval_id": result["approval"]["approval_id"], "decision": "APPROVED"},
                        headers={"x-user-id": "staff", "x-reviewer-role": "reviewer"},
                    )
                    assert r.json()["run_status"] == "QUEUED"
                    work = await claim_ready(rid)
                    assert await queue.renew_job(work, -1)
                async with lifespan(app):
                    work = await queue.claim_job(run_id=rid)
                    assert work["recovery"]
                    last = await run_job(app, work)
                    assert last["run_status"] == "WAITING_EXTERNAL"
                    (cid,) = await queue.commands_for_run(work)
                    command = await queue.claim_next_command(command_id=cid)
                    assert command["return_verified"]
                    tools = app.state.deps.tools
                    result = await SagaDispatcher(
                        orders=tools.orders, logistics=tools.logistics, finance=tools.finance
                    ).dispatch(command)
                    status = await queue.mark_command_result(
                        command_id=cid, tenant_id="tenant_demo", result=result
                    )
                    assert status == "CONFIRMED"
                    assert not await queue.claim_job(run_id=rid)
    finally:
        await engine.dispose()
