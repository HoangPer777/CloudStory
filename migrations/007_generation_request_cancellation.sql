-- Expand-only request lifecycle; preserve all rows, receipts and audit history.
ALTER TABLE generation_requests
    DROP CONSTRAINT IF EXISTS generation_requests_status_check;
ALTER TABLE generation_requests
    ADD CONSTRAINT generation_requests_status_check
        CHECK (status IN ('PENDING','RUNNING','COMPLETE','UNKNOWN','CANCELLED'));
