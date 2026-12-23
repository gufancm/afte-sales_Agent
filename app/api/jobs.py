"""One durable execution path for inline HTTP and asynchronous graph workers."""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from types import SimpleNamespace

from langgraph.types import Command

from app.db.operations import RequestConflict, lease
from app.domain.input_guard import preflight
from app.observability import metrics as M
from app.llm.budget import Allowance, current_allowance

log = logging.getLogger(__name__)


async def _pulse(store, work, seconds, task):
    while True:
        await asyncio.sleep(seconds / 3)
        try:
            if await store.renew_job(work, seconds):
                continue
        except Exception:
            log.exception("Cannot renew graph lease run=%s", work["run_id"])
        task.cancel()
        return


async def _recover(store, graph, cfg, work):
    """Recover committed effects first. Never replay an uncertain external operation."""
    ids = await store.commands_for_run(work)
    if ids:
        return {
            "command_ids": ids,
            "response_type": "PROCESSING",
            "response_status": "WAITING_EXTERNAL",
            "final_response": "操作已提交，正在核实结果。",
        }
    saved = await graph.aget_state(cfg)
    if saved.values and not saved.next and saved.values.get("response_type"):
        return saved.values
    interrupts = [i for task in saved.tasks for i in task.interrupts]
    if interrupts:
        pending = interrupts[0].value
        job = work["job"]
        for key in ("approval_id", "return_id"):
            if job.get(key) and job.get(key) == pending.get(key):
                return await graph.ainvoke(Command(resume=job), config=cfg)
        return {**saved.values, "__interrupt__": interrupts}
    raise RuntimeError("UNCERTAIN_RUN")


async def execute(app, work):
    from app.api.routes import _finish, _load_memory

    deps = app.state.deps
    store = deps.persistence
    tenant, tid, rid = (work[k] for k in ("tenant_id", "ticket_id", "run_id"))
    scope = dict(tenant_id=tenant, ticket_id=tid, run_id=rid)
    graph = deps.v4_graph if work["workflow_version"] == "v4" else deps.graph
    cfg = {"configurable": {"thread_id": f"{tid}:{rid}"}}
    job = work["job"]
    if work["recovery"]:
        M.RECOVERY.inc()
        result = await _recover(store, graph, cfg, work)
    elif job["kind"] == "message":
        state = {
            **scope,
            "user_id": work["user_id"],
            "thread_id": work["thread_id"],
            "trace_id": job["trace_id"],
            "claim_at": job["claim_at"],
            "messages": [{"role": "user", "content": job["text"]}],
            "dialogue": await store.load_dialogue(**scope),
        }
        if not preflight(job["text"]):
            await _load_memory(SimpleNamespace(app=app), state, query=job["text"])
        result = await graph.ainvoke(state, config=cfg)
    else:
        saved = await graph.aget_state(cfg)
        pauses = [i.value for task in saved.tasks for i in task.interrupts]
        key = "approval_id" if job["kind"] == "approval" else "return_id"
        if len(pauses) != 1 or not job.get(key) or pauses[0].get(key) != job[key]:
            raise RuntimeError("CHECKPOINT_MISMATCH")
        result = await graph.ainvoke(Command(resume=job), config=cfg)
    return await _finish(store, tenant, tid, rid, result)


async def run_job(app, work):
    from app.api.routes import _finish

    deps = app.state.deps
    store = deps.persistence
    started = asyncio.get_running_loop().time()
    seconds = deps.settings.agent_lease_seconds
    token = lease.set(work["lease_owner"])
    budget = current_allowance.set(Allowance(deps.settings.llm_run_token_budget, deps.settings.llm_run_call_limit))
    task = asyncio.create_task(execute(app, work))
    pulse = asyncio.create_task(_pulse(store, work, seconds, task))
    try:
        async with asyncio.timeout(deps.settings.agent_run_timeout_seconds):
            result = await task
        M.JOBS.labels(outcome="complete").inc()
        return result
    except asyncio.CancelledError:
        if asyncio.current_task().cancelling():
            raise
        raise RequestConflict("LOST_LEASE")
    except Exception as exc:
        if isinstance(exc, RequestConflict) and str(exc) == "LOST_LEASE":
            raise
        log.error("Graph run interrupted run=%s error=%s", work["run_id"], type(exc).__name__)
        M.JOBS.labels(outcome="exception").inc()
        ids = await store.commands_for_run(work)
        result = (
            {
                "command_ids": ids,
                "response_status": "WAITING_EXTERNAL",
                "response_type": "PROCESSING",
                "final_response": "操作已提交，正在核实结果。",
            }
            if ids
            else {
                "response_status": "FAILED",
                "response_type": "MANUAL",
                "final_response": "处理已中断，已转人工核实。",
            }
        )
        return await _finish(store, work["tenant_id"], work["ticket_id"], work["run_id"], result)
    finally:
        pulse.cancel()
        with suppress(asyncio.CancelledError):
            await pulse
        M.JOB_SECONDS.observe(asyncio.get_running_loop().time() - started)
        current_allowance.reset(budget)
        lease.reset(token)
