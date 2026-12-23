"""Durable graph jobs and operator handoff. PostgreSQL and in-process tests use the same transitions."""

from __future__ import annotations

import json
import uuid
from contextvars import ContextVar
from datetime import datetime, timezone, timedelta

from sqlalchemy import text

from app.db.engine import system_transaction, tenant_transaction
from app.domain.canonical import sha256_hex

# Not part of LangGraph state: an old checkpoint must never restore a lease.
lease = ContextVar("agent_lease", default=None)


class RequestConflict(ValueError):
    pass


def decoded(value):
    return json.loads(value) if isinstance(value, str) else value or {}


def now():
    return datetime.now(timezone.utc)


async def fence(s, tenant, rid):
    if lease.get() and not await s.scalar(
        text("""
        SELECT 1 FROM ticket_runs WHERE tenant_id=:ten AND run_id=:rid
          AND lease_owner=:token AND lease_until>now() AND status='RUNNING' FOR UPDATE
    """),
        dict(ten=tenant, rid=rid, token=lease.get()),
    ):
        raise RequestConflict("LOST_LEASE")


def check_memory_lease(run):
    if lease.get() and (run.get("lease_owner") != lease.get() or run.get("lease_until") <= now()):
        raise RequestConflict("LOST_LEASE")


def transition(row, action, actor, note, target, *, finance=False):
    """State machine under a ticket + active run lock. Never assert settlement from a UI action."""
    case = dict(decoded(row.get("case_data")))
    owner, stage = case.get("assignee"), case.get("stage")
    status, run_status = row["ticket_status"], row["status"]
    if row.get("job"):
        raise RequestConflict("ACTIVE_RUN")
    event = {"action": action, "actor": actor, "note": note}
    job = None
    if action in ("SHIP", "RECEIVE", "PASS", "FAIL", "EXPIRE"):
        expected = {"SHIP": "AWAITING_SHIPMENT", "RECEIVE": "SHIPPED", "PASS": "RECEIVED", "FAIL": "RECEIVED"}
        if (
            run_status != "WAITING_USER"
            or stage not in ("AWAITING_SHIPMENT", "SHIPPED", "RECEIVED")
            or (action != "EXPIRE" and stage != expected[action])
        ):
            raise RequestConflict("RETURN_STATE_CHANGED")
        expired = bool(row.get("return_deadline") and row["return_deadline"] <= now())
        if expired != (action == "EXPIRE"):
            raise RequestConflict("RETURN_DEADLINE")
        if action == "SHIP":
            case.update(stage="SHIPPED", tracking=note)
        elif action == "RECEIVE":
            case.update(stage="RECEIVED", receipt=note, receiver=actor)
        elif action == "PASS":
            case.update(stage="PASSED", inspection=note, inspector=actor)
            job = {"kind": "inspection", "return_id": case["return_id"]}
            status, run_status = "PROCESSING", "QUEUED"
        else:
            case.update(stage="FAILED" if action == "FAIL" else "EXPIRED", inspection=note)
            status, run_status = "MANUAL", "FAILED"
    else:
        if status not in ("MANUAL", "POLICY_REVIEW", "PENDING_RECONCILE"):
            raise RequestConflict("NOT_MANUAL")
        if status == "PENDING_RECONCILE" and not finance:
            raise PermissionError("FINANCE_REQUIRED")
        if action == "CLAIM" and not owner:
            case["assignee"] = actor
        elif owner != actor:
            raise RequestConflict("CLAIM_REQUIRED")
        elif action in ("TRANSFER", "RELEASE"):
            case["assignee"] = target if action == "TRANSFER" else None
            event["target"] = case["assignee"]
        elif action == "RECHECK":
            if not finance or not row.get("command_ids"):
                raise PermissionError("FINANCE_REQUIRED")
            case.update(assignee=None, recheck=note)
            status, run_status = "PROCESSING", "WAITING_EXTERNAL"
        elif action == "REPLY":
            case["reply"] = note
        elif action in ("CLOSE", "HAND_BACK"):
            if status == "PENDING_RECONCILE" or row.get("unsettled"):
                raise RequestConflict("RECONCILIATION_REQUIRED")
            case.update(resolution=note, assignee=None)
            status, run_status = (
                ("CLOSED", "COMPLETED") if action == "CLOSE" else ("NEED_INFO", "WAITING_USER")
            )
        else:
            raise RequestConflict("INVALID_ACTION")
    case["last_action"] = action
    return case, status, run_status, event, job


class SqlOperations:
    async def claim_job(self, *, tenant_id=None, run_id=None, seconds=90):
        # Targeted synchronous dispatch uses the API role. Cross-tenant polling uses Worker only.
        tx = tenant_transaction(self.sf, tenant_id) if tenant_id else system_transaction(self.sf)
        async with tx as s:
            row = (
                (
                    await s.execute(
                        text("""
                WITH pick AS (
                  SELECT r.run_id,r.lease_owner IS NOT NULL AS recovery,t.user_id,t.workflow_version
                  FROM ticket_runs r JOIN aftersale_tickets t ON t.active_run_id=r.run_id
                    AND r.ticket_id=t.ticket_id AND t.tenant_id=r.tenant_id
                  WHERE r.job IS NOT NULL AND r.status IN ('QUEUED','RUNNING')
                    AND (CAST(:rid AS uuid) IS NULL OR r.run_id=:rid)
                    AND (r.lease_until IS NULL OR r.lease_until<=now()
                         OR (r.run_id=:rid AND r.lease_owner IS NULL))
                  ORDER BY r.updated_at LIMIT 1 FOR UPDATE OF r SKIP LOCKED
                )
                UPDATE ticket_runs r SET lease_owner=gen_random_uuid(),
                  lease_until=now()+CAST(:seconds AS int)*interval '1 second',status='RUNNING',updated_at=now()
                FROM pick p WHERE r.run_id=p.run_id
                RETURNING r.tenant_id,r.ticket_id::text,r.run_id::text,r.thread_id,r.job,
                  r.lease_owner::text,p.recovery,p.user_id,p.workflow_version
            """),
                        dict(rid=run_id, seconds=seconds),
                    )
                )
                .mappings()
                .first()
            )
            if row:
                return {**row, "job": decoded(row["job"])}

    async def renew_job(self, work, seconds):
        async with tenant_transaction(self.sf, work["tenant_id"]) as s:
            return bool(
                await s.scalar(
                    text("""
                UPDATE ticket_runs SET lease_until=now()+CAST(:seconds AS int)*interval '1 second'
                WHERE tenant_id=:tenant_id AND run_id=:run_id AND lease_owner=:lease_owner
                  AND lease_until>now() AND status='RUNNING' RETURNING 1
            """),
                    {**work, "seconds": seconds},
                )
            )

    async def commands_for_run(self, work):
        async with tenant_transaction(self.sf, work["tenant_id"]) as s:
            return list(
                (
                    await s.scalars(
                        text("""
                SELECT command_id::text FROM saga_commands
                WHERE tenant_id=:tenant_id AND ticket_id=:ticket_id AND run_id=:run_id
            """),
                        work,
                    )
                ).all()
            )

    async def inspect_case(self, tenant_id, ticket_id, run_id):
        async with tenant_transaction(self.sf, tenant_id) as s:
            val = await s.scalar(
                text("""
              SELECT case_data FROM ticket_runs WHERE tenant_id=:ten AND ticket_id=:tid AND run_id=:rid
            """),
                dict(ten=tenant_id, tid=ticket_id, rid=run_id),
            )
            return decoded(val)

    async def update_case(
        self, tenant_id, ticket_id, run_id, action, actor, note="", target=None, finance=False, deferred=False
    ):
        params = dict(ten=tenant_id, tid=ticket_id, rid=run_id)
        async with tenant_transaction(self.sf, tenant_id) as s:
            row = (
                (
                    await s.execute(
                        text("""
                SELECT r.case_data,r.command_ids,r.job,r.return_deadline,r.status,t.status AS ticket_status,
                       EXISTS(SELECT 1 FROM saga_commands c WHERE c.tenant_id=r.tenant_id
                         AND c.ticket_id=t.ticket_id AND c.status IN ('PREPARED','CLAIMED','UNKNOWN','IN_FLIGHT')) AS unsettled
                FROM aftersale_tickets t JOIN ticket_runs r ON t.active_run_id=r.run_id
                WHERE t.tenant_id=:ten AND t.ticket_id=:tid AND r.run_id=:rid
                  AND r.ticket_id=t.ticket_id AND r.tenant_id=t.tenant_id FOR UPDATE OF t,r
            """),
                        params,
                    )
                )
                .mappings()
                .first()
            )
            if not row:
                raise RequestConflict("INACTIVE_RUN")
            case, status, run_status, event, job = transition(
                row, action, actor, note, target, finance=finance
            )
            params.update(
                deferred=deferred,
                data=json.dumps(case),
                status=status,
                rs=run_status,
                actor=actor,
                note=note,
                event=json.dumps({**event, "run_id": run_id, "stage": case.get("stage")}),
                job=json.dumps(job) if job else None,
            )
            await s.execute(
                text("""
                UPDATE ticket_runs SET case_data=CAST(:data AS jsonb),status=:rs,version=version+1,updated_at=now(),
                    job=CAST(:job AS jsonb),lease_until=CASE WHEN NOT :deferred AND CAST(:job AS jsonb) IS NOT NULL
                        THEN now()+interval '15 seconds' ELSE NULL END,
                    return_deadline=CASE WHEN :rs='WAITING_USER' THEN return_deadline END,
                    response=CASE WHEN CAST(:job AS jsonb) IS NOT NULL THEN NULL
                        ELSE COALESCE(response,'{}') || jsonb_build_object('run_status',CAST(:rs AS text),
                          'ticket_status',CAST(:status AS text),'case_stage',CAST(:data AS jsonb)->'stage') END
                WHERE run_id=:rid AND tenant_id=:ten
            """),
                params,
            )
            if action in ("REPLY", "HAND_BACK", "CLOSE"):
                await s.execute(
                    text("""
                    INSERT INTO ticket_messages(tenant_id,ticket_id,thread_id,role,content,content_hash,idempotency_key)
                    SELECT :ten,:tid,thread_id,'reviewer',:note,:hash,:key FROM ticket_runs
                    WHERE run_id=:rid AND tenant_id=:ten
                """),
                    {**params, "hash": sha256_hex(note), "key": str(uuid.uuid4())},
                )
            if action == "RECHECK":
                result = await s.execute(
                    text("""
                    UPDATE reconciliation_tasks SET status='PENDING',attempt_count=0,next_run_at=now(),
                        lease_until=NULL,deadline=now()+interval '1 hour' WHERE tenant_id=:ten
                        AND ticket_id=:tid AND status='MANUAL_RECONCILE'
                        AND command_id=ANY(CAST(:ids AS uuid[]))
                """),
                    {**params, "ids": row["command_ids"]},
                )
                if not result.rowcount:
                    raise RequestConflict("NO_RECONCILIATION")
            if action in ("CLOSE", "HAND_BACK"):
                await s.execute(
                    text("""
                    UPDATE policy_review_tasks SET status='DONE',resolution=:note,reviewer_id=:actor,updated_at=now()
                    WHERE tenant_id=:ten AND ticket_id=:tid AND status IN ('PENDING','RUNNING')
                """),
                    params,
                )
            await s.execute(
                text("""
                WITH next AS (
                  UPDATE aftersale_tickets SET status=:status,updated_at=now(),version=version+1,
                      event_sequence=event_sequence+1 WHERE tenant_id=:ten AND ticket_id=:tid
                  RETURNING event_sequence)
                INSERT INTO ticket_events(tenant_id,ticket_id,ticket_sequence,event_type,payload)
                  SELECT :ten,:tid,event_sequence,'case_update',CAST(:event AS jsonb) FROM next
            """),
                params,
            )
            return {"status": status, "stage": case.get("stage"), "run_status": run_status}

    async def expire_returns(self):
        async with system_transaction(self.sf) as s:
            rows = (
                await s.execute(
                    text("""
                SELECT tenant_id,ticket_id::text,run_id::text FROM ticket_runs
                WHERE return_deadline<=now() AND status='WAITING_USER' ORDER BY return_deadline LIMIT 50
            """)
                )
            ).all()
        for row in rows:
            try:
                await self.update_case(*row, "EXPIRE", "system", "退货处理超时，已转人工")
            except RequestConflict:
                continue

    async def heartbeat(self, service):
        async with system_transaction(self.sf) as s:
            await s.execute(
                text("""
                INSERT INTO service_health(service,counters)
                SELECT :service,jsonb_build_object(
                    'queued',(SELECT count(*) FROM ticket_runs WHERE job IS NOT NULL AND lease_owner IS NULL),
                    'expired',(SELECT count(*) FROM ticket_runs WHERE lease_owner IS NOT NULL AND lease_until<now()),
                    'unknown',(SELECT count(*) FROM saga_commands WHERE status='UNKNOWN'),
                    'manual',(SELECT count(*) FROM aftersale_tickets WHERE status IN ('MANUAL','POLICY_REVIEW','PENDING_RECONCILE')))
                ON CONFLICT(service) DO UPDATE SET last_seen=now(), counters=excluded.counters
            """),
                {"service": service},
            )

    async def health(self):
        async with system_transaction(self.sf) as s:
            await s.execute(text("SELECT job,case_data FROM ticket_runs LIMIT 0"))
            rows = await s.execute(
                text("SELECT service,extract(epoch from now()-last_seen),counters FROM service_health")
            )
            return {service: (float(age), decoded(values)) for service, age, values in rows}


class MemoryOperations:
    async def claim_job(self, *, tenant_id=None, run_id=None, seconds=90):
        for rid, row in self.runs.items():
            if (
                not row.get("job")
                or (run_id and rid != run_id)
                or (tenant_id and row["tenant_id"] != tenant_id)
            ):
                continue
            ticket = self.tickets[row["ticket_id"]]
            if ticket["active_run_id"] != rid or (row.get("lease_owner") and row["lease_until"] > now()):
                continue
            recovery = bool(row.get("lease_owner"))
            row.update(
                lease_owner=str(uuid.uuid4()),
                lease_until=now() + timedelta(seconds=seconds),
                status="RUNNING",
            )
            return {
                **row,
                "recovery": recovery,
                "user_id": ticket["user_id"],
                "workflow_version": ticket["workflow_version"],
            }

    async def renew_job(self, work, seconds):
        row = self.runs[work["run_id"]]
        if row.get("lease_owner") != work["lease_owner"] or row["lease_until"] <= now():
            return False
        row["lease_until"] = now() + timedelta(seconds=seconds)
        return True

    async def commands_for_run(self, work):
        return [
            c["command_id"]
            for c in self.commands
            if c.get("run_id") == work["run_id"] and c["tenant_id"] == work["tenant_id"]
        ]

    async def inspect_case(self, tenant_id, ticket_id, run_id):
        row = self.runs.get(run_id, {})
        if row.get("ticket_id") == ticket_id and row.get("tenant_id") == tenant_id:
            return row.get("case_data", {})
        return {}

    async def update_case(
        self, tenant_id, ticket_id, run_id, action, actor, note="", target=None, finance=False, deferred=False
    ):
        ticket = self.tickets[ticket_id]
        if ticket["tenant_id"] != tenant_id or ticket["active_run_id"] != run_id:
            raise RequestConflict("INACTIVE_RUN")
        row = self.runs[run_id]
        unsettled = any(
            c["ticket_id"] == ticket_id and c["status"] in ("PREPARED", "CLAIMED", "UNKNOWN", "IN_FLIGHT")
            for c in self.commands
        )
        case, status, rs, event, job = transition(
            {**row, "ticket_status": ticket["status"], "unsettled": unsettled},
            action,
            actor,
            note,
            target,
            finance=finance,
        )
        if action == "RECHECK":
            tasks = [
                item
                for item in self.reconciliations
                if item.get("command_id") in row["command_ids"] and item["status"] == "MANUAL_RECONCILE"
            ]
            if not tasks:
                raise RequestConflict("NO_RECONCILIATION")
            for item in tasks:
                item.update(status="PENDING", attempt_count=0)
        row.update(case_data=case, status=rs, job=job)
        if job:
            row.update(response=None, return_deadline=None)
        elif row.get("response"):
            row["response"].update(run_status=rs, ticket_status=status, case_stage=case.get("stage"))
        if action in ("CLOSE", "HAND_BACK"):
            for task in self.policy_review_tasks:
                if task["ticket_id"] == ticket_id and task["status"] in ("PENDING", "RUNNING"):
                    task.update(status="DONE", resolution=note, reviewer_id=actor)
        if action in ("REPLY", "HAND_BACK", "CLOSE"):
            await self.append_message(
                tenant_id=tenant_id,
                ticket_id=ticket_id,
                thread_id=row.get("thread_id", run_id),
                role="reviewer",
                content=note,
                content_hash=sha256_hex(note),
                idempotency_key=str(uuid.uuid4()),
            )
        ticket.update(status=status, version=ticket["version"] + 1)
        await self.append_ticket_event(
            tenant_id=tenant_id,
            ticket_id=ticket_id,
            event_type="case_update",
            payload={**event, "run_id": run_id, "stage": case.get("stage")},
        )
        return {"status": status, "stage": case.get("stage"), "run_status": rs}

    async def expire_returns(self):
        for row in self.runs.values():
            if (
                row["status"] == "WAITING_USER"
                and row.get("return_deadline")
                and row["return_deadline"] <= now()
            ):
                await self.update_case(
                    row["tenant_id"],
                    row["ticket_id"],
                    row["run_id"],
                    "EXPIRE",
                    "system",
                    "退货处理超时，已转人工",
                )

    async def health(self):
        return {}
