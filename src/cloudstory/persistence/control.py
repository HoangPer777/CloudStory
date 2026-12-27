"""Append-only L2 reservations. Not an authorization to call a provider."""
import re
from contextlib import nullcontext
from decimal import Decimal, InvalidOperation
from uuid import uuid4

from psycopg.types.json import Jsonb

from cloudstory.persistence.database import connect
from cloudstory.persistence.repository import Conflict
from cloudstory.story.series_pack import PIPELINE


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


class AccountLimit(Conflict):
    """A reservation was rejected before any provider request was issued."""


def _account_usage(conn, account, *, strict=False, held_fence=None, auto_v2=False, parallel_owner=False):
    # Always count the full reservation. Only the blocking predicate is scoped.
    episode = conn.execute('''SELECT coalesce(sum(c.amount),0) AS spent,
        coalesce(bool_or(c.state='UNKNOWN' AND c.fence IS DISTINCT FROM %s::uuid
            AND NOT (%s AND EXISTS (
                SELECT 1 FROM l2_intents i JOIN episodes e ON e.id=i.episode_id AND e.revision=i.revision
                JOIN auto_episode_runs r ON r.episode_id=e.id AND r.revision=e.revision
                JOIN l2_events d ON d.episode_id=e.id AND d.revision=e.revision
                WHERE i.intent_id=c.intent_id AND e.status='CANCELLED' AND r.cancel_requested
                  AND r.current_stage='CANCELLED' AND r.policy_version='auto-episode/v2'
                  AND d.actor='owner' AND d.kind='DECISION' AND d.details->>'action'='RETIRE_AUTO_RUN'
                  AND d.details->'holds'->i.step = jsonb_build_object(
                    'intent',i.intent_id::text,'fence',c.fence::text,'amount',c.amount::text)
            ))),false) AS blocked,
        coalesce(bool_or(c.state='CLAIMED' AND NOT (%s AND EXISTS (
            SELECT 1 FROM l2_intents i JOIN auto_episode_runs r
              ON r.episode_id=i.episode_id AND r.revision=i.revision
            WHERE i.intent_id=c.intent_id AND r.policy->>'pipeline'='2.2'
              AND r.policy->>'live_profile'='owner-v2.2' AND NOT (r.policy ? 'canary_id')
              AND r.request->>'mode'='live' AND r.policy_sha256=a.evidence->>'auto_policy_sha256'
        ))),false) AS in_flight FROM l2_current c
        JOIN l2_attempt_events a USING(intent_id,fence)
        WHERE a.state='CLAIMED' AND a.evidence->>'account'=%s
        AND (c.state IN ('CLAIMED','UNKNOWN') OR c.created_at >=
        date_trunc('month',now(),'Asia/Ho_Chi_Minh')) AND '''
        + ('true' if strict else chargeable_attempt('c')),
        (held_fence, strict and auto_v2, parallel_owner, account)).fetchone()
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


def account_usage(url, account, *, strict=False, held_fence=None, auto_v2=False):
    with connect(url) as conn:
        return _account_usage(conn, account, strict=strict, held_fence=held_fence, auto_v2=auto_v2)


def anchor_404_source(conn, eid, revision):
    """Bind the opt-in to this specific unresolved attempt, not just a status code."""
    from cloudstory.evaluation.auto_policy import RECOVERY_TARGET
    if (str(eid), revision) != RECOVERY_TARGET:
        return None
    row = conn.execute("""SELECT i.intent_id,i.input_sha,a.fence,a.amount
        FROM l2_intents i JOIN l2_current a USING(intent_id)
        JOIN l2_attempt_events initial USING(intent_id,fence)
        JOIN operations o ON o.episode_id=i.episode_id AND o.name=i.step
        WHERE i.episode_id=%s AND i.revision=%s AND i.step='anchor_recovery_qc'
          AND initial.state='CLAIMED' AND initial.evidence->>'model'='openai/gpt-4.1-nano'
          AND initial.evidence->>'provider'='openai' AND initial.evidence->>'route'='openrouter'
          AND a.state='UNKNOWN' AND a.evidence->>'http_status'='404'
          AND a.evidence->>'error_type'='OpenRouterError' AND NOT a.evidence ? 'receipt_sha'
          AND NOT a.evidence ? 'request_id' AND a.amount>0 AND a.amount=initial.amount
          AND o.outcome='UNKNOWN' AND o.cost_unknown AND o.request_id IS NULL
          AND o.cost_usd=0 AND o.reservation_usd=a.amount""", (eid, revision)).fetchone()
    if row:
        return {'intent': str(row['intent_id']), 'fence': str(row['fence']),
                'input_sha': row['input_sha'], 'reserved_usd': str(row['amount'])}


def accepted_anchor_hold(conn, eid, revision):
    from cloudstory.evaluation.auto_policy import RECOVERY_TARGET
    if (str(eid), revision) != RECOVERY_TARGET:
        return None
    grant = conn.execute("""SELECT id,kind,actor,details FROM l2_events WHERE episode_id=%s
        AND revision=%s AND kind IN ('GRANT','REVOKE') ORDER BY id DESC LIMIT 1""", (eid, revision)).fetchone()
    if not grant or grant['kind'] != 'GRANT':
        return None
    decision = grant['details'].get('anchor_recovery', {})
    if decision.get('action') not in ('ACCEPT_ANCHOR_404_HOLD', 'REVIEW_LABELED_ANCHOR'):
        return None
    source = anchor_404_source(conn, eid, revision)
    if (not source or grant['actor'] != 'owner' or decision.get('hold') != source
            or not conn.execute("""SELECT 1 FROM l2_events WHERE episode_id=%s AND revision=%s
                AND kind='DECISION' AND actor='owner' AND details=%s AND id<%s""",
                (eid, revision, Jsonb(decision), grant['id'])).fetchone()):
        raise Conflict('Invalid source or consent for retained QC reservation')
    return source


def _authorized_month_cap(conn, eid, auto, grant):
    """Require a separate owner grant for reconciliation or the exact retained hold."""
    from cloudstory.evaluation.auto_policy import recovery_budget_proposal
    policy = auto['policy']
    rules = grant['details']
    if rules.get('month_cap') == policy['account_month_stop_usd']:
        return rules['month_cap']
    proposal = recovery_budget_proposal(eid, auto['revision'], policy)
    if (not proposal or grant['actor'] != 'owner' or not rules.get('anchor_recovery')
            or rules.get('month_cap') != proposal['month_cap']
            or rules.get('recovery_budget') != proposal):
        raise Conflict('Monthly allowance does not match auto policy')
    if rules['anchor_recovery'].get('action') in ('ACCEPT_ANCHOR_404_HOLD', 'REVIEW_LABELED_ANCHOR'):
        if rules['anchor_recovery'].get('budget') != proposal or not accepted_anchor_hold(conn, eid, auto['revision']):
            raise Conflict('Missing owner authorization for the retained reservation')
        return proposal['month_cap']
    # A 404, elapsed time or an absent Activity entry is not settlement evidence.
    settled = conn.execute("""SELECT 1 FROM l2_intents i JOIN l2_current a USING(intent_id)
        JOIN operations o ON o.episode_id=i.episode_id AND o.name=i.step
        JOIN l2_attempt_events original ON original.intent_id=i.intent_id AND original.fence=a.fence
        JOIN l2_events d ON d.episode_id=i.episode_id AND d.revision=i.revision
        WHERE i.episode_id=%s AND i.revision=%s AND i.step='anchor_recovery_qc'
          AND original.state='UNKNOWN' AND original.evidence->>'http_status'='404'
          AND a.state='SETTLED' AND a.evidence->>'request_id'=o.request_id
          AND o.outcome='COMPLETED' AND NOT o.cost_unknown AND o.reservation_usd=0 AND o.cost_usd=a.amount
          AND d.actor='owner' AND d.kind='DECISION' AND d.details->>'action'='CONFIRM_RECOVERY_BUDGET'
          AND d.details->'budget'=%s AND d.details->>'receipt_sha'=a.evidence->>'receipt_sha'
          AND d.details->>'source_fence'=a.fence::text AND d.created_at>=a.created_at AND d.id<%s""",
        (eid, auto['revision'], Jsonb(proposal), grant['id'])).fetchone()
    if not settled:
        raise Conflict('Reconciliation and explicit recovery budget consent required')
    return proposal['month_cap']


def _check_grant(conn, eid, revision, step, binding, reserve):
    # Serialize the account-wide check, including reservations by other episodes.
    conn.execute('SELECT pg_advisory_xact_lock(793247)')
    grant = conn.execute('''SELECT id,kind,actor,details FROM l2_events
                            WHERE episode_id=%s AND revision=%s AND kind IN ('GRANT','REVOKE')
                            ORDER BY id DESC LIMIT 1''', (eid, revision)).fetchone()
    if not grant or grant['kind'] != 'GRANT':
        raise Conflict('Missing or revoked grant')
    rules = grant['details']
    from cloudstory.persistence.repository import Repository
    auto = Repository._auto_authorization(conn, eid)
    parallel_owner = False
    if rules.get('anchor_recovery') or rules.get('manual_anchor') or rules.get('manual_reviews'):
        if not auto or not conn.execute('SELECT 1 FROM live_experiment_slot WHERE id=1 AND episode_id=%s',
                                        (eid,)).fetchone():
            raise Conflict('Recovery requires exclusive live slot')
    for panel, review in rules.get('manual_reviews', {}).items():
        from cloudstory.evaluation.auto_policy import PANELS
        if (grant['actor'] != 'owner' or panel not in PANELS[1:] or review.get('kind') != panel
                or review.get('action') != 'OWNER_REVIEWED_IMAGE' or review.get('revision') != revision
                or review.get('checked_dialogue') is not True or review.get('confirm_paid_remaining') is not True
                or review.get('policy_sha256') != rules.get('auto_policy_sha256')
                or step not in ({p+s for p in PANELS[PANELS.index(panel)+1:] for s in ('','_qc')} | {'final_qc'})
                or not conn.execute("""SELECT 1 FROM l2_events d JOIN approvals p
                    ON p.episode_id=d.episode_id AND p.revision=d.revision
                    JOIN artifacts q ON q.episode_id=p.episode_id AND q.revision=p.revision AND q.kind=p.kind||'_qc'
                    WHERE d.episode_id=%s AND d.revision=%s AND d.id<%s AND d.kind='DECISION'
                    AND d.actor='owner' AND d.details=%s AND p.kind=%s AND p.actor='owner'
                    AND p.source='manual' AND p.sha256=d.details->>'artifact_sha256'
                    AND q.sha256=d.details->>'qc_sha256'""",
                    (eid, revision, grant['id'], Jsonb(review), panel)).fetchone()):
            raise Conflict('Missing manual panel authorization')
    if rules.get('manual_anchor'):
        decision = rules['manual_anchor']
        if (grant['actor'] != 'owner' or decision.get('action') != 'OWNER_APPROVED_ANCHOR'
                or decision.get('revision') != revision or decision.get('confirm_paid_remaining') is not True
                or decision.get('checked_dialogue') is not True
                or step not in ({f'panel_{n:02d}{suffix}' for n in range(2,6) for suffix in ('','_qc')} | {'final_qc'})
                or not conn.execute("""SELECT 1 FROM l2_events d JOIN approvals p
                    ON p.episode_id=d.episode_id AND p.revision=d.revision
                    WHERE d.episode_id=%s AND d.revision=%s AND d.id<%s AND d.kind='DECISION'
                    AND d.actor='owner' AND d.details=%s AND p.kind='anchor' AND p.actor='owner'
                    AND p.source='manual' AND p.sha256=d.details->>'artifact_sha256'""",
                    (eid, revision, grant['id'], Jsonb(decision))).fetchone()):
            raise Conflict('Missing manual anchor authorization')
    if auto:
        from cloudstory.evaluation.auto_policy import matches_snapshot
        from cloudstory.persistence.repository import digest

        if (auto['cancel_requested'] or not auto['unexpired'] or auto['revision'] != revision
                or digest(auto['policy']) != auto['policy_sha256']
                or not matches_snapshot(auto['request'], auto['policy'])
                or money(rules.get('stop_usd')) != money(auto['policy']['stop_usd'])
                or rules.get('auto_policy_sha256') != auto['policy_sha256']
                or binding.get('auto_policy_sha256') != auto['policy_sha256']
                or rules.get('final_qc_recovery')):
            raise Conflict('Auto-run stopped, expired or policy/grant mismatch')
        if auto['policy'].get('pipeline') == PIPELINE:
            from cloudstory.evaluation.auto_policy import independent_live, live_run_key
            live = auto['request']['mode'] == 'live'
            parallel_owner = live and independent_live(auto['policy'])
            expected_route = 'openrouter' if live else 'mock'
            expected_key = 'autorun:' + live_run_key(auto['policy']) if live else ''
            if (binding.get('route') != expected_route or rules.get('execution_route') != expected_route
                    or rules.get('data_consent') is not live or len(rules['steps']) != auto['policy']['max_ai_calls']
                    or not conn.execute("""SELECT 1 FROM operations o JOIN episodes e ON o.episode_id=e.id
                              WHERE e.id=%s AND e.revision=%s AND e.status=%s
                                AND o.name=%s AND o.outcome='IN_FLIGHT' AND o.provider=%s
                                AND (NOT %s OR e.idempotency_key=%s)
                                AND NOT EXISTS (SELECT 1 FROM artifacts a WHERE a.episode_id=e.id
                                                AND a.revision=e.revision AND a.kind='reader_pdf')""",
                                        (eid, revision, step.upper() + '_IN_FLIGHT', step, 'live' if live else 'mock',
                                         live, expected_key)).fetchone()):
                raise Conflict('V2.2 reader is sealed or has no matching authorized reservation')
            if live and not parallel_owner and not conn.execute(
                    'SELECT 1 FROM live_experiment_slot WHERE id=1 AND episode_id=%s', (eid,)).fetchone():
                raise Conflict('Canary requires its original slot')
        month_cap = _authorized_month_cap(conn, eid, auto, grant)
    route = binding.get('route') if binding else None
    if (not binding or route not in ('mock', 'openrouter')
            or not all(binding.get(k) for k in ('account', 'model', 'route', 'pack_sha', 'policy'))
            or rules.get('steps', {}).get(step) != binding):
        raise Conflict('Grant does not match inputs')
    if route == 'openrouter':
        from cloudstory.evaluation.live_qc import MODEL, PROVIDER
        from cloudstory.providers.live_budget import MODE, POLICY, stop_threshold
        try:
            stop_threshold(rules.get('stop_usd'), rules.get('budget_mode'))
        except ValueError:
            raise Conflict('Invalid live spending policy') from None
        pair = (binding['model'], binding.get('provider'))
        if step.endswith('_qc'):
            valid_route = pair == (MODEL, PROVIDER)
        elif auto and auto['policy'].get('pipeline') == PIPELINE:
            from cloudstory.providers.openrouter import CANARY_PROVIDER, CANARY_WRITER, IMAGE_MODEL
            expected = ((CANARY_WRITER, CANARY_PROVIDER) if step in ('story', 'story_revision')
                        else (IMAGE_MODEL, 'openai'))
            valid_route = pair == expected
        else:
            valid_route = binding.get('provider') == 'openai' and binding['model'] != MODEL
        if (binding.get('budget_mode') != MODE or binding['policy'] != POLICY
                or not valid_route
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
    hold = accepted_anchor_hold(conn, eid, revision) if auto else None
    usage = _account_usage(conn, binding['account'], strict=bool(auto), held_fence=hold and hold['fence'],
                           auto_v2=bool(auto and auto['policy_version'] == 'auto-episode/v2'),
                           parallel_owner=parallel_owner)
    if auto:
        from cloudstory.providers.live_budget import account_reservation
        spent = conn.execute('SELECT coalesce(sum(a.amount),0) AS amount FROM l2_current a JOIN l2_intents i USING(intent_id) WHERE i.episode_id=%s', (eid,)).fetchone()['amount']
        try:
            reserve = min(reserve, account_reservation(spent, rules['stop_usd'], usage['spent'],
                                                      month_cap, unresolved=usage['blocked']))
        except ValueError:
            raise AccountLimit('Auto-run account allowance unavailable') from None
    if (reserve <= 0 or reserve > money(rules.get('call_cap')) or usage['blocked']
            or (route == 'openrouter' and usage['in_flight'])
            or usage['spent'] + reserve > money(rules.get('month_cap'))):
        raise AccountLimit('Unresolved attempt or budget limit')
    return reserve, hold


def claim(url, eid, revision, step, input_sha, reserve, *, binding=None, transaction=None):
    """An existing claim never grants a second send, even with identical inputs."""
    reserve = money(reserve)
    with (connect(url) if transaction is None else nullcontext(transaction)) as conn:
        budget = _lock(conn, eid, revision)
        prior = conn.execute('''SELECT i.intent_id,i.input_sha,c.state FROM l2_intents i
                                JOIN l2_current c USING(intent_id)
                                WHERE i.episode_id=%s AND i.revision=%s AND i.step=%s''',
                             (eid, revision, step)).fetchone()
        if prior and prior['input_sha'] != input_sha:
            raise Conflict('Intent digest changed')
        if prior and prior['state'] != 'UNSENT':
            return {'claimed': False, 'state': prior['state']}
        hold = None
        if binding is None:
            if not conn.execute("SELECT 1 FROM episodes WHERE id=%s AND provider='mock'", (eid,)).fetchone():
                raise Conflict('Missing grant binding')
        else:
            reserve, hold = _check_grant(conn, eid, revision, step, binding, reserve)
            if transaction is not None:
                conn.execute("""UPDATE operations SET reservation_usd=%s
                    WHERE episode_id=%s AND name=%s AND outcome='IN_FLIGHT'""", (reserve, eid, step))
        usage = conn.execute('''SELECT sum(c.amount) AS amount,
                                bool_or(c.state='UNKNOWN' AND c.fence IS DISTINCT FROM %s::uuid) AS blocked
                                FROM l2_current c JOIN l2_intents i USING(intent_id)
                                 WHERE i.episode_id=%s AND ''' + chargeable_attempt('c'),
                             (hold and hold['fence'], eid)).fetchone()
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
        # Serialize settlement (including overruns and UNKNOWN) with new claims.
        conn.execute('SELECT pg_advisory_xact_lock(793247)')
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
    blob_name = {'final_recovery_qc': 'final_qc', 'anchor_recovery_qc': 'anchor_qc',
                  'anchor_azure_qc': 'anchor_qc', 'anchor_target_qc': 'anchor_qc'}.get(step, step)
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
