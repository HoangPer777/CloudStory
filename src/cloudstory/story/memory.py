"""Build a series snapshot inside the caller's transaction; no provider filtering."""
from psycopg.types.json import Jsonb

from cloudstory.persistence.repository import Conflict, digest, theme_key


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


def writing_memory(data):
    """Only explicitly confirmed facts may be used as facts. Mock briefs stay separate."""
    facts = sorted((row for row in data['facts'] if row['actor'] == 'owner'),
                   key=lambda row: row['id'], reverse=True)
    recent = sorted(data['draft_warnings'] + data['published'], key=lambda row: row['id'], reverse=True)
    return {
        'facts_confirmed_by_owner': [row['payload'] for row in facts[:40]],
        'history_confirmed': data['history_confirmed'],
        'avoid_repeating_only': [
            {key: row['payload'][key] for key in ('title', 'pattern', 'motif', 'timeline', 'hook', 'prop', 'payoff')
             if key in row['payload']} for row in recent[:12]],
    }


def record_reader(conn, eid, revision, final, lineage, direction):
    """An internal reading copy is neither publication nor approval of evolving canon."""
    from cloudstory.evaluation.auto_policy import CANARY_SERIES

    from .series_pack import SERIES
    live = final['provider'] == 'live'
    series = CANARY_SERIES if live else SERIES
    if not conn.execute('SELECT 1 FROM l2_runs WHERE episode_id=%s AND revision=%s AND series=%s',
                        (eid, revision, series)).fetchone():
        raise Conflict('Reader does not belong to this series')
    story = final['story']
    payload = {'title': story['title'], 'motif': story['central_detail'], 'timeline': story['timeline_mode'],
               'pattern': lineage['selection']['pattern'], 'publication': 'NOT_PUBLISHED',
               'scenes': [{'sequence': p['sequence'], 'age': p['age'], 'place': d['place'],
                           'characters': p['characters'], 'props': d['props'], 'action': p['action']}
                          for p, d in zip(story['panels'], direction['scenes'])]}
    conn.execute("""INSERT INTO l2_memory(series,item_key,kind,payload,source,actor)
                    VALUES (%s,%s,'DRAFT',%s,%s,%s)""",
                 (series, f'reader:{eid}:{revision}', Jsonb(payload), digest(final),
                  'policy:live-reader' if live else 'policy:mock-reader'))
