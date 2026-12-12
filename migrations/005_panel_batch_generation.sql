ALTER TABLE generation_requests
    DROP CONSTRAINT IF EXISTS generation_requests_kind_check;
ALTER TABLE generation_requests
    DROP CONSTRAINT IF EXISTS generation_requests_check;

ALTER TABLE generation_requests
    ADD CONSTRAINT generation_requests_kind_check
        CHECK (kind IN ('story', 'panel', 'panel_batch'));
ALTER TABLE generation_requests
    ADD CONSTRAINT generation_requests_panel_sequence_check
        CHECK ((kind = 'story' AND panel_sequence IS NULL) OR
               (kind = 'panel' AND panel_sequence BETWEEN 1 AND 5) OR
               (kind = 'panel_batch' AND panel_sequence IS NULL));

CREATE UNIQUE INDEX generation_requests_one_panel_batch_per_episode
    ON generation_requests(episode_id) WHERE kind = 'panel_batch';
