-- No backfill: existing episodes and approval records remain v1.
CREATE TABLE l2_runs (
    episode_id uuid REFERENCES episodes(id), revision integer CHECK (revision > 0),
    series text NOT NULL, policy_version text NOT NULL, snapshot jsonb NOT NULL,
    snapshot_sha text NOT NULL CHECK (snapshot_sha ~ '^[0-9a-f]{64}$'),
    PRIMARY KEY (episode_id, revision)
);
CREATE TABLE l2_memory (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    series text NOT NULL, item_key text NOT NULL,
    kind text NOT NULL CHECK (kind IN ('FACT','DRAFT','PUBLISHED','THEME','HISTORY_CONFIRMED','REVOKED')),
    payload jsonb NOT NULL, source text NOT NULL CHECK (btrim(source) <> ''),
    actor text NOT NULL CHECK (btrim(actor) <> ''), created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX l2_memory_latest ON l2_memory(series,item_key,id DESC);
CREATE TABLE l2_days (
    series text NOT NULL, local_day date NOT NULL, theme_key text NOT NULL,
    episode_id uuid UNIQUE REFERENCES episodes(id), PRIMARY KEY (series,local_day)
);
CREATE TABLE l2_intents (
    intent_id uuid PRIMARY KEY, episode_id uuid NOT NULL, revision integer NOT NULL,
    step text NOT NULL, input_sha text NOT NULL CHECK (input_sha ~ '^[0-9a-f]{64}$'),
    UNIQUE (episode_id, revision, step),
    FOREIGN KEY (episode_id, revision) REFERENCES l2_runs
);
CREATE TABLE l2_attempt_events (
    event_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    intent_id uuid NOT NULL REFERENCES l2_intents, fence uuid NOT NULL,
    state text NOT NULL CHECK (state IN ('CLAIMED','UNKNOWN','SETTLED','UNSENT')),
    amount numeric NOT NULL CHECK (amount >= 0 AND amount < 'Infinity'::numeric),
    evidence jsonb NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (intent_id, fence, state)
);
CREATE INDEX l2_attempt_latest ON l2_attempt_events(intent_id,event_id DESC);
CREATE VIEW l2_current AS
    SELECT DISTINCT ON (intent_id) * FROM l2_attempt_events ORDER BY intent_id,event_id DESC;
CREATE TABLE l2_events (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    episode_id uuid NOT NULL, revision integer NOT NULL,
    kind text NOT NULL CHECK (kind IN ('QC','DECISION','GRANT','REVOKE','DELIVERY','POST_COPY','OUTBOX','ACK')),
    actor text NOT NULL CHECK (btrim(actor) <> ''), details jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (episode_id,revision) REFERENCES l2_runs
);
