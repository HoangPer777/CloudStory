CREATE TABLE IF NOT EXISTS episodes (
    id uuid PRIMARY KEY,
    idempotency_key text NOT NULL UNIQUE,
    theme text NOT NULL,
    workflow_id text NOT NULL UNIQUE,
    status text NOT NULL DEFAULT 'QUEUED',
    revision integer NOT NULL DEFAULT 1 CHECK (revision > 0),
    provider text NOT NULL DEFAULT 'mock' CHECK (provider = 'mock'),
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS workflow_starts (
    episode_id uuid PRIMARY KEY REFERENCES episodes(id),
    delivered boolean NOT NULL DEFAULT false
);
CREATE TABLE IF NOT EXISTS artifacts (
    episode_id uuid NOT NULL REFERENCES episodes(id),
    kind text NOT NULL,
    revision integer NOT NULL,
    content jsonb NOT NULL,
    sha256 text NOT NULL CHECK (length(sha256) = 64),
    PRIMARY KEY (episode_id, kind, revision)
);
CREATE TABLE IF NOT EXISTS approvals (
    episode_id uuid NOT NULL REFERENCES episodes(id),
    kind text NOT NULL CHECK (kind IN ('story','reference','anchor')),
    revision integer NOT NULL,
    sha256 text NOT NULL,
    approved_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (episode_id, kind, revision),
    FOREIGN KEY (episode_id, kind, revision) REFERENCES artifacts(episode_id, kind, revision)
);
CREATE TABLE IF NOT EXISTS operations (
    episode_id uuid NOT NULL REFERENCES episodes(id),
    name text NOT NULL,
    outcome text NOT NULL CHECK (outcome IN ('IN_FLIGHT','COMPLETED','UNKNOWN')),
    provider text NOT NULL CHECK (provider = 'mock'),
    cost_usd numeric NOT NULL DEFAULT 0 CHECK (cost_usd >= 0),
    PRIMARY KEY (episode_id, name)
);
