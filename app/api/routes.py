"""API 与 SSE（LLD §11）。幂等、版本冲突、事件重放（§18.6）。"""
from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, StreamingResponse
from app.api.jobs import run_job

from app.api.security import Ctx, get_ctx
from app.db.requests import RequestConflict
from app.domain.canonical import payload_hash
from app.domain.input_guard import contains_credential
from app.graph.dialogue import snapshot

router = APIRouter(prefix="/api/v1")

_TICKET_STATUS_BY_RESPONSE = {
    "NEED_INFO": "NEED_INFO",
    "DENIED": "REJECTED",
    "MANUAL": "MANUAL",
    "PROCESSING": "PROCESSING",
    "ANSWER": "CLOSED",
    "SUCCEEDED": "COMPLETED",
    "FAILED": "MANUAL",
    "UNKNOWN": "PENDING_RECONCILE",
}


def _ticket_status_for(response_type: str | None, run_status: str | None) -> str | None:
    """run 终态 -> 工单状态（运营视角的索引状态，不是资金事实）。"""
    if run_status == "WAITING_APPROVAL":
        return "PENDING_APPROVAL"
    if run_status == "WAITING_EXTERNAL":
        return "PROCESSING"
    return _TICKET_STATUS_BY_RESPONSE.get(str(response_type or ""), None)


def _interrupt_payload(result: Any) -> dict | None:
    """提取 LangGraph interrupt() 抛出的 payload（HITL 等待审批）。"""
    items = result.get("__interrupt__") if isinstance(result, dict) else None
    if not items:
        return None
    first = items[0]
    value = getattr(first, "value", None)
    if value is None and isinstance(first, dict):
        value = first.get("value")
    return value if isinstance(value, dict) else {"raw": str(value)}


def _deps(request: Request) -> Any:
    return request.app.state.deps


def _persist(request: Request) -> Any:
    return request.app.state.deps.persistence


def _graph_for_ticket(request: Request, ticket: dict):
    """按工单固定版本选图，避免旧 Checkpoint 被 V4 图恢复。"""
    deps = _deps(request)
    return deps.v4_graph if ticket.get("workflow_version") == "v4" else deps.graph


async def _load_memory(request: Request, state: dict, *, query: str) -> None:
    """把记忆装载进 state：短期跨轮历史 + 滚动摘要 + 情景/语义召回。

    硬约束：记忆仅供理解与措辞（非权威），绝不进入政策/风控/资金裁决；
    任何失败都降级为空，绝不影响本轮请求。
    """
    memory = getattr(_deps(request), "memory", None)
    if memory is None:
        return
    tenant_id = state["tenant_id"]
    ticket_id = state["ticket_id"]
    try:
        conv = await memory.load_conversation(tenant_id=tenant_id, ticket_id=ticket_id)
        history = conv.as_state()
        # A failed history read must not replace the current message with an empty list.
        if state.get("messages") and (not conv.messages or conv.messages[-1] != state["messages"][-1]):
            history["messages"] = [*conv.messages, state["messages"][-1]]
        state.update(history)
        ctx = await memory.build_context(tenant_id=tenant_id, user_id=state["user_id"],
                                        ticket_id=ticket_id, query=query)
        if not ctx.is_empty():
            state["memory_context"] = {"profile": ctx.profile, "episodes": ctx.episodes,
                                       "meta": ctx.meta}
        state["memory_meta"] = {**conv.stats, "recall": ctx.meta}
    except Exception:  # noqa: BLE001 - 记忆失败不得影响主流程
        state["memory_meta"] = {"error": "MEMORY_UNAVAILABLE"}


def _reviewer(ctx, settings):
    allowed = {r.strip().lower() for r in settings.approval_allowed_roles.split(",") if r.strip()}
    return next((r.lower() for r in ctx.roles if r.lower() in allowed), None)


def _uuid(value):
    try:
        return str(uuid.UUID(str(value)))
    except ValueError:
        raise HTTPException(422, "INVALID_ID")


async def _ticket(request, ctx, ticket_id, *, allow_reviewer=False):
    ticket = await _persist(request).get_ticket(tenant_id=ctx.tenant_id, ticket_id=_uuid(ticket_id))
    if not ticket or (ticket["user_id"] != ctx.user_id and not (
            allow_reviewer and _reviewer(ctx, _deps(request).settings))):
        raise HTTPException(404, "TICKET_NOT_FOUND")
    return ticket


def _protect(*values):
    if any(contains_credential(value) for value in values if isinstance(value, str)):
        raise HTTPException(422, "REMOVE_CREDENTIALS")


def _key(key):
    _protect(key)
    if key is not None and (not isinstance(key, str) or not key.strip() or len(key) > 200):
        raise HTTPException(422, "INVALID_IDEMPOTENCY_KEY")
    return key


@router.post("/tickets")
async def create_ticket(body: dict, request: Request, ctx: Ctx = Depends(get_ctx),
                        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")) -> dict:
    for name in ("initial_message", "intent", "order_id"):
        if body.get(name) is not None and not isinstance(body[name], str):
            raise HTTPException(422, "INVALID_TICKET")
    if len(body.get("initial_message") or "") > 8000 or len(body.get("intent") or "") > 64:
        raise HTTPException(422, "INVALID_TICKET")
    if body.get("order_id") and len(body["order_id"]) > 64:
        raise HTTPException(422, "INVALID_ORDER_ID")
    _protect(body.get("initial_message"), body.get("order_id"), body.get("intent"))
    try:
        return await _persist(request).open_ticket(
            tenant_id=ctx.tenant_id, user_id=ctx.user_id, order_id=body.get("order_id"),
            intent=body.get("intent") or "UNKNOWN", message=body.get("initial_message"),
            workflow_version="v4" if _deps(request).settings.workflow_v4_enabled else "v3",
            key=_key(idempotency_key), digest=payload_hash(body), limits=_deps(request).settings)
    except RequestConflict as exc:
        raise HTTPException(409, str(exc))


async def _finish(persist, tenant_id, ticket_id, run_id, result):
    approval = _interrupt_payload(result)
    returned = approval if approval and approval.get("return_id") else None
    if returned:
        approval = None
    status = "WAITING_USER" if returned else "WAITING_APPROVAL" if approval else (result.get("response_status") or "COMPLETED")
    response = {"run_id": run_id, "ticket_id": ticket_id, "status": "QUEUED", "run_status": status,
                "events_url": f"/api/v1/tickets/{ticket_id}/events"}
    if returned:
        response.update(return_case=returned, response_type="RETURN_REQUIRED",
                        response="退货单已创建，请寄回商品并提交退货物流单号。验收通过后进入退款审核。")
    elif approval:
        response["approval"] = approval
    else:
        response.update(response_type=result.get("response_type"), response=result.get("final_response"))
    ticket_status = _ticket_status_for(result.get("response_type"), status)
    if returned:
        ticket_status = "PROCESSING"
    elif result.get("manual_review_task_id") and not result.get("command_ids"):
        ticket_status = "POLICY_REVIEW"
    await persist.finish_run(
        tenant_id=tenant_id, ticket_id=ticket_id, run_id=run_id, status=status,
        ticket_status=ticket_status, response=response, return_case=returned,
        event_type="return_required" if returned else "approval_required" if approval else "message",
        approval_id=approval.get("approval_id") if approval else None,
        command_ids=result.get("command_ids"), dialogue=snapshot(result, status),
        payload=returned or approval or {"text": result.get("final_response") or "", "run_status": status})
    return response


@router.post("/tickets/{ticket_id}/messages")
async def append_message(ticket_id: str, body: dict, request: Request, ctx: Ctx = Depends(get_ctx),
                         if_match: str | None = Header(default=None, alias="If-Match"),
                         idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")) -> dict:
    persist = _persist(request)
    ticket = await _ticket(request, ctx, ticket_id)
    ticket_id = str(ticket["ticket_id"])
    text = body.get("text")
    thread_id = body.get("thread_id") or str(uuid.uuid4())
    if not isinstance(text, str) or not text.strip() or not isinstance(thread_id, str):
        raise HTTPException(422, "INVALID_MESSAGE")
    if "claim_at" in body:
        raise HTTPException(422, "CLAIM_TIME_SERVER_MANAGED")
    if len(text)>8000 or len(thread_id)>128:
        raise HTTPException(422, "MESSAGE_TOO_LONG")
    _protect(text, thread_id)
    message_id = _key(body.get("message_id"))
    try:
        run_id, replay = await persist.begin_message(
            tenant_id=ctx.tenant_id, user_id=ctx.user_id, ticket_id=ticket_id, thread_id=thread_id,
            content=text, message_id=message_id, expected=if_match, digest=payload_hash(body),
            limits=_deps(request).settings, key=_key(idempotency_key) or message_id, deferred=_deps(request).settings.deferred,
            job={"kind":"message", "text":text, "trace_id":ctx.trace_id,
                 "claim_at":datetime.now(timezone(timedelta(hours=8))).isoformat()})
    except RequestConflict as exc:
        raise HTTPException(409, str(exc))
    if replay:
        return replay

    return await _dispatch(request, ctx.tenant_id, ticket_id, run_id)


async def _dispatch(request, tenant_id, ticket_id, run_id):
    settings = _deps(request).settings
    if not settings.deferred:
        work = await _persist(request).claim_job(tenant_id=tenant_id, run_id=run_id,
                                                 seconds=settings.agent_lease_seconds)
        if work:
            try:
                return await run_job(request.app, work)
            except RequestConflict as exc:
                raise HTTPException(409, str(exc))
    return {"ticket_id":ticket_id, "run_id":run_id, "status":"QUEUED", "run_status":"QUEUED",
            "events_url":f"/api/v1/tickets/{ticket_id}/events"}


@router.get("/tickets/{ticket_id}")
async def get_ticket(ticket_id: str, request: Request, ctx: Ctx = Depends(get_ctx)) -> dict:
    return await _ticket(request, ctx, ticket_id, allow_reviewer=True)


@router.post("/tickets/{ticket_id}/approval")
async def decide_approval(ticket_id: str, body: dict, request: Request, ctx: Ctx = Depends(get_ctx)) -> dict:
    persist = _persist(request)
    role = _reviewer(ctx, _deps(request).settings)
    if not role:
        raise HTTPException(403, "REVIEWER_ROLE_NOT_ALLOWED")
    ticket = await _ticket(request, ctx, ticket_id, allow_reviewer=True)
    ticket_id = str(ticket["ticket_id"])
    if ctx.user_id == ticket["user_id"]:
        raise HTTPException(403, "SELF_APPROVAL_FORBIDDEN")
    approval_id = _uuid(body.get("approval_id"))
    comment = body.get("comment")
    if comment is not None and (not isinstance(comment, str) or len(comment) > 1000):
        raise HTTPException(422, "INVALID_COMMENT")
    _protect(comment)
    decision = body.get("decision")
    if decision not in ("APPROVED", "REJECTED"):
        raise HTTPException(400, "INVALID_DECISION")
    run_id = str(ticket["active_run_id"]) if ticket.get("active_run_id") else None
    if not run_id or not await persist.decide_approval(
            tenant_id=ctx.tenant_id, ticket_id=ticket_id, run_id=run_id, approval_id=approval_id,
            decision=decision, reviewer_id=ctx.user_id, reviewer_role=role, comment=body.get("comment"),
            deferred=_deps(request).settings.deferred):
        raise HTTPException(409, "APPROVAL_NOT_PENDING")
    await persist.append_ticket_event(tenant_id=ctx.tenant_id, ticket_id=ticket_id, event_type="approval",
                                      payload={"approval_id": approval_id, "decision": decision,
                                               "reviewer_role": role})
    response = await _dispatch(request, ctx.tenant_id, ticket_id, run_id)
    return {**response, "approval_id": approval_id, "decision": decision,
            "resumed": response["run_status"] not in ("FAILED","QUEUED")}


@router.get("/tickets/{ticket_id}/events")
async def sse_events(ticket_id: str, request: Request, ctx: Ctx = Depends(get_ctx),
                     last_event_id: str | None = Header(default=None, alias="Last-Event-ID")):
    persist = _persist(request)
    ticket = await _ticket(request, ctx, ticket_id, allow_reviewer=True)
    ticket_id = str(ticket["ticket_id"])
    start = int(last_event_id) if (last_event_id and last_event_id.isdigit()) else 0

    async def gen():
        cursor = start
        idle = 0
        while True:
            events = await persist.list_events(tenant_id=ctx.tenant_id, ticket_id=ticket_id, after_sequence=cursor)
            for e in events:
                cursor = e["seq"]
                payload = e["payload"]
                if e["type"] == "case_update":
                    change = json.loads(payload) if isinstance(payload,str) else payload
                    payload = {k:change.get(k) for k in ("run_id","stage","action")}
                    if change.get("action") in ("REPLY","CLOSE","HAND_BACK"):
                        payload["text"] = change.get("note")
                data = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
                yield f"id: {e['seq']}\nevent: {e['type']}\ndata: {data}\n\n"
            if events:
                idle = 0
            else:
                idle += 1
                if idle > 60:  # ~30s 无新事件 -> 发心跳
                    yield ": heartbeat\n\n"
                    idle = 0
            await asyncio.sleep(0.5)

    return StreamingResponse(gen(), media_type="text/event-stream")


@router.get("/review", response_class=HTMLResponse, include_in_schema=False)
async def review_console():
    return HTMLResponse(Path(__file__).with_name("review.html").read_text(encoding="utf-8"),
                        headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY",
                                 "Referrer-Policy": "no-referrer",
                                 "Content-Security-Policy": "default-src 'none'; script-src 'unsafe-inline'; "
                                 "style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'"})


@router.get("/review/queue")
async def review_queue(request: Request, ctx: Ctx = Depends(get_ctx),
                       offset: int = Query(0, ge=0, le=10000000), limit: int = Query(100, ge=1, le=100),
                       status: str | None = Query(None, max_length=32)):
    settings = _deps(request).settings
    reviewer = _reviewer(ctx, settings)
    if not reviewer and settings.warehouse_role not in ctx.roles:
        raise HTTPException(403, "REVIEWER_ROLE_NOT_ALLOWED")
    if status and status not in {"MANUAL", "PENDING_APPROVAL", "PROCESSING", "POLICY_REVIEW", "PENDING_RECONCILE"}:
        raise HTTPException(422, "INVALID_QUEUE_STATUS")
    rows = await _persist(request).review_queue(ctx.tenant_id, limit=limit+1, offset=offset,
                                                status=status or None, warehouse=not reviewer)
    items = rows[:limit]
    if not reviewer:
        items = [
            {**{k: row.get(k) for k in ("ticket_id", "order_id", "intent", "run_id", "status")},
             "case_data": {k: row["case_data"].get(k) for k in ("stage", "tracking", "receipt", "return_id", "items")}}
            for row in items
        ]
    return {"items": items, "has_more": len(rows) > limit, "roles":ctx.roles, "user":ctx.user_id,
            "warehouse": settings.warehouse_role in ctx.roles, "reviewer":bool(reviewer)}


@router.get("/tickets/{ticket_id}/history")
async def ticket_history(ticket_id: str, request: Request, ctx: Ctx = Depends(get_ctx)):
    ticket = await _ticket(request, ctx, ticket_id, allow_reviewer=True)
    rows = await _persist(request).list_messages(tenant_id=ctx.tenant_id, ticket_id=str(ticket["ticket_id"]),limit=40)
    return {"messages":[{k:r.get(k) for k in ("role","content","created_at")} for r in rows
                         if r["role"] in ("assistant","user","reviewer")]}


@router.post("/tickets/{ticket_id}/case")
async def case_action(ticket_id: str, body: dict, request: Request, ctx: Ctx = Depends(get_ctx)):
    action = body.get("action")
    rid = _uuid(body.get("run_id"))
    note, target = body.get("note",""), body.get("target")
    if not isinstance(note,str) or len(note)>500 or not isinstance(action,str):
        raise HTTPException(422,"INVALID_INPUT")
    _protect(note, target)
    if action not in ("CLAIM","RELEASE","TRANSFER") and not note.strip():
        raise HTTPException(422,"EVIDENCE_OR_REPLY_REQUIRED")
    if action == "TRANSFER" and (not isinstance(target,str) or not target.strip() or len(target)>100):
        raise HTTPException(422,"INVALID_ASSIGNEE")
    settings = _deps(request).settings
    store = _persist(request)
    ticket = await store.get_ticket(tenant_id=ctx.tenant_id,ticket_id=_uuid(ticket_id))
    if not ticket:
        raise HTTPException(404,"TICKET_NOT_FOUND")
    if action=="SHIP":
        if ticket["user_id"]!=ctx.user_id or len(note)>80:
            raise HTTPException(403,"OWNER_REQUIRED")
    elif ticket["user_id"]==ctx.user_id or target == ticket["user_id"]:
        raise HTTPException(403,"SELF_REVIEW_FORBIDDEN")
    elif action in ("RECEIVE","PASS","FAIL"):
        if settings.warehouse_role not in ctx.roles:
            raise HTTPException(403,"WAREHOUSE_REQUIRED")
    elif action not in ("CLAIM","TRANSFER","RELEASE","REPLY","CLOSE","HAND_BACK","RECHECK") or not _reviewer(ctx,settings):
        raise HTTPException(403,"REVIEWER_REQUIRED")
    try:
        result = await store.update_case(ctx.tenant_id, str(ticket["ticket_id"]), rid, action, ctx.user_id,
                                         note.strip(), target, finance="finance" in ctx.roles,
                                         deferred=settings.deferred)
    except RequestConflict as exc:
        raise HTTPException(409,str(exc))
    except PermissionError:
        raise HTTPException(403,"FINANCE_REQUIRED")
    if action=="PASS":
        return await _dispatch(request,ctx.tenant_id,str(ticket["ticket_id"]),rid)
    return result
