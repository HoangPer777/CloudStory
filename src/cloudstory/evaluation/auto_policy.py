"""Deterministic auto gates. Advisory model output never grants authority itself."""
import hashlib
import json
from decimal import Decimal
from uuid import UUID

from cloudstory.evaluation.live_qc import LEGACY_MODEL, MODEL, validate_qc
from cloudstory.providers.live_budget import MODE, stop_threshold
from cloudstory.providers.openrouter import CANARY_PROVIDER, CANARY_WRITER
from cloudstory.story.series_pack import PACK, PIPELINE, PLAN_VERSION, WRITER_VERSION

VERSION = 'auto-episode/v1'
V2 = 'auto-episode/v2'
AUTO_MONTH_STOP_USD = '1.00'
PREVIOUS_CANARY_ID = 'may-v22-live-canary-01'
SONNET_CANARY_ID = 'may-v22-live-canary-02-sonnet'
HAIKU_CANARY_ID = 'may-v22-live-canary-03-haiku'
CANARY_ID = 'may-v22-live-canary-04-terra'
# One stopped revision only. Digest covers all five original artifacts, including the QC blob.
STORY_QC_RECOVERY = ('7a754146-0318-44fd-b7df-45db0432ff57', 1,
                     '07d18d09915c82b7f3f87cc5b5747d75eac3cfdcebc8d00592a8454fd07e7d01')
CANARY_WRITERS = {
    SONNET_CANARY_ID: ('anthropic/claude-sonnet-5.6', 'anthropic'),
    HAIKU_CANARY_ID: ('anthropic/claude-haiku-4.5', 'anthropic'),
    CANARY_ID: (CANARY_WRITER, CANARY_PROVIDER),
}
CANARY_MONTH_STOP_USD = '2.00'
CANARY_SERIES = 'may-family-auto-v22-live'
LEGACY_MONTH_STOP_USD = '0.50'
RECOVERY_TARGET = ('0e04c9f9-7931-4a4b-8e48-e9c28222890a', 1)
REFERENCE_SHA = '53706314f591042017037e7848d688f58400ae7a67294c06f3d90de0b7354853'
TERMINAL = {'COMPLETE', 'CANCELLED', 'UNKNOWN', 'BLOCKED_COST', 'BLOCKED_CONFIG', 'BLOCKED_CONTENT'}


def checksum(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(',', ':')).encode()).hexdigest()


def independent_live(profile):
    """Only ordinary owner-directed episodes run without the legacy experiment slot."""
    return (profile.get('pipeline') == PIPELINE and profile.get('live_profile') == 'owner-v2.2'
            and 'canary_id' not in profile)


def live_run_key(profile):
    """Only the current canary or an owner request bound to its original UUID may spend."""
    if profile.get('live_profile') == 'owner-v2.2':
        key = profile.get('live_run_id')
        if not isinstance(key, str) or str(UUID(key, version=4)) != key or 'canary_id' in profile:
            raise ValueError('Expected a canonical V2.2 Live UUID4')
        return key
    if profile.get('canary_id') != CANARY_ID:
        raise ValueError('Historical canary is read-only')
    return CANARY_ID


def validate_request(request, *, historical=False, before_binding=False):
    fields = {'theme', 'mode', 'approval_mode', 'confirm_paid', 'data_consent',
              'budget_mode', 'stop_usd', 'accept_soft_overrun'}
    creative = request.get('approval_mode') == 'auto_until_final'
    if creative:
        if 'pipeline' in request:
            fields.add('pipeline')
            live = request.get('mode') == 'live'
            if live and request.get('live_profile') == 'owner-v2.2':
                fields.add('live_profile')
                if not before_binding:
                    fields.add('live_run_id')
                    live_run_key(request)
                if stop_threshold(request.get('stop_usd'), request.get('budget_mode')) != Decimal('.50'):
                    raise ValueError('V2.2 Live requires the 0.50 USD stop threshold')
            elif live:
                fields.add('canary_id')
                allowed = (*CANARY_WRITERS, PREVIOUS_CANARY_ID) if historical else (CANARY_ID,)
                if (request.get('canary_id') not in allowed or request.get('creative_mode') != 'AUTO'
                        or stop_threshold(request.get('stop_usd'), request.get('budget_mode')) != Decimal('.50')):
                    raise ValueError('Only the authorized single-episode V2.2 canary may run live')
            if (request['pipeline'] != PIPELINE
                    or any(request.get(k) is not True for k in ('auto_repair', 'writer_vision', 'panel_references'))
                    or any(request.get(k) is not live for k in ('confirm_paid', 'data_consent', 'accept_soft_overrun'))):
                raise ValueError('V2.2 execution profile and consent do not match')
        if 'auto_repair' in request:
            fields.add('auto_repair')
            if type(request['auto_repair']) is not bool:
                raise ValueError('Repair consent must be boolean')
        fields.update(('creative_mode', 'writer_vision', 'panel_references'))
        if (request.get('creative_mode') not in ('AUTO','CHILDHOOD','ADULTHOOD','DUAL_TIMELINE')
                or any(type(request.get(k)) is not bool for k in ('writer_vision','panel_references'))):
            raise ValueError('Invalid V2 creative options')
    if (set(request) != fields or request['mode'] not in ('mock', 'live')
            or request['approval_mode'] not in ('auto', 'auto_until_final') or not isinstance(request['theme'], str)
            or not request['theme'].strip() or len(request['theme']) > 500
            or any(type(request[k]) is not bool for k in ('confirm_paid', 'data_consent', 'accept_soft_overrun'))):
        raise ValueError('Invalid auto-run request')
    stop_threshold(request['stop_usd'], request['budget_mode'])
    if request['mode'] == 'live' and not all(request[k] for k in
                                            ('confirm_paid', 'data_consent', 'accept_soft_overrun')):
        raise ValueError('Explicit paid, data and soft-overrun consent required')


def policy_snapshot(request, context_sha, canon_sha):
    # Old snapshots must remain verifiable for retirement, never reusable for a new run.
    validate_request(request, historical=True)
    policy = {'version': VERSION, 'request_sha256': checksum(request), 'context_sha256': context_sha,
            'canon_sha256': canon_sha, 'reference_sha256': REFERENCE_SHA,
            'panels': 5, 'age': 8, 'image_text_mode': 'model_bubbles',
            'budget_mode': MODE, 'stop_usd': str(Decimal(request['stop_usd'])),
            'account_month_stop_usd': AUTO_MONTH_STOP_USD, 'authorized_by': 'owner',
            'publication': 'NOT_PUBLISHED', 'auto_retry': False, 'auto_repair': False}
    if request['approval_mode'] == 'auto_until_final':
        del policy['age']
        policy.update(version=V2, final_approval='owner', creative_mode=request['creative_mode'],
                      writer_vision=request['writer_vision'], panel_references=request['panel_references'])
        # Existing V2 requests lack this field; reconstruct their original policy byte-for-byte.
        if request.get('pipeline') == PIPELINE:
            policy.update(pipeline=PIPELINE, series_pack=PACK, direction=PLAN_VERSION, auto_repair=True,
                          max_story_repairs=1, max_image_repairs=1, max_ai_calls=17,
                          max_additional_references=3, reader='five-png-pdf/v1')
            if request.get('live_profile') == 'owner-v2.2':
                policy.update(live_profile=request['live_profile'], live_run_id=live_run_key(request),
                              account_month_stop_usd=CANARY_MONTH_STOP_USD,
                              writer_model=CANARY_WRITER, writer_provider=CANARY_PROVIDER)
            elif request['mode'] == 'live':
                policy.update(canary_id=request['canary_id'], account_month_stop_usd=CANARY_MONTH_STOP_USD)
                if request['canary_id'] in CANARY_WRITERS:
                    model, provider = CANARY_WRITERS[request['canary_id']]
                    policy.update(writer_model=model, writer_provider=provider)
        elif 'auto_repair' in request:
            policy.update(pipeline='2.1', auto_repair=request['auto_repair'])
    return policy


def matches_snapshot(request, policy):
    """Accept only the two complete consent snapshots, not an arbitrary stored cap."""
    expected = policy_snapshot(request, policy['context_sha256'], policy['canon_sha256'])
    return policy == expected or (request.get('pipeline') != PIPELINE
                                  and policy == {**expected, 'account_month_stop_usd': LEGACY_MONTH_STOP_USD})


def recovery_budget_proposal(eid, revision, policy):
    """A proposal alone never authorizes a paid action."""
    if ((str(eid), revision) != RECOVERY_TARGET or policy.get('version') != V2
            or policy.get('pipeline') != '2.1' or policy.get('account_month_stop_usd') != LEGACY_MONTH_STOP_USD):
        return None
    return {'episode_id': str(eid), 'revision': revision, 'policy_sha256': checksum(policy),
            'stop_usd': policy['stop_usd'], 'month_cap': AUTO_MONTH_STOP_USD}


PANELS = ('anchor', 'panel_02', 'panel_03', 'panel_04', 'panel_05')


def _verified(artifacts, kind):
    item = artifacts[kind]
    if checksum(item['content']) != item['sha256']:
        raise ValueError('Changed artifact: ' + kind)
    return item


def checked_direction(artifacts, policy, assets, *, draft=False):
    """Bind one sidecar to one story, writer selection and frozen creative context."""
    from cloudstory.story.scene_plan import validate_direction
    from cloudstory.story.story_v2 import parse_story

    story = _verified(artifacts, 'story_draft' if draft else 'story')
    plan = _verified(artifacts, 'draft_direction' if draft else 'direction')
    lineage = _verified(artifacts, 'draft_lineage' if draft else 'story_lineage')['content']
    if (policy.get('pipeline') != PIPELINE or policy.get('direction') != PLAN_VERSION
            or lineage.get('context_sha256') != policy['context_sha256']
            or lineage.get('writer_version') != WRITER_VERSION
            or lineage.get('story_sha256') != story['sha256']
            or lineage.get('direction_sha256') != plan['sha256']):
        raise ValueError('Missing or mismatched story/direction lock')
    parse_story(story['content'], policy['creative_mode'])
    return validate_direction(plan['content'], story['content'], assets)


def repair_plan(artifacts, kind, frame):
    """Derive a repair only from the original, correctly scoped, failed review."""
    from cloudstory.story.story_v2 import copy_text

    from .scene_checks import panel_checks, repair_conditions

    n = PANELS.index(kind) + 1
    panel = artifacts['story']['content']['panels'][n-1]
    original = _verified(artifacts, kind + '_draft')
    failed = _verified(artifacts, kind + '_draft_qc')
    qc = failed['content']
    checks = panel_checks(panel, frame)
    if (original['content']['panel'] != n or original['content']['story_sha'] != artifacts['story']['sha256']
            or original['content']['direction_sha256'] != artifacts['direction']['sha256']
            or qc['target_sha256'] != original['sha256'] or qc['model'] != MODEL
            or qc['direction_sha256'] != artifacts['direction']['sha256']
            or qc['checks_sha256'] != checksum(checks) or qc['passed'] is not False):
        raise ValueError('Wrong image revision source')
    issues = []
    report, passed = validate_qc(json.dumps(qc['report']), 'panel', n, expected_dialogue={n: copy_text(panel)},
                                 creative=True, normalized=True, dialogue_issues=issues, checks=checks)
    conditions = repair_conditions(report, checks)
    if passed or issues or not conditions:
        return None
    return {'kind': kind, 'sequence': n, 'original_sha256': original['sha256'],
            'qc_sha256': failed['sha256'], 'conditions': conditions}


def silent_review(artifacts, kind):
    """Only an otherwise passing, silent original image with a spurious transcription."""
    from cloudstory.story.story_v2 import copy_text
    from .scene_checks import panel_checks
    n = PANELS.index(kind) + 1
    panel = _verified(artifacts, 'story')['content']['panels'][n-1]
    draft = _verified(artifacts, kind + '_draft')
    source = _verified(artifacts, kind + '_draft_qc')
    qc = source['content']
    report = qc['report']
    if (copy_text(panel) or panel.get('in_scene_text') or draft['content'].get('repair')
            or qc['passed'] is not False or qc['target_sha256'] != draft['sha256']
            or qc['execution_route'] != 'openrouter' or draft['content']['execution_route'] != 'openrouter'
            or qc.get('dialogue_issues') != [{'sequence': n, 'code': 'DIALOGUE_TEXT_MISMATCH'}]
            or report['targets'] or any(o['result'] != 'PASS' for o in report['observations'])):
        raise ValueError('Not an isolated silent-panel transcription error')
    checks = panel_checks(panel, draft['content']['storyboard'])
    observed = report['transcriptions'][0]['text']
    # Validate all other checks without editing the provider's report.
    _, passed = validate_qc(json.dumps(report), 'panel', n, expected_dialogue={n: observed},
                            creative=True, normalized=True, checks=checks)
    if not passed or not observed.strip():
        raise ValueError('Unsafe or empty transcription')
    return dict(actor='owner', action='CONFIRM_NO_TEXT', sequence=n,
                image_sha256=draft['sha256'], qc_sha256=source['sha256'])


def panel_evidence(artifacts, kind, direction, assets):
    """Validate accepted pixels, the particular references they used and the QC of those pixels."""
    from cloudstory.story.scene_plan import direct_frame
    from cloudstory.story.story_v2 import copy_text

    from .scene_checks import panel_checks

    n = PANELS.index(kind) + 1
    panel = artifacts['story']['content']['panels'][n-1]
    frame = direct_frame(direction, panel)
    target = _verified(artifacts, kind)
    image = target['content']
    qc = _verified(artifacts, kind + '_qc')['content']
    plan_sha = artifacts['direction']['sha256']
    checks = panel_checks(panel, frame)
    if (image.get('panel') != n or image.get('story_sha') != artifacts['story']['sha256']
            or image.get('reference_sha') != REFERENCE_SHA or image.get('direction_sha256') != plan_sha
            or image.get('storyboard') != frame or image.get('dialogue_in_image') is not True
            or qc.get('direction_sha256') != plan_sha or qc.get('checks_sha256') != checksum(checks)
            or qc.get('target_sha256') != target['sha256'] or qc.get('passed') is not True
            or qc.get('model') != MODEL):
        raise ValueError('Unbound or failed image QC')
    roles = []
    for ref in frame['references']:
        ident = ref['id']
        if ident == 'MASTER':
            sha = REFERENCE_SHA
        elif ident.startswith('P'):
            prior = _verified(artifacts, PANELS[int(ident[1:])-1])
            sha = prior['content']['blob']['sha256']
        else:
            sha = assets[ident]['sha256']
        roles.append({**ref, 'sha256': sha})
    if roles != image.get('reference_roles'):
        raise ValueError('Reference provenance mismatch')
    step = kind
    if image.get('repair'):
        step = 'image_revision'
        repair = repair_plan(artifacts, kind, frame)
        if (not repair or image['repair'] != repair or _verified(artifacts, 'image_repair_plan')['content'] != repair
                or target['sha256'] != _verified(artifacts, step)['sha256']
                or qc != _verified(artifacts, step + '_qc')['content']):
            raise ValueError('Mismatched image repair')
    elif target['sha256'] != _verified(artifacts, kind + '_draft')['sha256']:
        raise ValueError('Unexpected substitution of image')
    if image['blob']['name'] != step or qc['blob']['name'] != step + '_qc':
        raise ValueError('Wrong image or review operation')
    if 'silent_review' in qc:
        review = silent_review(artifacts, kind)
        if qc != dict(artifacts[kind + '_draft_qc']['content'], passed=True, silent_review=review):
            raise ValueError('Changed owner review or original report')
        return step + '_qc'
    _, passed = validate_qc(json.dumps(qc['report']), 'panel', n, expected_dialogue={n: copy_text(panel)},
                            creative=True, normalized=True, checks=checks)
    if not passed:
        raise ValueError('Panel review does not meet directed gate')
    return step + '_qc'


def reader_evidence(artifacts):
    """A PDF is readable only for the exact five-page, QC-passed render."""
    from cloudstory.story.story_v2 import copy_text

    from .scene_checks import FINAL_CHECKS

    reader = _verified(artifacts, 'reader_pdf')['content']
    final = _verified(artifacts, 'final')
    qc = _verified(artifacts, 'final_qc')['content']
    render = _verified(artifacts, 'render_manifest')
    manifest = final['content']
    route = {'pipeline_mock': 'mock', 'live': 'openrouter'}.get(manifest['provider'])
    story = _verified(artifacts, 'story')
    direction = _verified(artifacts, 'direction')
    if (qc['passed'] is not True or qc['target_sha256'] != final['sha256']
            or qc['checks_sha256'] != checksum(FINAL_CHECKS) or qc['model'] != MODEL
            or qc['blob']['name'] != 'final_qc' or not route or qc['execution_route'] != route
            or qc['input_target_sha256'] != render['sha256'] or reader['render_sha256'] != render['sha256']
            or reader['blob']['name'] != 'reader_pdf' or reader['pages'] != 5
            or manifest != {**render['content'], 'reader_pdf': reader, 'usage': manifest['usage']}
            or manifest['automation']['pipeline'] != PIPELINE
            or manifest['automation']['policy_version'] != V2
            or manifest['automation']['approval_mode'] != 'auto_until_final'
            or manifest['automation']['execution_route'] != route
            or any(_verified(artifacts, key)['content']['execution_route'] != route
                   for key in ('story_lineage', 'story_qc', *PANELS, *(k + '_qc' for k in PANELS)))
            or manifest['publication'] != 'NOT_PUBLISHED' or manifest['usage']['cost_unknown'] is not False
            or manifest['story_sha256'] != story['sha256'] or manifest['story'] != story['content']
            or manifest['direction_sha256'] != direction['sha256'] or qc['direction_sha256'] != direction['sha256']
            or len(manifest['panels']) != 5 or len({p['rendered']['sha256'] for p in manifest['panels']}) != 5):
        raise ValueError('Reader manifest mismatch')
    for n, (panel, kind) in enumerate(zip(manifest['panels'], PANELS), 1):
        if (panel['sequence'] != n or panel['raw'] != _verified(artifacts, kind)['content']['blob']
                or panel['rendered'] != _verified(artifacts, f'render_{n:02d}')['content']['blob']
                or panel['raw']['sha256'] != panel['rendered']['sha256']):
            raise ValueError('Wrong page in reading copy')
    expected = {p['sequence']: copy_text(p) for p in story['content']['panels']}
    _, passed = validate_qc(json.dumps(qc['report']), 'final', creative=True, normalized=True,
                            expected_dialogue=expected, checks=FINAL_CHECKS)
    if not passed:
        raise ValueError('Reading copy did not pass the final quality gate')
    return reader['blob']


def gate_evidence(policy, kind, artifacts, *, owner_final=False, accepted_hold=None, owner_anchor=False,
                  manual_review=False, assets=None):
    """Revalidate exact, current QC rather than trusting a stored passed flag."""
    creative = policy.get('version') == V2
    if policy.get('version') not in (VERSION, V2) or policy.get('reference_sha256') != REFERENCE_SHA:
        raise ValueError('Unrecognized auto policy/reference')
    if owner_final != (creative and kind == 'final'):
        raise ValueError('V2 final approval belongs exclusively to the owner')
    if owner_anchor and (not creative or kind != 'anchor' or policy.get('pipeline') != '2.1'
                         or 'panel_02' in artifacts or 'anchor_target_qc_invalid' in artifacts
                         or 'anchor_recovery_qc_invalid' in artifacts
                         or ('anchor_azure_qc_invalid' in artifacts and 'anchor_recovery_qc' not in artifacts)):
        raise ValueError('Manual review requires the current V2.1 anchor report')
    manual = owner_anchor or manual_review
    if manual_review:
        if (not creative or policy.get('pipeline') != '2.1' or kind not in (*PANELS, 'final')
                or (kind in PANELS and (any(k in artifacts for k in PANELS[PANELS.index(kind)+1:])
                                       or 'render_manifest' in artifacts))):
            raise ValueError('Only the latest V2.1 image or final set can be reviewed')
    elif kind not in ('story', 'reference', 'anchor', 'final'):
        raise ValueError('Invalid auto gate')
    story = artifacts['story']
    if creative:
        from cloudstory.story.story_v2 import parse_story
        parse_story(story['content'], policy['creative_mode'])
    elif story['content'].get('schema_version', 'may-story/v1') != 'may-story/v1':
        raise ValueError('Existing auto consent cannot approve a creative V2 story')
    panels = story['content']['panels']
    if (checksum(story['content']) != story['sha256'] or len(panels) != 5
            or (not creative and any(p['sequence'] != n or p['age'] != 8 or p['timeline'] != 'CHILDHOOD'
                   for n, p in enumerate(panels, 1)))):
        raise ValueError('Five frozen childhood panels required')
    target = artifacts[kind]
    if checksum(target['content']) != target['sha256']:
        raise ValueError('Artifact content/hash mismatch')
    qc_kind = 'story' if kind == 'reference' else kind
    step = qc_kind + '_qc'
    if qc_kind == 'anchor' and 'anchor_recovery_qc' in artifacts:
        original = artifacts['anchor_qc']
        if (not creative or policy.get('pipeline') != '2.1'
                or original['content']['passed'] is not False
                or original['content']['target_sha256'] != target['sha256']
                or checksum(original['content']) != original['sha256']
                or artifacts['anchor_recovery_qc']['content'].get('source_qc_sha256') != original['sha256']):
            raise ValueError('Invalid anchor recovery provenance')
        step = 'anchor_recovery_qc'
    qc = artifacts[step]
    if checksum(qc['content']) != qc['sha256']:
        raise ValueError('QC content/hash mismatch')
    content = qc['content']
    if (content.get('passed') is not (not manual)
            or (content.get('model') != MODEL and not (manual and content.get('model') == LEGACY_MODEL))
            or content.get('target_sha256') != artifacts[qc_kind]['sha256']):
        raise ValueError('Matching passed QC required')
    if kind == 'reference' and target['content']['blob']['sha256'] != REFERENCE_SHA:
        raise ValueError('Reference changed')
    if kind == 'final' and content.get('input_target_sha256') != artifacts['render_manifest']['sha256']:
        raise ValueError('Final QC reviewed a different render manifest')
    if kind == 'final':
        usage = target['content'].get('usage', {})
        if accepted_hold:
            if (not owner_final or usage.get('cost_unknown') is not True or
                    usage.get('retained_qc_usd') != accepted_hold['reserved_usd']):
                raise ValueError('Owner review requires the retained QC amount')
        elif usage.get('cost_unknown') is not False:
            raise ValueError('Known final charges required for auto approval')
    if kind == 'anchor' and accepted_hold:
        if step != 'anchor_recovery_qc' or content.get('retained_source_sha') != checksum(accepted_hold):
            raise ValueError('Expected independent Azure QC receipt')
        step = 'anchor_azure_qc'
        if 'anchor_azure_qc_invalid' in artifacts:
            invalid = artifacts['anchor_azure_qc_invalid']
            if (checksum(invalid['content']) != invalid['sha256']
                    or content.get('invalid_report_sha') != invalid['sha256']):
                raise ValueError('Wrong invalid QC source')
            step = 'anchor_target_qc'
    stage = 'story' if qc_kind == 'story' else 'panel' if qc_kind in PANELS else 'final'
    sequence = PANELS.index(qc_kind)+1 if stage == 'panel' else None
    expected = None
    if stage != 'story':
        panels = artifacts['story']['content']['panels']
        if stage == 'panel':
            panels = [panels[sequence-1]]
        from cloudstory.story.story_v2 import copy_text
        expected = {p['sequence']: copy_text(p) for p in panels}
    checks = None
    directed = policy.get('pipeline') == PIPELINE
    if directed:
        from cloudstory.story.scene_plan import direct_frame

        from .scene_checks import FINAL_CHECKS, STORY_CHECKS, panel_checks

        direction = checked_direction(artifacts, policy, assets or {})
        writer = CANARY_WRITERS.get(policy.get('canary_id'))
        if policy.get('live_profile') == 'owner-v2.2':
            live_run_key(policy)
            writer = (CANARY_WRITER, CANARY_PROVIDER)
        route = 'openrouter' if writer or policy.get('canary_id') == PREVIOUS_CANARY_ID else 'mock'
        if writer and _verified(artifacts, 'story_lineage')['content'].get('model') != writer[0]:
            raise ValueError('Writer provenance does not match the authorized canary')
        if content.get('execution_route') != route:
            raise ValueError('QC execution route does not match the authorized profile')
        checks = STORY_CHECKS if stage == 'story' else FINAL_CHECKS
        if stage == 'panel':
            step = panel_evidence(artifacts, kind, direction, assets or {})
            checks = panel_checks(panels[0], direct_frame(direction, panels[0]))
        if stage == 'final':
            manifest = target['content']
            if (manifest['automation']['policy_sha256'] != checksum(policy)
                    or manifest['context_sha256'] != policy['context_sha256']
                    or manifest['canon_sha256'] != policy['canon_sha256']
                    or manifest['reference'] != _verified(artifacts, 'reference')['content']
                    or manifest['reference']['blob']['sha256'] != REFERENCE_SHA):
                raise ValueError('Reader inputs do not match the authorized episode')
            gate_evidence(policy, 'story', artifacts, assets=assets)
            reader_evidence(artifacts)
            for panel_kind in PANELS:
                panel_evidence(artifacts, panel_kind, direction, assets or {})
        if (content.get('direction_sha256') != artifacts['direction']['sha256']
                or content.get('checks_sha256') != checksum(checks)):
            raise ValueError('QC has not reviewed the approved direction and checks')
    if directed and stage in ('panel', 'final'):
        passed = True  # panel_evidence / reader_evidence already revalidated the exact report and transcription.
    else:
        _, passed = validate_qc(json.dumps(content['report']), stage, sequence, expected_dialogue=expected,
                                creative=creative, normalized=directed or policy.get('pipeline') == '2.1', checks=checks)
    if manual:
        report = content['report']
        if passed or report['hard_fail'] or report['uncertain'] or report['defects']:
            raise ValueError('Not eligible for owner review')
        if stage == 'panel' and (target['content'].get('panel') != sequence or target['content'].get('story_sha') != story['sha256']
                or target['content'].get('reference_sha') != REFERENCE_SHA
                or not target['content'].get('dialogue_in_image')):
            raise ValueError('Anchor does not match approved story and reference')
    elif not passed:
        raise ValueError('QC does not meet auto gate criteria')
    if qc_kind == 'story' and 'story_revision' in artifacts:
        if (not policy.get('auto_repair') or artifacts['story_revision']['sha256'] != story['sha256']
                or content['blob']['name'] != 'story_revision_qc'):
            raise ValueError('Unexpected revision provenance')
        step = 'story_revision_qc'
    result = {'kind': kind, 'artifact_sha256': target['sha256'], 'qc_sha256': qc['sha256'],
              'qc_step': step, 'policy_version': policy['version']}
    if directed:
        result['direction_sha256'] = artifacts['direction']['sha256']
    return result


def manual_anchor_matches(row, rules, kind='anchor'):
    """A manual approval authorizes use of one asset; it never changes the QC outcome."""
    decision = (rules.get('manual_anchor') if kind == 'anchor' else rules.get('manual_reviews', {}).get(kind))
    if not decision or row.get('policy_version') != V2 or row['revision'] != decision.get('revision'):
        return False
    artifacts = {a['kind']: a for a in row['artifacts'] if a['revision'] == row['revision']}
    anchor = artifacts.get(kind)
    qc = artifacts.get(kind + '_qc')
    if kind == 'anchor':
        qc = artifacts.get('anchor_recovery_qc', qc)
    return bool(anchor and qc and decision.get('kind') == kind
                and decision.get('action') == ('OWNER_APPROVED_ANCHOR' if kind == 'anchor' else 'OWNER_REVIEWED_IMAGE')
                and decision.get('policy_sha256') == rules.get('auto_policy_sha256')
                and anchor['sha256'] == decision.get('artifact_sha256') == checksum(anchor['content'])
                and qc['sha256'] == decision.get('qc_sha256') == checksum(qc['content'])
                and qc['content']['target_sha256'] == anchor['sha256']
                and any(a['kind'] == kind and a['revision'] == row['revision']
                        and a['source'] == 'manual' and a['actor'] == 'owner'
                        and a['sha256'] == anchor['sha256'] for a in row['approvals']))


def next_action(artifacts, approved, *, version=VERSION):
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
        if version == V2:
            return 'OWNER_REVIEW', None
        return 'APPROVE', 'final'
    return 'BUNDLE', None


def directed_generation_step(artifacts, kind):
    """Resolve one V2.2 intent. A repair slot exists only after the relevant failed QC."""
    if kind == 'story':
        if 'story_revision' in artifacts:
            return 'story_revision_qc' if 'story_qc' not in artifacts else None
        if 'story' in artifacts:
            return None
        if 'story_draft' not in artifacts:
            return 'story'
        return 'story_revision' if 'story_draft_qc' in artifacts else 'story_qc'
    if kind not in PANELS or kind in artifacts:
        return None
    if kind + '_draft' not in artifacts:
        return kind
    if kind + '_draft_qc' not in artifacts:
        return kind + '_qc'
    plan = artifacts.get('image_repair_plan')
    if not plan or plan['content']['kind'] != kind or 'image_revision_qc' in artifacts:
        return None
    return 'image_revision_qc' if 'image_revision' in artifacts else 'image_revision'
