-- New tickets use V4. Existing tickets keep the graph used to create their checkpoints.
ALTER TABLE aftersale_tickets ALTER COLUMN workflow_version SET DEFAULT 'v4';
-- Only user-provided clues. Never copy business snapshots, quotes, approvals or commands.
ALTER TABLE aftersale_tickets ADD COLUMN IF NOT EXISTS dialogue_state jsonb;
