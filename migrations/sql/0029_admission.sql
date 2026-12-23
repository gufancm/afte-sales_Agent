-- Sliding one-minute admission window, using existing authoritative creation times.
CREATE INDEX IF NOT EXISTS idx_tenant_ticket_time ON aftersale_tickets (tenant_id, created_at) INCLUDE (user_id, ticket_id);
CREATE INDEX IF NOT EXISTS idx_tenant_run_time ON ticket_runs (tenant_id, created_at) INCLUDE (ticket_id);
