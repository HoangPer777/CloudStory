CREATE TABLE generation_requests (
    id uuid PRIMARY KEY,
    episode_id uuid NOT NULL REFERENCES episodes(id),
    kind text NOT NULL CHECK (kind IN ('story', 'panel')),
    panel_sequence integer,
    idempotency_key text NOT NULL UNIQUE,
    workflow_id text NOT NULL UNIQUE,
    delivered boolean NOT NULL DEFAULT false,
    status text NOT NULL DEFAULT 'PENDING'
        CHECK (status IN ('PENDING', 'RUNNING', 'COMPLETE', 'UNKNOWN')),
    error text,
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK ((kind = 'story' AND panel_sequence IS NULL) OR
           (kind = 'panel' AND panel_sequence BETWEEN 1 AND 5))
);

CREATE UNIQUE INDEX generation_requests_one_story_per_episode
    ON generation_requests(episode_id) WHERE kind = 'story';
CREATE UNIQUE INDEX generation_requests_one_request_per_panel
    ON generation_requests(episode_id, panel_sequence) WHERE kind = 'panel';
