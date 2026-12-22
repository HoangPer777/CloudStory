-- Explicit per-episode auto consent; no existing episode is opted in.
CREATE TABLE auto_episode_runs (
    episode_id uuid PRIMARY KEY REFERENCES episodes(id),
    revision integer NOT NULL CHECK (revision > 0),
    request_sha256 text NOT NULL CHECK (request_sha256 ~ '^[a-f0-9]{64}$'),
    request jsonb NOT NULL,
    policy_version text NOT NULL CHECK (policy_version = 'auto-episode/v1'),
    policy jsonb NOT NULL,
    policy_sha256 text NOT NULL CHECK (policy_sha256 ~ '^[a-f0-9]{64}$'),
    authorized_by text NOT NULL CHECK (authorized_by = 'owner'),
    expires_at timestamptz NOT NULL,
    current_stage text NOT NULL DEFAULT 'QUEUED',
    cancel_requested boolean NOT NULL DEFAULT false,
    stopped_reason text,
    created_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE approvals ADD COLUMN source text NOT NULL DEFAULT 'manual'
    CHECK (source IN ('manual','auto'));
ALTER TABLE approvals ADD COLUMN actor text NOT NULL DEFAULT 'owner';
ALTER TABLE approvals ADD COLUMN policy_version text;
ALTER TABLE approvals ADD COLUMN decision_id bigint REFERENCES l2_events(id);
ALTER TABLE approvals ADD CONSTRAINT approvals_auto_provenance CHECK (
    (source='manual' AND policy_version IS NULL AND decision_id IS NULL)
    OR (source='auto' AND actor='policy:auto-episode/v1'
        AND policy_version='auto-episode/v1' AND decision_id IS NOT NULL)
);
