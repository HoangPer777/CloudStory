"""Build a series snapshot inside the caller's transaction; no provider filtering."""
from cloudstory.persistence.repository import Conflict, digest
from psycopg.types.json import Jsonb
from cloudstory.persistence.repository import theme_key


def motif_matches(memory, candidate):
    """Return published evidence for editorial review, not an automatic rejection."""
    def motif(item):
        return tuple(theme_key(item.get(field) or '') for field in ('hook', 'prop', 'payoff'))

    target = motif(candidate)
    if not all(target):
        raise Conflict('Incomplete motif: editorial review required')
    return [row['item_key'] for row in memory['published'] if motif(row['payload']) == target]


def snapshot(conn, series):
    rows = conn.execute('''SELECT DISTINCT ON (item_key) item_key,kind,payload,source,actor,id
                           FROM l2_memory WHERE series=%s ORDER BY item_key,id DESC''', (series,))
    result = {'series': series, 'facts': [], 'published': [], 'themes': [],
              'draft_warnings': [], 'history_confirmed': False}
    targets = {'FACT': 'facts', 'PUBLISHED': 'published', 'THEME': 'themes', 'DRAFT': 'draft_warnings'}
    for row in rows:
        if row['kind'] == 'HISTORY_CONFIRMED':
            result['history_confirmed'] = True
        elif row['kind'] in targets:
            result[targets[row['kind']]].append(row)
    return result


def freeze(conn, eid, revision, series, policy):
    episode = conn.execute('SELECT revision FROM episodes WHERE id=%s FOR UPDATE', (eid,)).fetchone()
    if not episode or revision != episode['revision']:
        raise Conflict('Stale episode revision')
    old = conn.execute('SELECT * FROM l2_runs WHERE episode_id=%s AND revision=%s',
                       (eid, revision)).fetchone()
    if old:
        if (old['series'] != series or old['policy_version'] != policy
                or digest(old['snapshot']) != old['snapshot_sha']):
            raise Conflict('Snapshot mismatch')
        return old['snapshot']
    data = snapshot(conn, series)
    conn.execute('INSERT INTO l2_runs VALUES (%s,%s,%s,%s,%s,%s)',
                 (eid, revision, series, policy, Jsonb(data), digest(data)))
    return data
