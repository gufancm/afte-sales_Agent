"""Shared authority checks and asynchronous completion of API runs."""
from __future__ import annotations

import logging

from app.domain.enums import Action
from app.graph.deps import Deps

logger = logging.getLogger(__name__)
REFUND_ACTIONS = (Action.REQUEST_REFUND_ONLY.value, Action.REQUEST_RETURN_REFUND.value)
INTERCEPT_DONE_STATES = ("INTERCEPTED", "SUCCESS", "SUCCEEDED", "COMPLETED")
RESHIPMENT_DONE_STATES = ("SHIPPED", "DELIVERED", "RECEIVED", "COMPLETED")
RESHIPMENT_FAILED_STATES = ("FAILED", "CANCELLED", "REJECTED")
DISPATCH_DONE_STATES = ("ACCEPTED", "EXPEDITED", "IN_PROGRESS", "COMPLETED")
DISPATCH_FAILED_STATES = ("FAILED", "REJECTED", "CANCELLED")
INTERCEPT_FAILED_STATES = ("FAILED", "REJECTED", "CANCELLED")


async def verify_business_authority(state, deps: Deps, command: dict) -> str:
    """命令确认后回查业务权威系统。返回 COMPLETED / WAITING / FAILED。"""
    action = command.get("action")
    if action in REFUND_ACTIONS:
        rrid = state.get("refund_request_id") or command.get("refund_request_id")
        if not rrid:
            return "WAITING"
        st = await deps.finance.get_refund_status(tenant_id=state["tenant_id"], refund_request_id=rrid)
        s = (st or {}).get("status", "UNKNOWN")
        if s in ("SUCCEEDED", "SETTLED"):
            return "COMPLETED"
        if s == "FAILED_CONFIRMED":
            return "FAILED"
        return "WAITING"
    # Order and waybill numbers can be reused across multiple business operations.
    key = command.get("idempotency_key")
    if not key:
        return "WAITING"
    if action == Action.INTERCEPT_PARCEL.value:
        waybill = command.get("waybill_no") or (state.get("logistics_snapshot") or {}).get("waybill_no") \
            or (state.get("slots") or {}).get("waybill_no")
        if not waybill:
            return "WAITING"
        st = await deps.logistics.get_interception_status(tenant_id=state["tenant_id"], waybill_no=waybill)
        if not st or st.get("waybill_no") != waybill or st.get("idempotency_key") != key:
            return "WAITING"
        s = str((st or {}).get("intercept_command_status") or (st or {}).get("status") or "UNKNOWN")
        if s in INTERCEPT_DONE_STATES:
            return "COMPLETED"
        if s in INTERCEPT_FAILED_STATES:
            return "FAILED"
        return "WAITING"
    if action == Action.CREATE_RESHIPMENT.value:
        order_id = (command.get("order_id") or (state.get("order_snapshot") or {}).get("order_id")
                    or (state.get("slots") or {}).get("order_id"))
        if not order_id:
            return "WAITING"
        st = await deps.orders.get_reshipment_status(tenant_id=state["tenant_id"], order_id=order_id)
        if st.order_id != order_id or st.idempotency_key != key:
            return "WAITING"
        s = st.reshipment_status or "UNKNOWN"
        if s in RESHIPMENT_DONE_STATES:
            return "COMPLETED"
        if s in RESHIPMENT_FAILED_STATES:
            return "FAILED"
        return "WAITING"
    if action == Action.EXPEDITE_DELIVERY.value:
        waybill = (command.get("waybill_no") or (state.get("logistics_snapshot") or {}).get("waybill_no")
                   or (state.get("slots") or {}).get("waybill_no"))
        if not waybill:
            return "WAITING"
        st = await deps.logistics.get_dispatch_status(tenant_id=state["tenant_id"], waybill_no=waybill)
        if st.waybill_no != waybill or st.idempotency_key != key:
            return "WAITING"
        s = st.dispatch_status or "UNKNOWN"
        if s in DISPATCH_DONE_STATES:
            return "COMPLETED"
        if s in DISPATCH_FAILED_STATES:
            return "FAILED"
        return "WAITING"
    # 其它动作无权威端口：不谎报完成，交对账收敛
    return "WAITING"


async def publish_results(deps):
    """Retry after a worker restart. Only the successful state transition emits SSE."""
    for run in await deps.persistence.pending_results():
        try:
            await _publish_run(deps, run)
        except Exception:
            logger.exception("Result verification failed for run %s", run["run_id"])


async def _publish_run(deps, run):
    tenant = run["tenant_id"]
    ids = run["command_ids"]
    commands = await deps.persistence.list_command_statuses(tenant_id=tenant, command_ids=ids)
    if not commands or {c["command_id"] for c in commands} != set(ids):
        return
    results = []
    for command in commands:
        status = command["status"]
        if status in ("FAILED_CONFIRMED", "CANCELLED"):
            results.append("FAILED")
        elif command.get("manual"):
            results.append("MANUAL")
        elif status in ("CONFIRMED", "IN_FLIGHT"):
            verdict = await verify_business_authority(run, deps, command)
            if status == "IN_FLIGHT" and verdict in ("COMPLETED", "FAILED"):
                await deps.persistence.reconcile_command_result(
                    command_id=command["command_id"],
                    result={"status": "SUCCEEDED" if verdict == "COMPLETED" else "FAILED_CONFIRMED"})
            results.append(verdict)
        else:
            results.append("WAITING")
    if "FAILED" in results:
        outcome = dict(run_status="FAILED", ticket_status="MANUAL", response_type="FAILED",
                       response="本次操作未完成，已转人工跟进。")
    elif "MANUAL" in results:
        outcome = dict(run_status="COMPLETED", ticket_status="PENDING_RECONCILE", response_type="MANUAL",
                       response="暂时无法确认执行结果，已转人工核实。")
    elif all(result == "COMPLETED" for result in results):
        outcome = dict(run_status="COMPLETED", ticket_status="COMPLETED", response_type="SUCCEEDED",
                       response="您的售后申请已处理完成。")
    else:
        return
    await deps.persistence.close_external_run(tenant_id=tenant, ticket_id=run["ticket_id"],
                                               run_id=run["run_id"], outcome=outcome)
