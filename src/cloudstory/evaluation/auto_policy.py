"""Deterministic auto gates. Advisory model output never grants authority itself."""
import hashlib
import json
from decimal import Decimal

from cloudstory.evaluation.live_qc import MODEL, validate_qc
from cloudstory.providers.live_budget import MODE, stop_threshold

VERSION = 'auto-episode/v1'
REFERENCE_SHA = '53706314f591042017037e7848d688f58400ae7a67294c06f3d90de0b7354853'
TERMINAL = {'COMPLETE', 'CANCELLED', 'UNKNOWN', 'BLOCKED_COST', 'BLOCKED_CONFIG', 'BLOCKED_CONTENT'}


def checksum(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(',', ':')).encode()).hexdigest()


def validate_request(request):
    fields = {'theme', 'mode', 'approval_mode', 'confirm_paid', 'data_consent',
              'budget_mode', 'stop_usd', 'accept_soft_overrun'}
    if (set(request) != fields or request['mode'] not in ('mock', 'live')
            or request['approval_mode'] != 'auto' or not isinstance(request['theme'], str)
            or not request['theme'].strip() or len(request['theme']) > 500
            or any(type(request[k]) is not bool for k in ('confirm_paid', 'data_consent', 'accept_soft_overrun'))):
        raise ValueError('Invalid auto-run request')
    stop_threshold(request['stop_usd'], request['budget_mode'])
    if request['mode'] == 'live' and not all(request[k] for k in
                                            ('confirm_paid', 'data_consent', 'accept_soft_overrun')):
        raise ValueError('Explicit paid, data and soft-overrun consent required')


def policy_snapshot(request, context_sha, canon_sha):
    validate_request(request)
    return {'version': VERSION, 'request_sha256': checksum(request), 'context_sha256': context_sha,
            'canon_sha256': canon_sha, 'reference_sha256': REFERENCE_SHA,
            'panels': 5, 'age': 8, 'image_text_mode': 'model_bubbles',
            'budget_mode': MODE, 'stop_usd': str(Decimal(request['stop_usd'])),
            'account_month_stop_usd': '0.50', 'authorized_by': 'owner',
            'publication': 'NOT_PUBLISHED', 'auto_retry': False, 'auto_repair': False}


def gate_evidence(policy, kind, artifacts):
    """Revalidate exact, current QC rather than trusting a stored passed flag."""
    if policy.get('version') != VERSION or policy.get('reference_sha256') != REFERENCE_SHA:
        raise ValueError('Unrecognized auto policy/reference')
    if kind not in ('story', 'reference', 'anchor', 'final'):
        raise ValueError('Invalid auto gate')
    story = artifacts['story']
    panels = story['content']['panels']
    if (checksum(story['content']) != story['sha256'] or len(panels) != 5
            or any(p['sequence'] != n or p['age'] != 8 or p['timeline'] != 'CHILDHOOD'
                   for n, p in enumerate(panels, 1))):
        raise ValueError('Five frozen childhood panels required')
    target = artifacts[kind]
    if checksum(target['content']) != target['sha256']:
        raise ValueError('Artifact content/hash mismatch')
    qc_kind = 'story' if kind == 'reference' else kind
    qc = artifacts[qc_kind + '_qc']
    if checksum(qc['content']) != qc['sha256']:
        raise ValueError('QC content/hash mismatch')
    content = qc['content']
    if (content.get('passed') is not True or content.get('model') != MODEL
            or content.get('target_sha256') != artifacts[qc_kind]['sha256']):
        raise ValueError('Matching passed QC required')
    if kind == 'reference' and target['content']['blob']['sha256'] != REFERENCE_SHA:
        raise ValueError('Reference changed')
    if kind == 'final' and content.get('input_target_sha256') != artifacts['render_manifest']['sha256']:
        raise ValueError('Final QC reviewed a different render manifest')
    if kind == 'final' and target['content'].get('usage', {}).get('cost_unknown') is not False:
        raise ValueError('Known final charges required for auto approval')
    stage = 'story' if qc_kind == 'story' else 'panel' if qc_kind == 'anchor' else 'final'
    expected = None
    if stage != 'story':
        panels = artifacts['story']['content']['panels']
        if stage == 'panel':
            panels = panels[:1]
        expected = {p['sequence']: '\n'.join(line['text'] for line in p['dialogue']) for p in panels}
    _, passed = validate_qc(json.dumps(content['report']), stage, 1 if stage == 'panel' else None,
                            expected_dialogue=expected)
    if not passed:
        raise ValueError('QC does not meet auto gate criteria')
    return {'kind': kind, 'artifact_sha256': target['sha256'], 'qc_sha256': qc['sha256'],
            'qc_step': qc_kind + '_qc', 'policy_version': VERSION}


def next_action(artifacts, approved):
    for kind in ('story', 'anchor', 'panel_02', 'panel_03', 'panel_04', 'panel_05'):
        if kind not in artifacts or kind + '_qc' not in artifacts:
            return 'GENERATE', kind
        if kind == 'story':
            for gate in ('story', 'reference'):
                if gate not in approved:
                    return 'APPROVE', gate
        if kind == 'anchor' and kind not in approved:
            return 'APPROVE', kind
    if 'render_manifest' not in artifacts:
        return 'RENDER', None
    if 'final_qc' not in artifacts or 'final' not in artifacts:
        return 'FINAL_QC', None
    if 'final' not in approved:
        return 'APPROVE', 'final'
    return 'BUNDLE', None
