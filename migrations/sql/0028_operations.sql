-- Ticket rows already inherit tenant isolation. A run has at most one active graph job.
ALTER TABLE ticket_runs ADD COLUMN IF NOT EXISTS job jsonb;
ALTER TABLE ticket_runs ADD COLUMN IF NOT EXISTS lease_owner uuid;
ALTER TABLE ticket_runs ADD COLUMN IF NOT EXISTS lease_until timestamptz;
ALTER TABLE ticket_runs ADD COLUMN IF NOT EXISTS case_data jsonb NOT NULL DEFAULT '{}';
ALTER TABLE ticket_runs ADD COLUMN IF NOT EXISTS return_deadline timestamptz;
CREATE INDEX IF NOT EXISTS idx_agent_jobs ON ticket_runs(lease_until,updated_at) WHERE job IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_return_due ON ticket_runs(return_deadline) WHERE return_deadline IS NOT NULL;

-- Pre-upgrade in-flight runs are uncertain. Never start them from scratch.
UPDATE ticket_runs SET job='{"kind":"recover"}', lease_owner=gen_random_uuid(), lease_until=now()
WHERE status='RUNNING' AND job IS NULL;
UPDATE ticket_runs r SET job=jsonb_build_object('kind','approval','approval_id',a.approval_id,'decision',a.status),
    status='QUEUED',response=NULL
FROM approval_tasks a WHERE r.tenant_id=a.tenant_id AND r.ticket_id=a.ticket_id
    AND r.status='WAITING_APPROVAL' AND r.pending_approval_id=a.approval_id
    AND a.status IN ('APPROVED','REJECTED') AND r.job IS NULL;

CREATE TABLE IF NOT EXISTS service_health (
    service text PRIMARY KEY, last_seen timestamptz NOT NULL DEFAULT now(),
    counters jsonb NOT NULL DEFAULT '{}'
);
REVOKE ALL ON service_health FROM PUBLIC;
GRANT SELECT ON service_health TO aftersale_app;
GRANT SELECT,INSERT,UPDATE ON service_health TO aftersale_worker;
