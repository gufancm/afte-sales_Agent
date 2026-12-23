"""Atomic admission of API requests. Never hold a DB transaction during graph execution."""

from __future__ import annotations

import json
import uuid
from datetime import timedelta

from sqlalchemy import text

from app.db.admission import admit_sql, admit_memory
from app.db.engine import system_transaction, tenant_transaction
from app.domain.canonical import sha256_hex
from app.observability import metrics as M


from app.db.operations import (
    MemoryOperations,
    SqlOperations,
    RequestConflict,
    check_memory_lease,
    fence,
    now,
)


def _id():
    return str(uuid.uuid4())


def _replay(row, digest):
    if row["request_hash"] != digest:
        raise RequestConflict("IDEMPOTENCY_CONFLICT")
    if "run_id" not in row:
        return {"ticket_id": str(row["ticket_id"]), "status": "NEW", "version": 0}
    response = row.get("response")
    if isinstance(response, str):
        response = json.loads(response)
    return response or {
        "ticket_id": str(row["ticket_id"]),
        "run_id": str(row["run_id"]),
        "status": "QUEUED",
        "run_status": row["status"],
    }


def _check_version(ticket, expected):
    if expected is not None and str(ticket["version"]) != expected.strip('"'):
        raise RequestConflict("STATE_VERSION_CONFLICT")
    if ticket.get("case_open") or ticket.get("run_status") in {"RUNNING", "QUEUED", "WAITING_APPROVAL"}:
        raise RequestConflict("ACTIVE_RUN")


async def _message(s, params, content):
    await s.execute(
        text("""
        INSERT INTO ticket_messages(tenant_id,ticket_id,thread_id,role,content,content_hash,
                                    client_message_id,idempotency_key)
        VALUES(:ten,:tid,:thread,'user',:content,:hash,:mid,:msgkey)
    """),
        {**params, "content": content, "hash": sha256_hex(content), "msgkey": _id()},
    )


def _dialogue(ticket):
    data = ticket.get("dialogue_state")
    if isinstance(data, str):
        data = json.loads(data)
    if data is None and ticket.get("order_id"):
        return {"slots": {"order_id": ticket["order_id"]}}
    return data or {}


class SqlRequests(SqlOperations):
    async def load_dialogue(self, *, tenant_id, ticket_id, run_id):
        # Read after admission so even concurrent requests see the last committed turn.
        async with tenant_transaction(self.sf, tenant_id) as s:
            row = (
                (
                    await s.execute(
                        text("""
                SELECT dialogue_state,order_id FROM aftersale_tickets
                WHERE tenant_id=:ten AND ticket_id=:tid AND active_run_id=:rid
            """),
                        dict(ten=tenant_id, tid=ticket_id, rid=run_id),
                    )
                )
                .mappings()
                .one()
            )
            return _dialogue(row)

    async def review_queue(self, tenant_id, limit=100, *, offset=0, status=None, warehouse=False):
        async with tenant_transaction(self.sf, tenant_id) as s:
            result = await s.execute(
                text("""
                SELECT t.ticket_id::text,r.run_id::text,r.case_data, t.order_id, t.intent, t.status, t.workflow_version,
                       t.updated_at, a.approval_id::text, a.expires_at,
                       p.order_id AS plan_order_id, p.plan_json->'plan'->'actions' AS actions,
                       q.amount_minor, q.currency, q.expires_at AS quote_expires_at,
                       pr.reason_code AS review_reason
                FROM aftersale_tickets t
                LEFT JOIN ticket_runs r ON r.run_id=t.active_run_id AND r.tenant_id=t.tenant_id
                LEFT JOIN approval_tasks a ON r.pending_approval_id=a.approval_id
                  AND a.ticket_id=t.ticket_id AND a.tenant_id=t.tenant_id AND a.status='PENDING'
                LEFT JOIN action_plans p ON p.plan_id=a.plan_id AND p.tenant_id=t.tenant_id
                LEFT JOIN refund_quotes q ON q.quote_id=a.quote_id AND q.tenant_id=t.tenant_id
                LEFT JOIN LATERAL (
                    SELECT reason_code FROM policy_review_tasks
                    WHERE tenant_id=t.tenant_id AND ticket_id=t.ticket_id AND status='PENDING'
                    ORDER BY created_at DESC LIMIT 1
                ) pr ON TRUE
                WHERE t.tenant_id=:ten AND t.status IN ('PENDING_APPROVAL','MANUAL','PROCESSING',
                                                        'POLICY_REVIEW','PENDING_RECONCILE')
                  AND (CAST(:status AS text) IS NULL OR t.status=:status)
                  AND (NOT :warehouse OR r.case_data->>'stage' IN ('SHIPPED','RECEIVED'))
                ORDER BY (t.status='PENDING_APPROVAL') DESC, a.expires_at, t.updated_at DESC, t.ticket_id
                LIMIT :limit OFFSET :offset
            """),
                dict(ten=tenant_id, limit=limit, offset=offset, status=status, warehouse=warehouse),
            )
            return [
                {
                    **row,
                    "case_data": json.loads(row["case_data"])
                    if isinstance(row["case_data"], str)
                    else row["case_data"] or {},
                }
                for row in result.mappings()
            ]

    async def open_ticket(
        self, *, tenant_id, user_id, order_id, intent, workflow_version, message, key, digest, limits=None
    ):
        params = dict(
            ten=tenant_id,
            uid=user_id,
            tid=_id(),
            oid=order_id,
            intent=intent,
            wf=workflow_version,
            key=key,
            digest=digest,
            thread=_id(),
            mid=None,
        )
        async with tenant_transaction(self.sf, tenant_id) as s:
            created = await s.scalar(
                text("""
                INSERT INTO aftersale_tickets(tenant_id,user_id,ticket_id,order_id,intent,
                                               workflow_version,request_key,request_hash)
                VALUES(:ten,:uid,:tid,:oid,:intent,:wf,:key,:digest)
                ON CONFLICT (tenant_id,user_id,request_key) DO NOTHING RETURNING ticket_id
            """),
                params,
            )
            if not created:
                row = (
                    (
                        await s.execute(
                            text("""
                    SELECT ticket_id,request_hash FROM aftersale_tickets
                    WHERE tenant_id=:ten AND user_id=:uid AND request_key=:key
                """),
                            params,
                        )
                    )
                    .mappings()
                    .one()
                )
                return _replay(row, digest)
            await admit_sql(s, params, limits, creating=True)
            if message:
                await _message(s, params, message)
        M.TICKETS.inc()
        return {"ticket_id": params["tid"], "status": "NEW", "version": 0}

    async def begin_message(
        self,
        *,
        tenant_id,
        ticket_id,
        user_id,
        thread_id,
        content,
        message_id,
        expected,
        key,
        digest,
        job=None,
        deferred=False,
        limits=None,
    ):
        params = dict(
            ten=tenant_id,
            tid=ticket_id,
            uid=user_id,
            thread=thread_id,
            mid=message_id,
            key=key,
            digest=digest,
            rid=_id(),
            job=json.dumps(job) if job else None,
            defer=deferred,
        )
        async with tenant_transaction(self.sf, tenant_id) as s:
            ticket = (
                (
                    await s.execute(
                        text("""
                SELECT t.version,r.status AS run_status,
                   (r.return_deadline IS NOT NULL OR r.case_data->>'assignee' IS NOT NULL OR
                    t.status IN ('PENDING_RECONCILE','POLICY_REVIEW')) AS case_open FROM aftersale_tickets t
                LEFT JOIN ticket_runs r ON r.run_id=t.active_run_id
                WHERE t.tenant_id=:ten AND t.ticket_id=:tid AND t.user_id=:uid FOR UPDATE OF t
            """),
                        params,
                    )
                )
                .mappings()
                .one()
            )
            if key:
                prior = (
                    (
                        await s.execute(
                            text("""
                    SELECT ticket_id,run_id,request_hash,status,response FROM ticket_runs
                    WHERE tenant_id=:ten AND ticket_id=:tid AND request_key=:key
                """),
                            params,
                        )
                    )
                    .mappings()
                    .first()
                )
                if prior:
                    return None, _replay(prior, digest)
            _check_version(ticket, expected)
            await admit_sql(s, params, limits)
            await _message(s, params, content)
            await s.execute(
                text("""
                INSERT INTO ticket_runs(tenant_id,ticket_id,run_id,thread_id,request_key,request_hash,job,status,lease_until)
                VALUES(:ten,:tid,:rid,:thread,:key,:digest,CAST(:job AS jsonb),
                       CASE WHEN :defer THEN 'QUEUED' ELSE 'RUNNING' END,
                       CASE WHEN NOT :defer AND CAST(:job AS jsonb) IS NOT NULL THEN now()+interval '15 seconds' END)
            """),
                params,
            )
            await s.execute(
                text("""
                UPDATE aftersale_tickets SET active_run_id=:rid, version=version+1
                WHERE tenant_id=:ten AND ticket_id=:tid
            """),
                params,
            )
        return params["rid"], None

    async def finish_run(
        self,
        *,
        tenant_id,
        ticket_id,
        run_id,
        status,
        ticket_status,
        response,
        event_type,
        payload,
        approval_id=None,
        command_ids=None,
        dialogue=None,
        return_case=None,
    ):
        params = dict(
            ten=tenant_id,
            tid=ticket_id,
            rid=run_id,
            status=status,
            ts=ticket_status,
            commands=command_ids or None,
            response=json.dumps(response, default=str),
            aid=approval_id,
            et=event_type,
            data=json.dumps(payload, default=str),
            draft=json.dumps(dialogue) if dialogue is not None else None,
            rc=json.dumps(return_case) if return_case else None,
        )
        async with tenant_transaction(self.sf, tenant_id) as s:
            await fence(s, tenant_id, run_id)
            seq = await s.scalar(
                text("""
                UPDATE aftersale_tickets SET event_sequence=event_sequence+1,version=version+1,
                    dialogue_state=CASE WHEN active_run_id=:rid THEN COALESCE(CAST(:draft AS jsonb),dialogue_state)
                                        ELSE dialogue_state END,
                    order_id=CASE WHEN active_run_id=:rid AND CAST(:draft AS jsonb) IS NOT NULL
                                  THEN CAST(:draft AS jsonb) #>> '{slots,order_id}' ELSE order_id END,
                    status=CASE WHEN active_run_id=:rid THEN COALESCE(CAST(:ts AS text),status)
                                ELSE status END
                WHERE tenant_id=:ten AND ticket_id=:tid RETURNING event_sequence
            """),
                params,
            )
            await s.execute(
                text("""
                UPDATE ticket_runs SET status=:status,response=CAST(:response AS jsonb),
                    job=NULL,lease_until=NULL,lease_owner=NULL,
                    case_data=COALESCE(CAST(:rc AS jsonb),case_data),
                    return_deadline=CASE WHEN CAST(:rc AS jsonb) IS NOT NULL THEN now()+interval '14 days' END,
                    pending_approval_id=:aid,command_ids=CAST(:commands AS uuid[]),verify_after=now(),version=version+1,updated_at=now()
                WHERE tenant_id=:ten AND ticket_id=:tid AND run_id=:rid
            """),
                params,
            )
            await s.execute(
                text("""
                INSERT INTO ticket_events(tenant_id,ticket_id,ticket_sequence,event_type,payload)
                VALUES(:ten,:tid,:seq,:et,CAST(:data AS jsonb))
            """),
                {**params, "seq": seq},
            )

    async def pending_results(self, limit=25):
        # A short lease avoids duplicate lookups. The terminal transition below is the CAS.
        async with system_transaction(self.sf) as s:
            rows = (
                (
                    await s.execute(
                        text("""
                UPDATE ticket_runs SET verify_after=now()+interval '30 seconds'
                WHERE run_id IN (
                    SELECT run_id FROM ticket_runs WHERE status='WAITING_EXTERNAL'
                    AND command_ids IS NOT NULL AND verify_after<=now()
                    ORDER BY verify_after LIMIT :limit FOR UPDATE SKIP LOCKED)
                RETURNING tenant_id,ticket_id::text,run_id::text,command_ids
            """),
                        {"limit": limit},
                    )
                )
                .mappings()
                .all()
            )
        return [{**r, "command_ids": [str(cid) for cid in r["command_ids"]]} for r in rows]

    async def close_external_run(self, *, tenant_id, ticket_id, run_id, outcome):
        params = dict(
            ten=tenant_id,
            tid=ticket_id,
            rid=run_id,
            status=outcome["run_status"],
            ts=outcome["ticket_status"],
            data=json.dumps({**outcome, "run_id": run_id}),
        )
        async with system_transaction(self.sf) as s:
            changed = await s.scalar(
                text("""
                UPDATE ticket_runs SET status=:status, version=version+1, updated_at=now(),
                    response=COALESCE(response,'{}'::jsonb) || CAST(:data AS jsonb)
                WHERE tenant_id=:ten AND ticket_id=:tid AND run_id=:rid AND status='WAITING_EXTERNAL'
                RETURNING 1
            """),
                params,
            )
            if not changed:
                return False
            await s.execute(
                text("""
                UPDATE refund_requests f SET updated_at=now(),version=f.version+1,
                    status=CASE WHEN c.status='FAILED_CONFIRMED' THEN 'FAILED_CONFIRMED'
                                WHEN :ts='COMPLETED' AND c.status='CONFIRMED' THEN 'SUCCEEDED'
                                ELSE 'MANUAL_RECONCILE' END
                FROM saga_commands c JOIN ticket_runs r ON c.command_id=ANY(r.command_ids)
                WHERE r.run_id=:rid AND c.tenant_id=:ten AND f.tenant_id=:ten
                  AND f.refund_request_id=c.refund_request_id
                  AND f.status NOT IN ('SUCCEEDED','SETTLED','FAILED_CONFIRMED','CANCELLED')
            """),
                params,
            )
            seq = await s.scalar(
                text("""
                UPDATE aftersale_tickets SET event_sequence=event_sequence+1,version=version+1,
                    status=CASE WHEN active_run_id=:rid THEN :ts ELSE status END,updated_at=now()
                WHERE tenant_id=:ten AND ticket_id=:tid RETURNING event_sequence
            """),
                params,
            )
            await s.execute(
                text("""
                INSERT INTO ticket_events(tenant_id,ticket_id,ticket_sequence,event_type,payload)
                VALUES(:ten,:tid,:seq,'business_result',CAST(:data AS jsonb))
            """),
                {**params, "seq": seq},
            )
        return True


class MemoryRequests(MemoryOperations):
    async def load_dialogue(self, *, tenant_id, ticket_id, run_id):
        ticket = self.tickets[ticket_id]
        if ticket["tenant_id"] != tenant_id or ticket["active_run_id"] != run_id:
            raise RequestConflict("INACTIVE_RUN")
        return _dialogue(ticket)

    # The in-memory store has no suspension points inside these operations.
    async def open_ticket(
        self, *, tenant_id, user_id, order_id, intent, workflow_version, message, key, digest, limits=None
    ):
        if key:
            for row in self.tickets.values():
                if (row["tenant_id"], row["user_id"], row.get("request_key")) == (tenant_id, user_id, key):
                    return _replay(row, digest)
        admit_memory(self, tenant_id, user_id, limits)
        result = await self.create_ticket(
            tenant_id=tenant_id,
            user_id=user_id,
            order_id=order_id,
            intent=intent,
            workflow_version=workflow_version,
        )
        tid = result["ticket_id"]
        self.tickets[tid].update(request_key=key, request_hash=digest, _admitted=now())
        if message:
            await self.append_message(
                tenant_id=tenant_id,
                ticket_id=tid,
                thread_id=_id(),
                role="user",
                content=message,
                content_hash=sha256_hex(message),
                idempotency_key=_id(),
            )
        return result

    async def begin_message(
        self,
        *,
        tenant_id,
        ticket_id,
        user_id,
        thread_id,
        content,
        message_id,
        expected,
        key,
        digest,
        job=None,
        deferred=False,
        limits=None,
    ):
        ticket = await self.get_ticket(tenant_id=tenant_id, ticket_id=ticket_id)
        if not ticket or ticket["user_id"] != user_id:
            raise PermissionError("TICKET_NOT_FOUND")
        if key:
            for row in self.runs.values():
                if row["ticket_id"] == ticket_id and row.get("request_key") == key:
                    return None, _replay(row, digest)
        active = self.runs.get(ticket["active_run_id"], {})
        _check_version(
            {
                **ticket,
                "run_status": active.get("status"),
                "case_open": (
                    active.get("return_deadline")
                    or active.get("case_data", {}).get("assignee")
                    or ticket["status"] in ("PENDING_RECONCILE", "POLICY_REVIEW")
                ),
            },
            expected,
        )
        admit_memory(self, tenant_id, user_id, limits)
        await self.append_message(
            tenant_id=tenant_id,
            ticket_id=ticket_id,
            thread_id=thread_id,
            role="user",
            content=content,
            content_hash=sha256_hex(content),
            idempotency_key=_id(),
            client_message_id=message_id,
        )
        rid = await self.create_run(tenant_id=tenant_id, ticket_id=ticket_id, thread_id=thread_id)
        self.runs[rid].update(
            _admitted=now(),
            request_key=key,
            request_hash=digest,
            tenant_id=tenant_id,
            thread_id=thread_id,
            job=job,
            status="QUEUED" if deferred else "RUNNING",
        )
        self.tickets[ticket_id]["version"] += 1
        return rid, None

    async def finish_run(
        self,
        *,
        tenant_id,
        ticket_id,
        run_id,
        status,
        ticket_status,
        response,
        event_type,
        payload,
        approval_id=None,
        command_ids=None,
        dialogue=None,
        return_case=None,
    ):
        run = self.runs[run_id]
        check_memory_lease(run)
        run.update(lease_owner=None, lease_until=None, job=None, return_deadline=None)
        if return_case:
            run.update(case_data=return_case, return_deadline=now() + timedelta(days=14))
        if dialogue is not None and self.tickets[ticket_id]["active_run_id"] == run_id:
            self.tickets[ticket_id].update(
                dialogue_state=dialogue, order_id=dialogue["slots"].get("order_id")
            )
        self.runs[run_id].update(
            status=status, response=response, pending_approval_id=approval_id, command_ids=command_ids
        )
        if ticket_status and self.tickets[ticket_id]["active_run_id"] == run_id:
            await self.set_ticket_status(tenant_id=tenant_id, ticket_id=ticket_id, status=ticket_status)
        await self.append_ticket_event(
            tenant_id=tenant_id, ticket_id=ticket_id, event_type=event_type, payload=payload
        )

    async def pending_results(self, limit=25):
        return [
            dict(r) for r in self.runs.values() if r["status"] == "WAITING_EXTERNAL" and r.get("command_ids")
        ][:limit]

    async def close_external_run(self, *, tenant_id, ticket_id, run_id, outcome):
        run = self.runs[run_id]
        if run["status"] != "WAITING_EXTERNAL" or run.get("tenant_id") != tenant_id:
            return False
        for cmd in self.commands:
            refund = self.refund_requests.get(cmd.get("refund_request_id"))
            if refund and cmd["command_id"] in run["command_ids"]:
                refund["status"] = {"CONFIRMED": "SUCCEEDED", "FAILED_CONFIRMED": "FAILED_CONFIRMED"}.get(
                    cmd["status"], "MANUAL_RECONCILE"
                )
        run.update(status=outcome["run_status"], response={**(run.get("response") or {}), **outcome})
        if self.tickets[ticket_id]["active_run_id"] == run_id:
            await self.set_ticket_status(
                tenant_id=tenant_id, ticket_id=ticket_id, status=outcome["ticket_status"]
            )
        await self.append_ticket_event(
            tenant_id=tenant_id,
            ticket_id=ticket_id,
            event_type="business_result",
            payload={**outcome, "run_id": run_id},
        )
        return True

    async def review_queue(self, tenant_id, limit=100, *, offset=0, status=None, warehouse=False):
        rows = []
        for tid, t in self.tickets.items():
            if t.get("tenant_id") != tenant_id or t.get("status") not in (
                "PENDING_APPROVAL",
                "MANUAL",
                "PROCESSING",
                "POLICY_REVIEW",
                "PENDING_RECONCILE",
            ):
                continue
            run = self.runs.get(t.get("active_run_id"), {})
            if status and t["status"] != status:
                continue
            if warehouse and (run.get("case_data") or {}).get("stage") not in ("SHIPPED", "RECEIVED"):
                continue
            approval = self.approvals.get(run.get("pending_approval_id"), {})
            plan = self.plans.get(approval.get("plan_id"), {}).get("plan_json", {})
            quote = plan.get("quote") or {}
            rows.append(
                {
                    **{
                        k: t.get(k) for k in ("ticket_id", "order_id", "intent", "status", "workflow_version")
                    },
                    "case_data": run.get("case_data", {}),
                    "run_id": run.get("run_id"),
                    "approval_id": approval.get("approval_id")
                    if approval.get("status") == "PENDING"
                    else None,
                    "expires_at": approval.get("expires_at"),
                    "amount_minor": quote.get("amount_minor"),
                    "currency": quote.get("currency"),
                    "quote_expires_at": quote.get("reservation_expires_at"),
                    "plan_order_id": plan.get("plan", {}).get("order_id"),
                    "actions": plan.get("plan", {}).get("actions", []),
                    "review_reason": next(
                        (
                            r["reason_code"]
                            for r in self.policy_review_tasks
                            if r["ticket_id"] == tid and r["tenant_id"] == tenant_id
                        ),
                        None,
                    ),
                }
            )
        return sorted(rows, key=lambda row: row["status"] != "PENDING_APPROVAL")[offset:offset + limit]
