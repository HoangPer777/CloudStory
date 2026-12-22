"""Append-only L2 reservations. Not an authorization to call a provider."""
from decimal import Decimal, InvalidOperation
import re
from uuid import uuid4

from psycopg.types.json import Jsonb

from cloudstory.persistence.database import connect
from cloudstory.persistence.repository import Conflict


def money(value):
    if value is None or isinstance(value, bool):
        raise ValueError('Invalid USD amount')
    try:
        amount = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError('Invalid USD amount') from exc
    if not amount.is_finite() or amount < 0:
        raise ValueError('Invalid USD amount')
    return amount


def _lock(conn, eid, revision):
    row = conn.execute('SELECT revision,budget_usd FROM episodes WHERE id=%s FOR UPDATE', (eid,)).fetchone()
    if not row or row['revision'] != revision:
        raise Conflict('Stale revision')
    return row['budget_usd']


def chargeable_attempt(alias):
    """Only a specifically owner-excepted UNKNOWN reservation is excluded, never its history."""
    if alias not in ('a', 'c'):
        raise ValueError('Invalid ledger alias')
    return f"""NOT ({alias}.state='UNKNOWN' AND EXISTS (
        SELECT 1 FROM l2_events r WHERE r.kind='DECISION' AND r.actor='owner'
        AND r.details->>'action'='FINAL_QC_413_RECOVERY_AUTHORIZED'
        AND r.details->>'source_intent'={alias}.intent_id::text
        AND r.details->>'source_fence'={alias}.fence::text))"""


def _account_usage(conn, account, *, strict=False):
    episode = conn.execute('''SELECT coalesce(sum(c.amount),0) AS spent,
        coalesce(bool_or(c.state='UNKNOWN'),false) AS blocked,
        coalesce(bool_or(c.state='CLAIMED'),false) AS in_flight FROM l2_current c
        JOIN l2_attempt_events a USING(intent_id,fence)
        WHERE a.state='CLAIMED' AND a.evidence->>'account'=%s
        AND (c.state IN ('CLAIMED','UNKNOWN') OR c.created_at >=
        date_trunc('month',now(),'Asia/Ho_Chi_Minh')) AND '''
        + ('true' if strict else chargeable_attempt('c')), (account,)).fetchone()
    planning = conn.execute('''SELECT coalesce(sum(c.amount),0) AS spent,
        coalesce(bool_or(c.state='UNKNOWN'),false) AS blocked,
        coalesce(bool_or(c.state='CLAIMED'),false) AS in_flight
        FROM campaign_current c JOIN campaign_calls p ON p.id=c.call_id
        WHERE p.account=%s AND (c.state IN ('CLAIMED','UNKNOWN') OR c.created_at >=
        date_trunc('month',now(),'Asia/Ho_Chi_Minh'))''', (account,)).fetchone()
    return {'spent': episode['spent'] + planning['spent'],
            'blocked': episode['blocked'] or planning['blocked'],
            'in_flight': episode['in_flight'] or planning['in_flight']}


def _account_day_usage(conn, account, day):
    """Actual ledger timestamps govern day spending, never a caller's campaign label."""
    return conn.execute('''SELECT coalesce(sum(amount),0) AS spent FROM (
        SELECT c.amount,c.created_at FROM l2_current c
        JOIN l2_attempt_events a USING(intent_id,fence)
        WHERE a.state='CLAIMED' AND a.evidence->>'account'=%s
        UNION ALL
        SELECT c.amount,c.created_at FROM campaign_current c
        JOIN campaign_calls p ON p.id=c.call_id WHERE p.account=%s
        ) charges WHERE (created_at AT TIME ZONE 'Asia/Ho_Chi_Minh')::date=%s''',
        (account, account, day)).fetchone()['spent']


def account_usage(url, account, *, strict=False):
    with connect(url) as conn:
        return _account_usage(conn, account, strict=strict)


def _check_grant(conn, eid, revision, step, binding, reserve):
    # Serialize the account-wide check, including reservations by other episodes.
    conn.execute('SELECT pg_advisory_xact_lock(793247)')
    grant = conn.execute('''SELECT kind,details FROM l2_events
                            WHERE episode_id=%s AND revision=%s AND kind IN ('GRANT','REVOKE')
                            ORDER BY id DESC LIMIT 1''', (eid, revision)).fetchone()
    if not grant or grant['kind'] != 'GRANT':
        raise Conflict('Missing or revoked grant')
    rules = grant['details']
    auto = conn.execute('SELECT *,expires_at>clock_timestamp() AS unexpired FROM auto_episode_runs WHERE episode_id=%s', (eid,)).fetchone()
    if auto:
        from cloudstory.persistence.repository import digest
        if (auto['cancel_requested'] or not auto['unexpired'] or auto['revision'] != revision
                or digest(auto['policy']) != auto['policy_sha256']
                or rules.get('auto_policy_sha256') != auto['policy_sha256']
                or binding.get('auto_policy_sha256') != auto['policy_sha256']
                or rules.get('final_qc_recovery')):
            raise Conflict('Auto-run stopped, expired or policy/grant mismatch')
    route = binding.get('route') if binding else None
    if (not binding or route not in ('mock', 'openrouter')
            or not all(binding.get(k) for k in ('account', 'model', 'route', 'pack_sha', 'policy'))
            or rules.get('steps', {}).get(step) != binding):
        raise Conflict('Grant does not match inputs')
    if route == 'openrouter':
        from cloudstory.providers.live_budget import MODE, POLICY, stop_threshold
        try:
            stop_threshold(rules.get('stop_usd'), rules.get('budget_mode'))
        except ValueError:
            raise Conflict('Invalid live spending policy') from None
        if (binding.get('budget_mode') != MODE or binding['policy'] != POLICY
                or binding.get('provider') not in ('openai', 'google-ai-studio')
                or not binding.get('context_sha')):
            raise Conflict('Invalid live grant binding')
    valid = conn.execute('''SELECT 1 FROM l2_runs r JOIN episodes e ON e.id=r.episode_id
                            WHERE r.episode_id=%s AND r.revision=%s AND r.policy_version=%s
                            AND e.provider=%s AND e.status NOT IN
                            ('CANCELLED','UNKNOWN','BLOCKED_COST','BLOCKED_CONTENT','BLOCKED_CONFIG','COMPLETE')
                            AND %s::timestamptz > clock_timestamp()''',
                          (eid, revision, binding['policy'], 'live' if route == 'openrouter' else 'pipeline_mock',
                           rules.get('expires_at'))).fetchone()
    if not valid:
        raise Conflict('Expired grant, blocked episode or incompatible provider')
    usage = _account_usage(conn, binding['account'], strict=bool(auto))
    if auto:
        from cloudstory.providers.live_budget import account_reservation
        spent = conn.execute('SELECT coalesce(sum(a.amount),0) AS amount FROM l2_current a JOIN l2_intents i USING(intent_id) WHERE i.episode_id=%s', (eid,)).fetchone()['amount']
        try:
            reserve = min(reserve, account_reservation(spent, rules['stop_usd'], usage['spent'],
                                                      rules['month_cap'], unresolved=usage['blocked']))
        except ValueError:
            raise Conflict('Auto-run account allowance unavailable') from None
    if (reserve <= 0 or reserve > money(rules.get('call_cap')) or usage['blocked']
            or (route == 'openrouter' and usage['in_flight'])
            or usage['spent'] + reserve > money(rules.get('month_cap'))):
        raise Conflict('Unresolved attempt or budget limit')
    return reserve


def claim(url, eid, revision, step, input_sha, reserve, *, binding=None):
    """An existing claim never grants a second send, even with identical inputs."""
    reserve = money(reserve)
    with connect(url) as conn:
        budget = _lock(conn, eid, revision)
        prior = conn.execute('''SELECT i.intent_id,i.input_sha,c.state FROM l2_intents i
                                JOIN l2_current c USING(intent_id)
                                WHERE i.episode_id=%s AND i.revision=%s AND i.step=%s''',
                             (eid, revision, step)).fetchone()
        if prior and prior['input_sha'] != input_sha:
            raise Conflict('Intent digest changed')
        if prior and prior['state'] != 'UNSENT':
            return {'claimed': False, 'state': prior['state']}
        if binding is None:
            if not conn.execute("SELECT 1 FROM episodes WHERE id=%s AND provider='mock'", (eid,)).fetchone():
                raise Conflict('Missing grant binding')
        else:
            reserve = _check_grant(conn, eid, revision, step, binding, reserve)
        usage = conn.execute('''SELECT sum(c.amount) AS amount,bool_or(c.state='UNKNOWN') AS blocked
                                FROM l2_current c JOIN l2_intents i USING(intent_id)
                                 WHERE i.episode_id=%s AND ''' + chargeable_attempt('c'), (eid,)).fetchone()
        if usage['blocked'] or (usage['amount'] or 0) + reserve > budget:
            raise Conflict('Unknown cost or insufficient episode budget')
        intent = prior['intent_id'] if prior else uuid4()
        if not prior:
            conn.execute('INSERT INTO l2_intents VALUES (%s,%s,%s,%s,%s)',
                         (intent, eid, revision, step, input_sha))
        fence = uuid4()
        conn.execute('''INSERT INTO l2_attempt_events(intent_id,fence,state,amount,evidence)
                        VALUES (%s,%s,'CLAIMED',%s,%s)''', (intent, fence, reserve, Jsonb(binding or {})))
        return {'claimed': True, 'intent': intent, 'fence': fence}


def finish(url, eid, revision, intent, fence, state, evidence, cost=None, *, recovery=False):
    if state not in ('UNKNOWN', 'UNSENT', 'SETTLED') or not evidence:
        raise ValueError('Outcome and evidence required')
    with connect(url) as conn:
        _lock(conn, eid, revision)
        current = conn.execute('''SELECT c.* FROM l2_current c JOIN l2_intents i USING(intent_id)
                                  WHERE i.episode_id=%s AND i.revision=%s AND i.intent_id=%s''',
                               (eid, revision, intent)).fetchone()
        if not current or current['fence'] != fence:
            raise Conflict('Stale or closed attempt')
        if recovery:
            if state != 'SETTLED' or not evidence.get('receipt_sha') or not evidence.get('request_id'):
                raise Conflict('Receipt evidence required')
            if current['state'] == 'SETTLED' and current['evidence'] == evidence and current['amount'] == money(cost):
                return
        if current['state'] != 'CLAIMED' and not (recovery and current['state'] == 'UNKNOWN'):
            raise Conflict('Stale or closed attempt')
        amount = current['amount']
        if state == 'UNSENT':
            if evidence.get('confirmed_not_sent') is not True:
                raise Conflict('Missing proof of non-delivery')
            if current['evidence']:
                raise Conflict('Bound attempt cannot be released without reconciliation')
            amount = 0
        elif state == 'SETTLED':
            amount = money(cost)
            if amount > current['amount']:
                # Only explicit live stop-between-calls consent permits recording an overrun.
                # Never discard an actual charge merely because it exceeded an estimate.
                binding = conn.execute("""SELECT evidence FROM l2_attempt_events
                                          WHERE intent_id=%s AND fence=%s AND state='CLAIMED'""",
                                       (intent, fence)).fetchone()
                rules = binding['evidence'] if binding else {}
                if rules.get('route') != 'openrouter' or rules.get('budget_mode') != 'stop-between-calls':
                    raise Conflict('Charge exceeds reservation')
        conn.execute('''INSERT INTO l2_attempt_events(intent_id,fence,state,amount,evidence)
                        VALUES (%s,%s,%s,%s,%s)''', (intent, fence, state, amount, Jsonb(evidence)))


def reconcile(url, store, eid, revision, step, expected_sha, billing_id, billing_cost):
    """Reconcile one existing attempt against independent billing evidence, never resend."""
    with connect(url) as conn:
        item = conn.execute('''SELECT i.intent_id,i.input_sha,c.fence FROM l2_intents i
                               JOIN l2_current c USING(intent_id)
                               WHERE i.episode_id=%s AND i.revision=%s AND i.step=%s''',
                            (eid, revision, step)).fetchone()
    if not item or item['input_sha'] != expected_sha:
        raise Conflict('Unknown intent or stale input')
    data, checksum = store.attempt_receipt(eid, item['fence'])
    blob_name = 'final_qc' if step == 'final_recovery_qc' else step
    if (data.get('intent') != str(item['intent_id']) or data.get('input_sha') != expected_sha
            or data.get('revision') != revision or data['blob']['name'] != blob_name
            or not billing_id or data.get('request_id') != billing_id
            or money(data.get('cost')) != money(billing_cost)):
        raise Conflict('Billing or receipt mismatch')
    evidence = {'receipt_sha': checksum, 'request_id': billing_id, 'blob': data['blob']}
    finish(url, eid, revision, item['intent_id'], item['fence'], 'SETTLED', evidence,
           billing_cost, recovery=True)
    return data['blob']


def record_final_qc_413_evidence(url, eid, revision, expected_sha, expected_fence,
                                 generation_id, *, owner_confirmed=False):
    """Record owner-inspected provider logs only; NOT settlement or retry authority.

    Internal operation for an owner-authorized caller, not an authentication endpoint.
    Provider log rejection does not establish a zero charge. All financial fences stay closed.
    """
    if owner_confirmed is not True:
        raise Conflict('Explicit owner confirmation of inspected provider logs required')
    if (type(revision) is not int or revision < 1
            or not isinstance(expected_sha, str) or not re.fullmatch(r'[a-f0-9]{64}', expected_sha)
            or not isinstance(generation_id, str)
            or not re.fullmatch(r'gen-[A-Za-z0-9_-]{1,124}', generation_id)):
        raise Conflict('Exact revision, input hash and provider generation ID required')
    with connect(url) as conn:
        _lock(conn, eid, revision)
        item = conn.execute('''SELECT i.intent_id,i.input_sha,c.fence,c.state,c.evidence,
                                      e.provider,e.status
                               FROM l2_intents i JOIN l2_current c USING(intent_id)
                               JOIN episodes e ON e.id=i.episode_id
                               WHERE i.episode_id=%s AND i.revision=%s AND i.step='final_qc' ''',
                            (eid, revision)).fetchone()
        if (not item or item['provider'] != 'live' or item['state'] != 'UNKNOWN'
                or item['input_sha'] != expected_sha or str(item['fence']) != str(expected_fence)
                or item['evidence'].get('error_type') != 'OpenRouterError'
                or item['evidence'].get('http_status') not in (None, 413)):
            raise Conflict('Exact unresolved live final QC provider attempt required')
        binding = conn.execute('''SELECT evidence FROM l2_attempt_events
                                  WHERE intent_id=%s AND fence=%s AND state='CLAIMED' ''',
                               (item['intent_id'], item['fence'])).fetchone()
        from cloudstory.evaluation.live_qc import MODEL, PROVIDER
        if (not binding or binding['evidence'].get('route') != 'openrouter'
                or binding['evidence'].get('model') != MODEL
                or binding['evidence'].get('provider') != PROVIDER):
            raise Conflict('Pinned final QC provider binding required')
        details = {'action': 'FINAL_QC_413_EVIDENCE_RECORDED',
                   'intent_id': str(item['intent_id']), 'fence': str(item['fence']),
                   'input_sha256': expected_sha, 'generation_id': generation_id,
                   'model': MODEL, 'provider': PROVIDER, 'http_status': 413,
                   'source': 'owner_inspected_openrouter_logs',
                   'cost_usd': None, 'cost_status': 'UNRESOLVED', 'retry_authorized': False}
        previous = conn.execute('''SELECT id,details FROM l2_events
                                   WHERE episode_id=%s AND revision=%s AND kind='DECISION'
                                   AND details->>'action'='FINAL_QC_413_EVIDENCE_RECORDED'
                                   AND details->>'fence'=%s ORDER BY id DESC LIMIT 1''',
                                (eid, revision, str(item['fence']))).fetchone()
        if previous:
            if previous['details'] != details:
                raise Conflict('Conflicting provider-log evidence for this attempt')
            return {'event_id': previous['id'], 'existing': True}
        event = conn.execute('''INSERT INTO l2_events(episode_id,revision,kind,actor,details)
                                VALUES (%s,%s,'DECISION','owner',%s) RETURNING id''',
                             (eid, revision, Jsonb(details))).fetchone()
        return {'event_id': event['id'], 'existing': False}
