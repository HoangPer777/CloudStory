CREATE EXTENSION IF NOT EXISTS vector;
CREATE TABLE daily_campaigns (
    id uuid PRIMARY KEY, idempotency_key text NOT NULL UNIQUE,
    request jsonb NOT NULL, request_sha text NOT NULL, policy jsonb NOT NULL, policy_sha text NOT NULL,
    series text NOT NULL, mode text NOT NULL CHECK(mode IN ('mock','live')),
    starts_on date NOT NULL, ends_on date NOT NULL CHECK(ends_on>=starts_on),
    state text NOT NULL DEFAULT 'DRAFT' CHECK(state IN ('DRAFT','ACTIVE','PAUSED','EXPIRED')),
    reason text, created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE campaign_days (
    campaign_id uuid REFERENCES daily_campaigns(id), local_day date NOT NULL,
    state text NOT NULL DEFAULT 'PLANNING' CHECK(state IN ('PLANNING','PRODUCING','COMPLETE','SKIPPED','UNKNOWN','BLOCKED')),
    episode_id uuid UNIQUE REFERENCES episodes(id), idea_id uuid,
    workflow_id text NOT NULL UNIQUE, delivered boolean NOT NULL DEFAULT false,
    reason text, created_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY(campaign_id,local_day)
);
CREATE TABLE campaign_batches (
    id uuid PRIMARY KEY, campaign_id uuid NOT NULL REFERENCES daily_campaigns(id), local_day date NOT NULL,
    ordinal integer NOT NULL CHECK(ordinal BETWEEN 1 AND 6), done boolean NOT NULL DEFAULT false,
    UNIQUE(campaign_id,local_day,ordinal)
);
CREATE TABLE campaign_calls (
    id uuid PRIMARY KEY, campaign_id uuid NOT NULL REFERENCES daily_campaigns(id),
    call_key text NOT NULL, action text NOT NULL CHECK(action IN ('ideas','embedding','idea_qc','novelty_qc')),
    business_sha text NOT NULL, input_sha text NOT NULL, request jsonb NOT NULL,
    account text NOT NULL, model text NOT NULL, provider text NOT NULL,
    local_day date NOT NULL, created_at timestamptz NOT NULL DEFAULT now(), UNIQUE(campaign_id,call_key)
);
CREATE TABLE campaign_call_events (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, call_id uuid NOT NULL REFERENCES campaign_calls(id),
    fence uuid NOT NULL, state text NOT NULL CHECK(state IN ('CLAIMED','SETTLED','UNKNOWN')),
    amount numeric NOT NULL CHECK(amount>=0 AND amount<'Infinity'::numeric), evidence jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(), UNIQUE(call_id,state)
);
CREATE VIEW campaign_current AS
    SELECT DISTINCT ON(call_id) * FROM campaign_call_events ORDER BY call_id,id DESC;
CREATE TABLE narrative_records (
    id uuid PRIMARY KEY, series text NOT NULL, mode text NOT NULL CHECK(mode IN ('mock','live')),
    kind text NOT NULL CHECK(kind IN ('IDEA','STORY')), origin_sha text NOT NULL,
    source_sha text NOT NULL, content jsonb NOT NULL, campaign_id uuid REFERENCES daily_campaigns(id),
    episode_id uuid REFERENCES episodes(id), local_day date NOT NULL,
    state text NOT NULL CHECK(state IN ('CANDIDATE','READY','RESERVED','USED','REJECTED','RETIRED')),
    created_at timestamptz NOT NULL DEFAULT now(), UNIQUE(series,mode,kind,origin_sha)
);
ALTER TABLE campaign_days ADD CONSTRAINT campaign_day_idea_fk FOREIGN KEY(idea_id) REFERENCES narrative_records(id);
CREATE TABLE narrative_vectors (
    record_id uuid NOT NULL REFERENCES narrative_records(id), view_name text NOT NULL CHECK(view_name IN ('topic','plot')),
    role text NOT NULL CHECK(role IN ('document','query')), model text NOT NULL CHECK(model='qwen/qwen3-embedding-8b'),
    recipe text NOT NULL CHECK(recipe='qwen-novelty/v1'), source_sha text NOT NULL,
    embedding vector(4096) NOT NULL CHECK(vector_norm(embedding)>0),
    call_id uuid NOT NULL REFERENCES campaign_calls(id), PRIMARY KEY(record_id,view_name,role,model,recipe,source_sha)
);
CREATE INDEX narrative_scope ON narrative_records(series,mode,kind,state);
CREATE TABLE campaign_events (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, campaign_id uuid REFERENCES daily_campaigns(id),
    local_day date, code text NOT NULL, details jsonb NOT NULL, created_at timestamptz NOT NULL DEFAULT now()
);
