"""Explicit migrations only; importing the API never mutates schema."""
import os
from pathlib import Path
import psycopg
from psycopg import sql
from psycopg.rows import dict_row


def connect(url):
    return psycopg.connect(url, row_factory=dict_row, connect_timeout=5)


def migrate():
    with connect(os.environ['CLOUDSTORY_MIGRATION_URL']) as conn:
        conn.execute(Path('/app/migrations/001_episode_foundation.sql').read_text(encoding='utf-8'))
        conn.execute('CREATE TABLE IF NOT EXISTS schema_migrations (name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())')
        name = '002_episode_pipeline.sql'
        conn.execute('SELECT pg_advisory_xact_lock(793245)')
        if not conn.execute('SELECT 1 FROM schema_migrations WHERE name=%s', (name,)).fetchone():
            conn.execute((Path('/app/migrations') / name).read_text(encoding='utf-8'))
            conn.execute('INSERT INTO schema_migrations(name) VALUES (%s)', (name,))
        name = '003_generation_requests.sql'
        if not conn.execute('SELECT 1 FROM schema_migrations WHERE name=%s', (name,)).fetchone():
            conn.execute((Path('/app/migrations') / name).read_text(encoding='utf-8'))
            conn.execute('INSERT INTO schema_migrations(name) VALUES (%s)', (name,))
        conn.execute("DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='cloudstory_app') THEN CREATE ROLE cloudstory_app LOGIN; END IF; END $$")
        name = '004_live_slot_release.sql'
        if not conn.execute('SELECT 1 FROM schema_migrations WHERE name=%s', (name,)).fetchone():
            conn.execute((Path('/app/migrations') / name).read_text(encoding='utf-8'))
            conn.execute('INSERT INTO schema_migrations(name) VALUES (%s)', (name,))
        name = '005_panel_batch_generation.sql'
        if not conn.execute('SELECT 1 FROM schema_migrations WHERE name=%s', (name,)).fetchone():
            conn.execute((Path('/app/migrations') / name).read_text(encoding='utf-8'))
            conn.execute('INSERT INTO schema_migrations(name) VALUES (%s)', (name,))
        name = '006_l2_control.sql'
        if not conn.execute('SELECT 1 FROM schema_migrations WHERE name=%s', (name,)).fetchone():
            conn.execute((Path('/app/migrations') / name).read_text(encoding='utf-8'))
            conn.execute('INSERT INTO schema_migrations(name) VALUES (%s)', (name,))
        name = '007_generation_request_cancellation.sql'
        if not conn.execute('SELECT 1 FROM schema_migrations WHERE name=%s', (name,)).fetchone():
            conn.execute((Path('/app/migrations') / name).read_text(encoding='utf-8'))
            conn.execute('INSERT INTO schema_migrations(name) VALUES (%s)', (name,))
        name = '008_auto_episode_runs.sql'
        if not conn.execute('SELECT 1 FROM schema_migrations WHERE name=%s', (name,)).fetchone():
            conn.execute((Path('/app/migrations') / name).read_text(encoding='utf-8'))
            conn.execute('INSERT INTO schema_migrations(name) VALUES (%s)', (name,))
        name = '009_daily_campaigns.sql'
        if not conn.execute('SELECT 1 FROM schema_migrations WHERE name=%s', (name,)).fetchone():
            conn.execute((Path('/app/migrations') / name).read_text(encoding='utf-8'))
            conn.execute('INSERT INTO schema_migrations(name) VALUES (%s)', (name,))
        name = '010_auto_run_v2.sql'
        if not conn.execute('SELECT 1 FROM schema_migrations WHERE name=%s', (name,)).fetchone():
            conn.execute((Path('/app/migrations') / name).read_text(encoding='utf-8'))
            conn.execute('INSERT INTO schema_migrations(name) VALUES (%s)', (name,))
        name = '011_manual_panel_approvals.sql'
        if not conn.execute('SELECT 1 FROM schema_migrations WHERE name=%s', (name,)).fetchone():
            conn.execute((Path('/app/migrations') / name).read_text(encoding='utf-8'))
            conn.execute('INSERT INTO schema_migrations(name) VALUES (%s)', (name,))
        conn.execute(sql.SQL('ALTER ROLE cloudstory_app PASSWORD {}').format(
            sql.Literal(os.environ['CLOUDSTORY_DB_PASSWORD'])))
        conn.execute('GRANT USAGE ON SCHEMA public TO cloudstory_app')
        conn.execute('GRANT SELECT, INSERT ON ALL TABLES IN SCHEMA public TO cloudstory_app')
        conn.execute('GRANT UPDATE ON episodes, workflow_starts, operations TO cloudstory_app')
        conn.execute('GRANT UPDATE ON generation_requests TO cloudstory_app')
        conn.execute('REVOKE UPDATE, DELETE ON artifacts, approvals FROM cloudstory_app')
        conn.execute('REVOKE UPDATE, DELETE, TRUNCATE ON l2_runs, l2_memory, l2_days, '
                     'l2_intents, l2_attempt_events, l2_events FROM cloudstory_app')
        conn.execute('REVOKE INSERT, UPDATE, DELETE ON l2_current FROM cloudstory_app')
        conn.execute('GRANT UPDATE ON story_history TO cloudstory_app')
        conn.execute('REVOKE UPDATE, DELETE, TRUNCATE ON auto_episode_runs FROM cloudstory_app')
        conn.execute('GRANT UPDATE(current_stage,cancel_requested,stopped_reason) ON auto_episode_runs TO cloudstory_app')
        conn.execute('REVOKE UPDATE, DELETE, TRUNCATE ON daily_campaigns,campaign_days,campaign_batches, '
                     'campaign_calls,campaign_call_events,narrative_records,narrative_vectors,campaign_events FROM cloudstory_app')
        conn.execute('REVOKE INSERT, UPDATE, DELETE ON campaign_current FROM cloudstory_app')
        conn.execute('GRANT UPDATE(state,reason) ON daily_campaigns TO cloudstory_app')
        conn.execute('GRANT UPDATE(state,episode_id,idea_id,reason,delivered) ON campaign_days TO cloudstory_app')
        conn.execute('GRANT UPDATE(done) ON campaign_batches TO cloudstory_app')
        conn.execute('GRANT UPDATE(state) ON narrative_records TO cloudstory_app')
        conn.execute('GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO cloudstory_app')


if __name__ == '__main__':
    migrate()
