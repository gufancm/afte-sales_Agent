"""Admission for new user work only. Replays and human decisions bypass these limits."""
from datetime import timedelta

from sqlalchemy import text

from app.db.operations import now
from app.observability import metrics as M


class Busy(Exception):
    def __init__(self, reason, retry):
        self.reason, self.retry = reason, retry
        super().__init__(reason)
        M.ADMISSION_REJECTS.labels(reason=reason).inc()


def check(settings, user, tenant, active):
    if user >= settings.api_user_per_minute:
        raise Busy("USER_RATE_LIMIT", 60)
    if tenant >= settings.api_tenant_per_minute:
        raise Busy("TENANT_RATE_LIMIT", 60)
    if active >= settings.agent_tenant_capacity:
        raise Busy("TENANT_QUEUE_FULL", 5)


async def admit_sql(session, params, settings, *, creating=False):
    # A separate statement after the lock takes a fresh READ COMMITTED snapshot.
    # No network or model calls occur while this transaction owns the tenant lock.
    if settings is None:
        return
    await session.execute(text("""
        SELECT pg_advisory_xact_lock(hashtextextended(:ten, 4842))
    """), params)
    counts = (await session.execute(text("""
        WITH recent AS (
            SELECT user_id FROM aftersale_tickets
            WHERE tenant_id=:ten AND created_at > statement_timestamp()-interval '60 seconds'
              AND NOT (:creating AND ticket_id=:tid)
            UNION ALL
            SELECT t.user_id FROM ticket_runs r
            JOIN aftersale_tickets t ON t.tenant_id=r.tenant_id AND t.ticket_id=r.ticket_id
            WHERE r.tenant_id=:ten AND r.created_at > statement_timestamp()-interval '60 seconds'
        )
        SELECT count(*) FILTER (WHERE user_id=:uid), count(*),
            (SELECT count(*) FROM ticket_runs WHERE tenant_id=:ten
             AND status IN ('QUEUED','RUNNING') AND job IS NOT NULL)
        FROM recent
    """), {**params, "creating": creating})).one()
    check(settings, *counts)


def admit_memory(store, tenant, user, settings):
    if settings is None:
        return
    cutoff = now() - timedelta(seconds=60)
    personal = total = active = 0
    for ticket in store.tickets.values():
        if ticket["tenant_id"] == tenant and ticket.get("_admitted", cutoff) > cutoff:
            personal += ticket["user_id"] == user
            total += 1
    for run in store.runs.values():
        if run.get("tenant_id") != tenant:
            continue
        if run.get("job") and run["status"] in ("QUEUED", "RUNNING"):
            active += 1
        if run.get("_admitted", cutoff) > cutoff:
            personal += store.tickets[run["ticket_id"]]["user_id"] == user
            total += 1
    check(settings, personal, total, active)
