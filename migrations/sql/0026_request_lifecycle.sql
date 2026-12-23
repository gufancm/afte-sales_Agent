-- Existing rows have NULL keys and are unaffected.
ALTER TABLE aftersale_tickets ADD COLUMN IF NOT EXISTS request_key text;
ALTER TABLE aftersale_tickets ADD COLUMN IF NOT EXISTS request_hash text;
CREATE UNIQUE INDEX IF NOT EXISTS uq_ticket_request ON aftersale_tickets(tenant_id, user_id, request_key);

ALTER TABLE ticket_runs ADD COLUMN IF NOT EXISTS request_key text;
ALTER TABLE ticket_runs ADD COLUMN IF NOT EXISTS request_hash text;
ALTER TABLE ticket_runs ADD COLUMN IF NOT EXISTS response jsonb;
ALTER TABLE ticket_runs ADD COLUMN IF NOT EXISTS pending_approval_id uuid;
CREATE UNIQUE INDEX IF NOT EXISTS uq_run_request ON ticket_runs(tenant_id, ticket_id, request_key);
CREATE INDEX IF NOT EXISTS idx_saga_run ON saga_commands(tenant_id, run_id);
ALTER TABLE reconciliation_tasks ADD COLUMN IF NOT EXISTS lease_until timestamptz;
ALTER TABLE ticket_runs ADD COLUMN IF NOT EXISTS command_ids uuid[];
ALTER TABLE ticket_runs ADD COLUMN IF NOT EXISTS verify_after timestamptz DEFAULT now();
CREATE INDEX IF NOT EXISTS idx_runs_verify ON ticket_runs(verify_after)
    WHERE status='WAITING_EXTERNAL' AND command_ids IS NOT NULL;

-- Resume only unambiguous outstanding approvals from pre-0026 installations.
UPDATE ticket_runs r SET pending_approval_id=a.id
FROM (SELECT tenant_id,ticket_id,(array_agg(approval_id))[1] AS id
      FROM approval_tasks WHERE status='PENDING' AND expires_at>now()
      GROUP BY tenant_id,ticket_id HAVING count(*)=1) a, aftersale_tickets t
WHERE r.run_id=t.active_run_id AND r.status='WAITING_APPROVAL' AND r.pending_approval_id IS NULL
  AND a.tenant_id=r.tenant_id AND a.ticket_id=r.ticket_id AND r.ticket_id=t.ticket_id;

UPDATE ticket_runs r SET command_ids=c.ids
FROM (SELECT tenant_id,run_id,array_agg(command_id) AS ids FROM saga_commands
      WHERE run_id IS NOT NULL GROUP BY tenant_id,run_id) c
WHERE r.tenant_id=c.tenant_id AND r.run_id=c.run_id
  AND r.status='WAITING_EXTERNAL' AND r.command_ids IS NULL;

-- Bind approvals to the frozen plan and quote. A re-quote needs a fresh approval.
CREATE UNIQUE INDEX IF NOT EXISTS uq_approval_frozen_plan
    ON approval_tasks (tenant_id, ticket_id, plan_hash, plan_id, quote_id)
    NULLS NOT DISTINCT WHERE plan_hash IS NOT NULL;
DROP INDEX IF EXISTS uq_approval_ticket_plan;
