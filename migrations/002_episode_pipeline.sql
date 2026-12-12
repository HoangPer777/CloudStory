ALTER TABLE episodes DROP CONSTRAINT IF EXISTS episodes_provider_check;
ALTER TABLE episodes ADD CONSTRAINT episodes_provider_check CHECK (provider IN ('mock','pipeline_mock','live'));
ALTER TABLE approvals DROP CONSTRAINT IF EXISTS approvals_kind_check;
ALTER TABLE approvals ADD CONSTRAINT approvals_kind_check CHECK (kind IN ('story','reference','anchor','final'));
ALTER TABLE operations DROP CONSTRAINT IF EXISTS operations_provider_check;
ALTER TABLE operations ADD CONSTRAINT operations_provider_check CHECK (provider IN ('mock','pipeline_mock','live'));
ALTER TABLE operations ADD COLUMN IF NOT EXISTS request_id text;
ALTER TABLE operations ADD COLUMN IF NOT EXISTS reservation_usd numeric NOT NULL DEFAULT 0;
ALTER TABLE operations ADD COLUMN IF NOT EXISTS error_status integer;
ALTER TABLE operations ADD COLUMN IF NOT EXISTS cost_unknown boolean NOT NULL DEFAULT false;
ALTER TABLE episodes ADD COLUMN IF NOT EXISTS budget_usd numeric NOT NULL DEFAULT 1 CHECK (budget_usd > 0 AND budget_usd <= 1);
CREATE TABLE IF NOT EXISTS canon_versions (
    sha256 text PRIMARY KEY, sources jsonb NOT NULL, scope text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS episode_context (
    episode_id uuid PRIMARY KEY REFERENCES episodes(id),
    canon_sha256 text NOT NULL REFERENCES canon_versions(sha256),
    snapshot jsonb NOT NULL, sha256 text NOT NULL
);
CREATE TABLE IF NOT EXISTS theme_reservations (
    episode_id uuid PRIMARY KEY REFERENCES episodes(id),
    provider text NOT NULL, theme_key text NOT NULL,
    UNIQUE(provider, theme_key)
);
CREATE TABLE IF NOT EXISTS story_history (
    episode_id uuid PRIMARY KEY REFERENCES episodes(id),
    theme text NOT NULL, title text NOT NULL, summary text NOT NULL,
    story_sha256 text NOT NULL,
    stage text NOT NULL CHECK (stage IN ('DRAFT','STORY_APPROVED','COMPLETE')),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS live_experiment_slot (
    id integer PRIMARY KEY CHECK (id=1),
    episode_id uuid UNIQUE NOT NULL REFERENCES episodes(id)
);
CREATE TABLE IF NOT EXISTS episode_events (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    episode_id uuid NOT NULL REFERENCES episodes(id),
    event text NOT NULL, details jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
