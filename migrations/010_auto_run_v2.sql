-- V2 delegates only the three intermediate decisions. Final remains manual.
ALTER TABLE auto_episode_runs
    DROP CONSTRAINT auto_episode_runs_policy_version_check,
    ADD CONSTRAINT auto_episode_runs_policy_version_check
        CHECK (policy_version IN ('auto-episode/v1', 'auto-episode/v2'));

ALTER TABLE approvals
    DROP CONSTRAINT approvals_auto_provenance,
    ADD CONSTRAINT approvals_auto_provenance CHECK (
        (source='manual' AND policy_version IS NULL AND decision_id IS NULL)
        OR (source='auto' AND decision_id IS NOT NULL AND policy_version IS NOT NULL
            AND actor='policy:' || policy_version
            AND (policy_version='auto-episode/v1'
                 OR (policy_version='auto-episode/v2' AND kind IN ('story','reference','anchor'))))
    );
