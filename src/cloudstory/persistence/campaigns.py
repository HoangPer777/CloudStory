"""Campaign persistence and single-send planning ledger; no provider calls here."""
from datetime import date
from uuid import uuid4

from psycopg.types.json import Jsonb

from cloudstory.persistence.control import _account_usage, _account_day_usage, money
from cloudstory.persistence.database import connect
from cloudstory.persistence.repository import Conflict, digest
from cloudstory.providers.embeddings import MODEL as EMBEDDING_MODEL, PROVIDER as EMBEDDING_PROVIDER
from cloudstory.providers.live_budget import MODE, daily_reservation, stop_threshold
from cloudstory.providers.openrouter import TEXT_MODEL
from cloudstory.evaluation.live_qc import MODEL as QC_MODEL, PROVIDER as QC_PROVIDER

ROUTES = {'ideas': (TEXT_MODEL, 'openai'), 'embedding': (EMBEDDING_MODEL, EMBEDDING_PROVIDER),
          'idea_qc': (QC_MODEL, QC_PROVIDER), 'novelty_qc': (QC_MODEL, QC_PROVIDER)}


def campaign_policy(settings, request):
    fields = {'series', 'mode', 'starts_on', 'ends_on', 'confirm_paid', 'data_consent', 'accept_soft_overrun'}
    if (not isinstance(request, dict) or set(request) != fields
            or request['mode'] not in ('mock', 'live')
            or not isinstance(request['series'], str) or not request['series'].strip()
            or len(request['series']) > 100
            or any(type(request[k]) is not bool for k in ('confirm_paid', 'data_consent', 'accept_soft_overrun'))):
        raise Conflict('Invalid campaign request')
    try:
        start, end = (date.fromisoformat(request[k]) for k in ('starts_on', 'ends_on'))
        day_limit = stop_threshold(settings.daily_day_stop_usd, MODE)
        month_limit = stop_threshold(settings.daily_month_stop_usd, MODE)
    except (TypeError, ValueError):
        raise Conflict('Invalid campaign dates or server spending policy') from None
    if end < start:
        raise Conflict('Campaign end precedes start')
    if request['mode'] == 'live' and not all(request[k] for k in ('confirm_paid', 'data_consent', 'accept_soft_overrun')):
        raise Conflict('Explicit campaign paid/data/soft-overrun consent required')
    return {'version': 'daily-auto/v1', 'request_sha': digest(request), 'authorized_by': 'owner',
            'timezone': 'Asia/Ho_Chi_Minh', 'hour': 9, 'minute': 0,
            'ready_target': 30, 'refill_below': 14, 'batch_candidates': 5,
            'initial_batches': 6, 'refill_batches': 2,
            'day_stop_usd': str(day_limit), 'month_stop_usd': str(month_limit),
            'episode_stop_usd': '0.50', 'budget_mode': MODE,
            'models': {action: list(route) for action, route in ROUTES.items()},
            'panels': 5, 'age': 8, 'image_text_mode': 'model_bubbles',
            'recipe': 'qwen-novelty/v1', 'publication': 'NOT_PUBLISHED',
            'auto_retry': False, 'auto_repair': False, 'auto_renew': False}


def checked_campaign(conn, campaign_id, *, active=False):
    row = conn.execute('SELECT * FROM daily_campaigns WHERE id=%s FOR UPDATE', (campaign_id,)).fetchone()
    if not row:
        raise KeyError(str(campaign_id))
    if (digest(row['request']) != row['request_sha'] or digest(row['policy']) != row['policy_sha']
            or row['policy'].get('version') != 'daily-auto/v1'
            or row['policy'].get('request_sha') != row['request_sha']):
        raise Conflict('Campaign policy integrity failure')
    if active and row['state'] != 'ACTIVE':
        raise Conflict('Campaign is not active')
    return row


class Campaigns:
    def __init__(self, url):
        self.url = url

    def create(self, key, request, settings):
        policy = campaign_policy(settings, request)
        if not isinstance(key, str) or not 1 <= len(key) <= 200:
            raise Conflict('Campaign idempotency key required')
        with connect(self.url) as conn:
            row = conn.execute('''INSERT INTO daily_campaigns
                (id,idempotency_key,request,request_sha,policy,policy_sha,series,mode,starts_on,ends_on)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT(idempotency_key) DO NOTHING RETURNING *''',
                (uuid4(), key, Jsonb(request), digest(request), Jsonb(policy), digest(policy),
                 request['series'], request['mode'], request['starts_on'], request['ends_on'])).fetchone()
            if row:
                return row
            row = conn.execute('SELECT * FROM daily_campaigns WHERE idempotency_key=%s', (key,)).fetchone()
            if row['request_sha'] != digest(request) or row['request'] != request:
                raise Conflict('Campaign idempotency key reused with different request')
            return row

    def get(self, campaign_id):
        with connect(self.url) as conn:
            row = checked_campaign(conn, campaign_id)
            row['days'] = conn.execute('SELECT * FROM campaign_days WHERE campaign_id=%s ORDER BY local_day',
                                       (campaign_id,)).fetchall()
            row['warnings'] = conn.execute('SELECT * FROM campaign_events WHERE campaign_id=%s ORDER BY id',
                                           (campaign_id,)).fetchall()
            return row

    def claim_call(self, campaign_id, key, action, business_sha, request, account):
        """Returning claimed=False is NEVER permission to send, even after restart."""
        if action not in ROUTES or not isinstance(request, dict) or not isinstance(account, str) or not account:
            raise Conflict('Invalid planning call binding')
        if (not isinstance(key, str) or not 1 <= len(key) <= 200
                or not isinstance(business_sha, str) or len(business_sha) != 64):
            raise Conflict('Stable planning identity required')
        input_sha = digest(request)
        with connect(self.url) as conn:
            campaign = checked_campaign(conn, campaign_id, active=True)
            prior = conn.execute('''SELECT p.*,c.state,c.fence,c.evidence,c.amount
                FROM campaign_calls p JOIN campaign_current c ON c.call_id=p.id
                WHERE p.campaign_id=%s AND p.call_key=%s''', (campaign_id, key)).fetchone()
            if prior:
                if (prior['business_sha'] != business_sha or prior['input_sha'] != input_sha
                        or prior['request'] != request or prior['account'] != account or prior['action'] != action):
                    raise Conflict('Planning call input changed')
                return {**prior, 'claimed': False}
            # Same serialization boundary as episode production, across all campaigns.
            conn.execute('SELECT pg_advisory_xact_lock(793247)')
            today = conn.execute("SELECT (clock_timestamp() AT TIME ZONE 'Asia/Ho_Chi_Minh')::date AS day").fetchone()['day']
            if not campaign['starts_on'] <= today <= campaign['ends_on']:
                raise Conflict('Campaign outside consent dates')
            usage = _account_usage(conn, account, strict=True)
            if usage['blocked'] or usage['in_flight']:
                raise Conflict('Account has an unresolved or in-flight call')
            try:
                reserve = daily_reservation(_account_day_usage(conn, account, today),
                    campaign['policy']['day_stop_usd'], usage['spent'], campaign['policy']['month_stop_usd'])
            except ValueError:
                raise Conflict('Campaign account/day/month allowance unavailable') from None
            call_id, fence = uuid4(), uuid4()
            model, provider = ROUTES[action]
            conn.execute('''INSERT INTO campaign_calls
                (id,campaign_id,call_key,action,business_sha,input_sha,request,account,model,provider,local_day)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)''',
                (call_id, campaign_id, key, action, business_sha, input_sha, Jsonb(request), account, model, provider, today))
            conn.execute('''INSERT INTO campaign_call_events(call_id,fence,state,amount,evidence)
                VALUES (%s,%s,'CLAIMED',%s,%s)''', (call_id, fence, reserve,
                Jsonb({'input_sha': input_sha, 'policy_sha': campaign['policy_sha'], 'budget_mode': MODE})))
            return {'id': call_id, 'fence': fence, 'claimed': True, 'state': 'CLAIMED', 'amount': reserve}

    def record_result(self, call_id, fence, result):
        """Durably retain raw output BEFORE parsing vector/idea/QC contracts.

        Missing billing evidence quarantines the reservation. A malformed but billed
        output is settled, then rejected by its consumer; it is never sent again.
        """
        evidence = {'content': result.content, 'media_type': result.media_type,
                    'request_id': result.request_id, 'cost': result.cost_usd,
                    'finish_reason': result.finish_reason, 'usage': result.usage}
        try:
            cost = money(result.cost_usd)
            known = isinstance(result.request_id, str) and bool(result.request_id.strip())
        except ValueError:
            cost, known = None, False
        # Invalid numeric metadata is not JSON-safe and must not prevent quarantine.
        if cost is None:
            evidence['cost'] = None
        else:
            evidence['cost'] = str(cost)
        return self._finish(call_id, fence, 'SETTLED' if known else 'UNKNOWN', evidence, cost)

    def record_unknown(self, call_id, fence, error_type):
        return self._finish(call_id, fence, 'UNKNOWN', {'error_type': error_type}, None)

    def _finish(self, call_id, fence, state, evidence, cost):
        with connect(self.url) as conn:
            row = conn.execute('SELECT campaign_id FROM campaign_calls WHERE id=%s', (call_id,)).fetchone()
            if not row:
                raise KeyError(str(call_id))
            # Lock the mutable aggregate, not the append-only ledger (no UPDATE grant).
            checked_campaign(conn, row['campaign_id'])
            current = conn.execute('SELECT * FROM campaign_current WHERE call_id=%s', (call_id,)).fetchone()
            if current['fence'] != fence:
                raise Conflict('Stale planning fence')
            amount = cost if state == 'SETTLED' else current['amount']
            if current['state'] == state and current['evidence'] == evidence and current['amount'] == amount:
                return state
            if current['state'] != 'CLAIMED':
                raise Conflict('Closed planning call; reconciliation required, never resend')
            conn.execute('''INSERT INTO campaign_call_events(call_id,fence,state,amount,evidence)
                VALUES (%s,%s,%s,%s,%s)''', (call_id, fence, state, amount, Jsonb(evidence)))
            return state
