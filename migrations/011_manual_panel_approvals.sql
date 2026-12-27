-- Preserve the artifact FK, revision uniqueness and auto-approval allowlist.
ALTER TABLE approvals
    DROP CONSTRAINT approvals_kind_check,
    ADD CONSTRAINT approvals_kind_check CHECK (
        kind IN ('story','reference','anchor','final')
        OR (kind IN ('panel_02','panel_03','panel_04','panel_05')
            AND source = 'manual' AND actor IS NOT DISTINCT FROM 'owner')
    );
