"""One durable call at a time. Revisions are new, explicitly bounded intents."""
import json
from pathlib import Path

from cloudstory.evaluation.auto_policy import (
    PANELS,
    REFERENCE_SHA,
    TERMINAL,
    V2,
    checked_direction,
    directed_generation_step,
    next_action,
    panel_evidence,
    repair_plan,
)
from cloudstory.evaluation.live_qc import MODEL as QC_MODEL
from cloudstory.evaluation.live_qc import PROVIDER as QC_PROVIDER
from cloudstory.evaluation.live_qc import qc_instruction, validate_qc
from cloudstory.persistence.control import claim, finish, money
from cloudstory.persistence.repository import Conflict, digest
from cloudstory.providers.live_budget import remaining_reservation
from cloudstory.providers.openrouter import (
    CANARY_PROVIDER,
    CANARY_WRITER,
    IMAGE_MODEL,
    OpenRouterClient,
    OpenRouterError,
    ProviderResult,
)
from cloudstory.rendering.storage import Storage, sha256
from cloudstory.story.series_pack import PIPELINE, WRITER_VERSION


def _directed_references(eid, artifacts, direction, sequence, pack, root, reference, store):
    from cloudstory.story.reference_planner import resolve_references
    from cloudstory.story.scene_plan import direct_frame
    scene = artifacts['story']['content']['panels'][sequence-1]
    frame = direct_frame(direction, scene)

    def previous(n):
        kind = PANELS[n-1]
        panel_evidence(artifacts, kind, direction, pack['assets'])
        return store.read(eid, artifacts[kind]['content']['blob'])

    images, roles = resolve_references(frame, pack, root, reference, previous)
    return scene, frame, images, roles


def _export_bundle(eid, repo, settings, store, final, *, verify, hold=None):
    from cloudstory.rendering.exporter import bundle
    manifest = final['content']
    images = [store.read(eid, p['rendered']) for p in manifest['panels']]
    license_text = Path(settings.font_path).with_name('OFL.txt').read_bytes()
    raw = bundle(manifest, images, license_text, final['sha256'])
    if verify:
        verify_auto_bundle(raw, manifest, final['sha256'], accepted_hold=hold)
    blob = store.put(eid, 'bundle', raw)
    return repo.settle(eid, 'bundle', {'bundle': {'blob': blob, 'final_sha256': final['sha256']}},
                       next_status='COMPLETE')


def _reader_step(eid, repo, settings, row, run):
    """No grant lookup, key preflight, provider construction or generation on this path."""
    from zipfile import BadZipFile

    from cloudstory.evaluation.auto_policy import gate_evidence
    from cloudstory.rendering.reader_pdf import read_reader_pdf

    artifacts = {a['kind']: a for a in row['artifacts'] if a['revision'] == row['revision']}
    final = artifacts['final']
    if not any(a['kind'] == 'final' and a['revision'] == row['revision'] and a['source'] == 'manual'
               and a['actor'] == 'owner' and a['sha256'] == final['sha256'] for a in row['approvals']):
        return 'AWAITING_FINAL_APPROVAL'
    try:
        context = repo.context(eid)
        if (context['sha256'] != run['policy']['context_sha256']
                or final['content']['automation']['policy_sha256'] != run['policy_sha256']):
            raise Conflict('Wrong export policy or context')
        gate_evidence(run['policy'], 'final', artifacts, owner_final=True,
                      assets=context['sources']['series']['assets'])
        store = Storage(settings.media_root)
        read_reader_pdf(store, eid, artifacts)
    except (KeyError, TypeError, ValueError, OSError):
        return repo.live_block(eid, 'BLOCKED_CONTENT', 'Reader verification failed')
    if not repo.reserve_live_operation(eid, 'bundle'):
        return repo.get(eid)['status']
    try:
        return _export_bundle(eid, repo, settings, store, final, verify=True)
    except (BadZipFile, KeyError, OSError, TypeError, ValueError):
        repo.quarantine(eid, 'bundle')
        return 'UNKNOWN'


def run_live_attempt(url, store, eid, revision, action, binding, reserve, inputs, generate, *, owner_repo=None):
    """Every paid call (including QC) passes this boundary; replay never authorizes resend."""
    input_sha = digest({'inputs': inputs, 'binding': binding})
    if owner_repo is not None:
        from cloudstory.persistence.control import AccountLimit
        from cloudstory.persistence.database import connect
        # Another episode may take the last available funds after preflight.
        # Reserve both ledgers together, and commit before any network I/O.
        try:
            with connect(url) as conn:
                if not owner_repo.reserve_live_operation(eid, action, reserve, transaction=conn):
                    return 'WAITING', None, None
                attempt = claim(url, eid, revision, action, input_sha, reserve, binding=binding, transaction=conn)
        except AccountLimit:
            return 'BLOCKED_COST', None, None
    else:
        attempt = claim(url, eid, revision, action, input_sha, reserve, binding=binding)
    if not attempt['claimed']:
        if attempt['state'] != 'SETTLED':
            return attempt['state'], None, None
        # A SETTLED receipt can restore a missing projection without a provider call.
        from cloudstory.persistence.database import connect
        with connect(url) as c:
            saved = c.execute('''SELECT a.fence,a.evidence,a.amount,i.intent_id FROM l2_current a JOIN l2_intents i USING(intent_id)
                                 WHERE i.episode_id=%s AND i.revision=%s AND i.step=%s''',
                              (eid, revision, action)).fetchone()
        receipt, checksum = store.attempt_receipt(eid, saved['fence'])
        if (receipt['input_sha'] != input_sha or receipt['intent'] != str(saved['intent_id'])
                or receipt['revision'] != revision or checksum != saved['evidence'].get('receipt_sha')
                or receipt['blob'] != saved['evidence'].get('blob')
                or receipt['request_id'] != saved['evidence'].get('request_id')
                or money(receipt['cost']) != saved['amount']):
            raise Conflict('Stored receipt input mismatch')
        raw = store.read(eid, receipt['blob'])
        content = raw if receipt['media_type'] else raw.decode('utf-8')
        return 'SETTLED', ProviderResult(content, receipt['media_type'], float(receipt['cost']),
                    receipt['request_id'], receipt.get('finish_reason'), usage=receipt.get('usage')), receipt['blob']
    intent, fence = attempt['intent'], attempt['fence']
    try:
        result = generate()
        raw = result.content.encode('utf-8') if isinstance(result.content, str) else result.content
        # Recovery is a distinct paid intent, but the response remains a canonical QC blob.
        blob = store.put(eid, {'final_recovery_qc': 'final_qc', 'anchor_azure_qc': 'anchor_qc',
                               'anchor_target_qc': 'anchor_qc',
                               'anchor_recovery_qc': 'anchor_qc'}.get(action, action), raw)
        try:
            cost = money(result.cost_usd) if result.cost_usd is not None else None
        except (ValueError, ArithmeticError):
            cost = None
        store.receipt(eid, str(fence), {
            'intent': str(intent), 'fence': str(fence), 'revision': revision,
            'input_sha': input_sha, 'blob': blob, 'cost': str(cost) if cost is not None else None,
            'request_id': result.request_id, 'media_type': result.media_type,
            'finish_reason': result.finish_reason, 'usage': result.usage,
        })
        _, receipt_sha = store.attempt_receipt(eid, fence)
        if cost is None or not isinstance(result.request_id, str) or not result.request_id.strip():
            raise ValueError('Missing usage or generation ID')
        finish(url, eid, revision, intent, fence, 'SETTLED',
               {'receipt_sha': receipt_sha, 'request_id': result.request_id, 'blob': blob}, cost)
        return 'SETTLED', result, blob
    except Exception as exc:
        evidence = {'error_type': type(exc).__name__}
        if isinstance(exc, OpenRouterError) and type(exc.status_code) is int and 100 <= exc.status_code <= 599:
            evidence['http_status'] = exc.status_code
        if isinstance(exc, OpenRouterError) and exc.forbidden_reason:
            evidence['forbidden_reason'] = exc.forbidden_reason
        try:
            finish(url, eid, revision, intent, fence, 'UNKNOWN', evidence)
        except Exception:
            # Lost commit acknowledgements must not replace a settlement or authorize resend.
            pass
        return 'UNKNOWN', None, None


def live_pipeline_step(eid, repo, settings, client=None, requested_action=None):
    from cloudstory.rendering.renderer import layout, png_image, render
    from cloudstory.story.context_builder import mode_for
    from cloudstory.story.continuity import reference_order
    from cloudstory.story.prompts import episode_panel_prompt
    from cloudstory.story.story_v2 import copy_text, lettering
    from cloudstory.story.story_writer import read_draft, writer_request
    from cloudstory.story.storyboard import storyboard

    row = repo.get(eid)
    hold = row.get('accepted_anchor_hold')
    if not settings.live_enabled:
        return row['status']
    if row['status'] in ('CANCELLED', 'COMPLETE', 'UNKNOWN') or row['status'].startswith('BLOCKED_'):
        return row['status']
    rules = repo.live_grant(eid, row['revision'])
    if not rules:
        return 'WAITING'  # Grant approval is independent of G1-G4.
    auto = repo.auto_run(eid)
    context = repo.context(eid)
    creative = mode_for(context['snapshot']) is not None
    directed = bool(auto and auto['policy'].get('pipeline') == PIPELINE)
    normalized = directed or bool(auto and auto['policy'].get('pipeline') == '2.1')
    repair = normalized and auto['policy']['auto_repair']
    if auto:
        if creative != (auto['policy_version'] == V2):
            raise Conflict('Auto policy and creative context mismatch')
        if creative and (context['snapshot']['timeline_mode'] != auto['policy']['creative_mode']
                         or any(context['snapshot'][k] != auto['policy'][k]
                                for k in ('writer_vision', 'panel_references'))):
            raise Conflict('Creative options changed since consent')
    artifacts = {a['kind']: a for a in row['artifacts'] if a['revision'] == row['revision']}
    store = Storage(settings.media_root)
    model_bubbles = rules.get('image_text_mode') == 'model_bubbles'
    if directed:
        live = auto['request']['mode'] == 'live'
        if (context['snapshot']['writer'] != WRITER_VERSION or not model_bubbles or 'reader_pdf' in artifacts
                or rules['execution_route'] != ('openrouter' if live else 'mock')
                or rules.get('data_consent') is not live
                or (not live and (client is None or isinstance(client, OpenRouterClient)))
                or (live and (row['provider'] != 'live' or context['sources']['series']['assets']))):
            raise Conflict('Directed runs require the authorized route and locked creative pack')
    if rules.get('source_episode_id'):
        # API mounts media read-only; only the worker copies frozen, checksum-verified base assets.
        try:
            for blob in rules['base_blobs']:
                copied = store.put(eid, blob['name'], store.read(rules['source_episode_id'], blob))
                if copied != blob:
                    raise ValueError('Fork base asset mismatch')
        except Exception:
            return repo.live_block(eid, 'BLOCKED_CONFIG', 'Inherited base asset checksum failure')
    action = None
    if requested_action:
        if requested_action not in ('story', 'anchor', 'panel_02', 'panel_03', 'panel_04', 'panel_05'):
            raise Conflict('Unsupported live generation action')
        if directed:
            action = directed_generation_step(artifacts, requested_action)
            if not action:
                raise Conflict('No authorized directed operation for this scene')
        elif requested_action == 'anchor' and rules.get('anchor_recovery'):
            recovery = rules['anchor_recovery']
            if 'anchor_recovery_qc' in artifacts:
                return row['status']
            if (not normalized or any(artifacts[k]['sha256'] != sha or digest(artifacts[k]['content']) != sha
                                      for k, sha in recovery['hashes'].items())):
                return repo.live_block(eid, 'BLOCKED_CONFIG', 'Recovery inputs changed')
            action = 'anchor_azure_qc' if hold else 'anchor_recovery_qc'
            if recovery.get('action') == 'REVIEW_LABELED_ANCHOR':
                invalid = artifacts.get('anchor_azure_qc_invalid')
                if (not hold or not invalid or invalid['sha256'] != recovery['invalid_report_sha']
                        or digest(invalid['content']) != invalid['sha256']):
                    return repo.live_block(eid, 'BLOCKED_CONFIG', 'Invalid prior QC binding')
                action = 'anchor_target_qc'
        elif requested_action == 'story' and repair and 'story_draft' in artifacts and 'story' not in artifacts:
            action = 'story_revision' if 'story_draft_qc' in artifacts else 'story_qc'
        elif requested_action == 'story' and 'story_revision' in artifacts and 'story_qc' not in artifacts:
            if not repair:
                raise Conflict('Missing revision consent')
            action = 'story_revision_qc'
        elif requested_action not in artifacts:
            action = requested_action
        elif requested_action + '_qc' not in artifacts:
            action = requested_action + '_qc'
        else:
            return row['status']
    else:
        # EpisodeWorkflow only finalizes a manually requested, QC-passed five-image set.
        if row['status'] == 'REVIEW_READY' and 'render_manifest' not in artifacts:
            action = 'render'
        elif 'render_manifest' in artifacts and 'final_qc' not in artifacts:
            action = 'final_recovery_qc' if rules.get('final_qc_recovery') else 'final_qc'
        elif 'final' in artifacts and any(a['kind'] == 'final' and a['revision'] == row['revision']
                and a['sha256'] == artifacts['final']['sha256'] for a in row['approvals']):
            action = 'bundle'
        else:
            return row['status']

    direction, pack = None, None
    if directed:
        pack = context['sources']['series']
        if action != 'story':
            draft_lock = action in ('story_qc', 'story_revision')
            direction = checked_direction(artifacts, auto['policy'], pack['assets'], draft=draft_lock)
            if action == 'story_revision':
                review = artifacts['story_draft_qc']['content']
                if json.loads(store.read(eid, review['blob'])) != review['report']:
                    raise Conflict('Draft review source changed before edit')

    def approved(kind):
        target = artifacts.get(kind)
        return target and any(a['kind'] == kind and a['revision'] == row['revision']
                              and a['sha256'] == target['sha256'] for a in row['approvals'])

    def image_ready(kind):
        if directed and kind in PANELS:
            panel_evidence(artifacts, kind, direction, pack['assets'])
        if auto and ((kind == 'anchor' and rules.get('manual_anchor')) or kind in rules.get('manual_reviews', {})):
            from cloudstory.evaluation.auto_policy import manual_anchor_matches
            return manual_anchor_matches(row, rules, kind)
        return repo.live_qc_passed(row, kind)

    if action not in ('story', 'story_qc', 'story_revision', 'story_revision_qc'):
        if not approved('story') or not approved('reference') or not repo.live_qc_passed(row, 'story'):
            raise Conflict('Current story/reference approvals and live QC required')
        if directed:
            from cloudstory.evaluation.auto_policy import gate_evidence
            gate_evidence(auto['policy'], 'story', artifacts, assets=pack['assets'])
    if action.startswith('panel_') or (directed and requested_action in PANELS[1:]):
        sequence = PANELS.index(requested_action) + 1
        previous = 'anchor' if sequence == 2 else f'panel_{sequence-1:02d}'
        if not approved('anchor') or not image_ready(previous):
            raise Conflict('Anchor approval and prior panel QC required')

    if action in ('render', 'bundle'):
        if not all(image_ready(target) for target in
                   ('anchor', 'panel_02', 'panel_03', 'panel_04', 'panel_05')):
            raise Conflict('Five QC-passed images required')
        if not repo.reserve_live_operation(eid, action):
            return 'WAITING'
        try:
            if action == 'bundle':
                if not image_ready('final') or not approved('final'):
                    raise Conflict('Final QC and exact owner approval required')
                return _export_bundle(eid, repo, settings, store, artifacts['final'], verify=bool(auto), hold=hold)
            outputs, panels = {}, []
            for number, panel in enumerate(artifacts['story']['content']['panels'], 1):
                source_artifact = artifacts['anchor' if number == 1 else f'panel_{number:02d}']['content']
                raw_blob = source_artifact['blob']
                rendered, metadata = render(store.read(eid, raw_blob), lettering(panel), settings.font_path,
                                            creative=creative,
                                            dialogue_in_image=bool(source_artifact.get('dialogue_in_image')))
                blob = store.put(eid, f'render_{number:02d}', rendered)
                outputs[f'render_{number:02d}'] = {'blob': blob, 'raw': raw_blob, **metadata}
                panels.append({'sequence': number, 'raw': raw_blob, 'rendered': blob, 'text': metadata['text'],
                               'font_sha256': metadata['font_sha256'], 'renderer_version': metadata['renderer_version']})
            outputs['render_manifest'] = {'episode_id': str(eid), 'revision': row['revision'], 'provider': row['provider'],
                'story': artifacts['story']['content'], 'story_sha256': artifacts['story']['sha256'],
                'reference': artifacts['reference']['content'], 'context_sha256': context['sha256'],
                'canon_sha256': context['canon_sha256'], 'panels': panels,
                'caption': artifacts['story']['content']['title'] + '\nẢnh tạo bằng AI; chờ owner duyệt.',
                'publication': 'NOT_PUBLISHED'}
            if auto:
                outputs['render_manifest']['automation'] = {
                    'approval_mode': 'auto', 'policy_version': auto['policy_version'],
                    'policy_sha256': auto['policy_sha256'], 'authorized_by': auto['authorized_by'],
                    'execution_route': rules['execution_route']}
                if creative:
                    outputs['render_manifest']['automation']['approval_mode'] = 'auto_until_final'
                    if directed:
                        if len({p['rendered']['sha256'] for p in panels}) != 5:
                            raise ValueError('Duplicate directed panels')
                        outputs['render_manifest']['automation'].update(pipeline=PIPELINE,
                            story_repairs=int('story_revision' in artifacts), image_repairs=int('image_revision' in artifacts))
                        disclosure = 'Ảnh tạo bằng AI; chờ chủ kênh duyệt, chưa đăng.' if live else 'Bản mô phỏng ngoại tuyến, không đăng.'
                        outputs['render_manifest'].update(direction_sha256=artifacts['direction']['sha256'],
                            caption=artifacts['story']['content']['title'] + '\n' + disclosure)
                    if rules.get('manual_anchor'):
                        outputs['render_manifest']['automation']['anchor_approval'] = 'manual'
                        outputs['render_manifest']['automation']['anchor_qc_sha256'] = rules['manual_anchor']['qc_sha256']
                    if rules.get('manual_reviews'):
                        outputs['render_manifest']['automation']['manual_panel_qc'] = {
                            k:v['qc_sha256'] for k,v in rules['manual_reviews'].items()}
                else:
                    outputs['render_manifest']['caption'] = artifacts['story']['content']['title'] + '\nẢnh tạo bằng AI; tự duyệt theo auto-episode/v1; chưa đăng.'
            return repo.settle(eid, action, outputs, next_status='FINAL_QC_PENDING')
        except Exception:
            repo.quarantine(eid, action)
            return 'UNKNOWN'

    binding = rules['steps'].get(action)
    if not binding or binding['context_sha'] != context['sha256']:
        return repo.live_block(eid, 'BLOCKED_CONFIG', 'Grant context/model mismatch')
    try:
        provider = client or OpenRouterClient(live=True)
        provider.verify_fingerprint(binding['account'])
        reference = Path(settings.reference_path).read_bytes()
        if sha256(reference) != binding['pack_sha']:
            raise ValueError('Reference bytes changed')
        if 'reference' in artifacts:
            reference = store.read(eid, artifacts['reference']['content']['blob'])
            if sha256(reference) != binding['pack_sha']:
                raise ValueError('Approved reference checksum mismatch')
    except Exception:
        return repo.live_block(eid, 'BLOCKED_CONFIG', 'Key fingerprint or reference preflight failed')

    qc = action.endswith('_qc')
    target = {'final_recovery_qc': 'final', 'anchor_recovery_qc': 'anchor', 'anchor_azure_qc': 'anchor',
              'anchor_target_qc': 'anchor'}.get(
        action, action[:-3] if qc else action)
    images = []
    checks = None
    correction = None
    if directed and requested_action in PANELS:
        from cloudstory.evaluation.scene_checks import panel_checks
        sequence = PANELS.index(requested_action) + 1
        scene, frame, images, roles = _directed_references(
            eid, artifacts, direction, sequence, pack, settings.canon_root, reference, store)
        checks = panel_checks(scene, frame)
        if action in ('image_revision', 'image_revision_qc'):
            correction = repair_plan(artifacts, requested_action, frame)
            original_review = artifacts[requested_action + '_draft_qc']['content']
            if (not correction or correction != artifacts['image_repair_plan']['content']
                    or digest(correction) != artifacts['image_repair_plan']['sha256']
                    or json.loads(store.read(eid, original_review['blob'])) != original_review['report']):
                raise Conflict('Unverified image repair intent')
            store.read(eid, artifacts[requested_action + '_draft']['content']['blob'])
        else:
            target = requested_action + '_draft'
    if qc:
        if repair and action == 'story_qc':
            target = 'story_draft'
        stage = 'story' if target in ('story', 'story_draft', 'story_revision') else 'final' if target == 'final' else 'panel'
        if stage != 'panel':
            sequence = None
        elif not directed:
            sequence = 1 if target == 'anchor' else int(target[-2:])
        if directed and stage != 'panel':
            from cloudstory.evaluation.scene_checks import FINAL_CHECKS, STORY_CHECKS
            checks = STORY_CHECKS if stage == 'story' else FINAL_CHECKS
        bubble_qc = model_bubbles and stage != 'story'
        instruction = qc_instruction(stage, sequence, model_bubbles=bubble_qc, creative=creative,
                                     normalized=normalized, checks=checks)
        evidence_data = {'story': artifacts[target if stage == 'story' else 'story']['content'], 'context': context['snapshot'],
                         'sources': context['sources'], 'stage': stage, 'sequence': sequence,
                         'image_text_mode': 'model_bubbles' if bubble_qc else 'caption_band'}
        if creative:
            evidence_data['creative_qc'] = True
        if normalized:
            evidence_data['normalized_qc'] = True
        if directed:
            evidence_data['checks'] = checks
            if stage == 'story':
                lineage_key = 'draft_lineage' if target == 'story_draft' else 'story_lineage'
                evidence_data.update(direction=direction, selection=artifacts[lineage_key]['content']['selection'])
        if stage == 'final':
            evidence_data['rendered_manifest'] = artifacts['render_manifest']['content']
            images = [reference] + [store.read(eid, p['rendered']) for p in artifacts['render_manifest']['content']['panels']]
            evidence_data['target_image_indices'] = list(range(1, 6))
            if directed:
                evidence_data.update(direction=direction, reading_order=[
                    {'sequence': p['sequence'], 'age': p['age'], 'speakers': [s['speaker'] for s in lettering(p)]}
                    for p in evidence_data['story']['panels']])
        elif stage == 'panel' and directed:
            from cloudstory.story.art_director import cast_for_shot
            from cloudstory.story.series_pack import visual_lock
            candidate = artifacts[target]['content']
            if (digest(candidate) != artifacts[target]['sha256'] or candidate['reference_roles'] != roles
                    or candidate['storyboard'] != frame or candidate.get('repair') != correction
                    or candidate['direction_sha256'] != artifacts['direction']['sha256']
                    or candidate['story_sha'] != artifacts['story']['sha256']):
                raise Conflict('QC candidate changed')
            images.append(store.read(eid, candidate['blob']))
            evidence_data.update(storyboard=frame, reference_roles=roles, target_image_indices=[len(images)-1],
                                 visual_locks={'cast': cast_for_shot(pack, scene, frame),
                                               'place': visual_lock(pack, 'world', frame['place'])})
        elif stage == 'panel' and creative:
            frame = storyboard(evidence_data['story'])[sequence-1]
            anchors = frame['continuity']['anchors']
            images = [reference]
            for n in anchors:
                prior = 'anchor' if n == 1 else f'panel_{n:02d}'
                images.append(store.read(eid, artifacts[prior]['content']['blob']))
            images.append(store.read(eid, artifacts[target]['content']['blob']))
            evidence_data.update(storyboard=frame, image_order=['master', *anchors, sequence],
                                 target_image_indices=[len(images)-1])
        elif stage == 'panel':
            images = [reference]
            if sequence > 1:
                images.append(store.read(eid, artifacts['anchor']['content']['blob']))
            if sequence > 2:
                images.append(store.read(eid, artifacts[f'panel_{sequence-1:02d}']['content']['blob']))
            images.append(store.read(eid, artifacts[target]['content']['blob']))
            evidence_data['image_order'] = 'reference, anchor(if later scene), prior panel(if scene 3+), current panel'
            evidence_data['target_image_indices'] = [len(images)-1]
        evidence = json.dumps(evidence_data, ensure_ascii=False, default=str)
        inputs = {'system_sha': sha256(instruction.encode()), 'evidence_sha': sha256(evidence.encode()),
                  'image_sha': [sha256(raw) for raw in images]}
        def generate():
            recovery = rules.get('final_qc_recovery') if action == 'final_recovery_qc' else None
            if recovery:
                metadata = provider.key_metadata()
                observed = money(metadata['usage'])
                if (observed != money(recovery['key_usage_before'])
                        or money(recovery['trial_spent_before']) >= money('.50')):
                    raise Conflict('Billing changed since recovery consent; no paid request sent')
                if artifacts['render_manifest']['sha256'] != recovery['render_manifest_sha256']:
                    raise Conflict('Recovery target changed; no paid request sent')
            return provider.review(instruction, evidence, images)
    elif action in ('story', 'story_revision'):
        instruction, prompt = writer_request(context, row['theme'])
        if action == 'story_revision':
            from cloudstory.story.story_editor import prepare_edit
            instruction, prompt, before, targets = prepare_edit(artifacts, instruction, prompt, directed=directed)
        inputs = {'system_sha': sha256(instruction.encode()), 'prompt_sha': sha256(prompt.encode()),
                  'reference_sha': sha256(reference)}
        vision = creative and context['snapshot'].get('writer_vision') is True
        if creative:
            inputs.update(writer_version=context['snapshot']['writer'], writer_vision=vision)
        writer_options = {'reference': reference} if vision else {}
        if directed and live:
            if (binding['model'], binding['provider']) != (CANARY_WRITER, CANARY_PROVIDER):
                return repo.live_block(eid, 'BLOCKED_CONFIG', 'Writer route does not match canary')
            writer_options.update(model=CANARY_WRITER, canary=True)

        def generate():
            return provider.generate_story(instruction, prompt, **writer_options)
    else:
        if not directed:
            sequence = 1 if action == 'anchor' else int(action[-2:])
        story = artifacts['story']['content']
        prompt = episode_panel_prompt(story, sequence, bubbles=model_bubbles, direction=direction, pack=pack,
                                      corrections=correction['conditions'] if correction else ())
        if creative and model_bubbles and not directed:
            scene = story['panels'][sequence-1]
            if not copy_text(scene).strip():
                prompt += '\nSILENT PANEL. No lettering, captions, speech bubbles, signs or copied reference text.'
            else:
                prompt += ('\nNever copy reference text. Place bubbles in script order, from highest to '
                           'lowest, left to right within a row. Never place a reply above the question. '
                           'Point each tail to its named speaker. Speaker IDs are not printed. Order: '
                           + ', '.join(f"{i}: {line['speaker']}" for i,line in enumerate(scene['dialogue'],1)))
        inputs = {'prompt_sha': sha256(prompt.encode()), 'reference_sha': sha256(reference),
                  'story_sha': artifacts['story']['sha256']}
        reference_path = store.root / str(eid) / ('reference-' + binding['pack_sha'])
        anchors = []
        if directed:
            anchors = images[1:]
            inputs.update(direction_sha256=artifacts['direction']['sha256'], storyboard=frame, reference_roles=roles)
            if correction:
                inputs['repair'] = correction
        elif creative:
            frame = storyboard(story)[sequence-1]
            inputs['storyboard'] = frame
            if context['snapshot'].get('panel_references') is True:
                order = reference_order(frame['continuity'])
                for n in order:
                    prior = 'anchor' if n == 1 else f'panel_{n:02d}'
                    if not image_ready(prior):
                        raise Conflict('Continuity reference requires matching QC')
                    anchors.append(store.read(eid, artifacts[prior]['content']['blob']))
                if anchors:
                    prompt += ('\nReference 1 is the master. Remaining images are prior scenes '
                               f'{order} in that order, only for continuity. Do not copy their '
                               'lettering, poses or framing. Follow CURRENT MOMENT and its lettering policy.')
                    inputs.update(prompt_sha=sha256(prompt.encode()), anchor_sha=[sha256(a) for a in anchors])
        def generate():
            if directed:
                return provider.generate_panel(prompt, reference_path, anchors=anchors, directed=True)
            return provider.generate_panel(prompt, reference_path, **({'anchors': anchors} if anchors else {}))

    # Replay of a SETTLED receipt is allowed even after this call crossed the threshold.
    from cloudstory.persistence.database import connect
    with connect(repo.url) as c:
        prior = c.execute('''SELECT a.state,a.amount FROM l2_current a JOIN l2_intents i USING(intent_id)
                             WHERE i.episode_id=%s AND i.revision=%s AND i.step=%s''',
                          (eid, row['revision'], action)).fetchone()
    spending = repo.live_spending(eid, held_fence=hold and hold['fence'])
    if prior:
        reserve = prior['amount']
    else:
        if qc and binding.get('route') == 'openrouter':
            if (binding.get('model'), binding.get('provider')) != (QC_MODEL, QC_PROVIDER):
                return repo.live_block(eid, 'BLOCKED_CONFIG', 'QC_ROUTE_MISMATCH')
            try:
                provider.verify_qc_endpoint()
            except OpenRouterError:
                return repo.live_block(eid, 'BLOCKED_CONFIG', 'QC_ENDPOINT_UNAVAILABLE')
        try:
            reserve = remaining_reservation(spending['spent'], rules['stop_usd'], unresolved=spending['unresolved'])
            if auto:
                from cloudstory.persistence.control import account_usage
                from cloudstory.providers.live_budget import account_reservation
                usage = account_usage(repo.url, binding['account'], strict=True, held_fence=hold and hold['fence'],
                                      auto_v2=auto['policy_version'] == V2)
                reserve = account_reservation(spending['spent'], rules['stop_usd'], usage['spent'],
                                              rules['month_cap'], unresolved=usage['blocked'])
            if action == 'final_recovery_qc':
                reserve = min(reserve, money(rules['call_cap']))
        except ValueError:
            return repo.live_block(eid, 'BLOCKED_COST', 'Threshold reached or unresolved attempt')
    from cloudstory.evaluation.auto_policy import independent_live
    independent = directed and live and independent_live(auto['policy'])
    if not independent and not repo.reserve_live_operation(eid, action, reserve):
        return 'WAITING'
    try:
        state, result, blob = run_live_attempt(repo.url, store, eid, row['revision'], action, binding,
                                             reserve, inputs, generate, owner_repo=repo if independent else None)
    except Conflict:
        repo.quarantine(eid, action)
        return 'UNKNOWN'
    if state == 'WAITING':
        return state
    if state == 'BLOCKED_COST':
        return repo.live_block(eid, state, 'Account allowance unavailable before dispatch')
    if state != 'SETTLED':
        repo.quarantine(eid, action)
        return 'UNKNOWN'

    def project_response():
        if qc:
            if result.finish_reason not in (None, 'stop'):
                raise ValueError('QC truncated or refused')
            expected = None
            if bubble_qc:
                selected = artifacts['story']['content']['panels'] if stage == 'final' else [
                    artifacts['story']['content']['panels'][sequence-1]]
                expected = {p['sequence']: copy_text(p) for p in selected}
            dialogue_issues = []
            report, passed = validate_qc(result.content, stage, sequence, expected_dialogue=expected,
                                         creative=creative, normalized=normalized, dialogue_issues=dialogue_issues,
                                         checks=checks)
            raw_target = artifacts['render_manifest'] if stage == 'final' else artifacts[target]
            qc_content = {'blob': blob, 'report': report, 'passed': passed, 'model': QC_MODEL,
                           'target_sha256': raw_target['sha256'], 'input_sha256': digest(inputs)}
            if directed:
                qc_content.update(direction_sha256=digest(direction), checks_sha256=digest(checks))
            if dialogue_issues:
                qc_content['dialogue_issues'] = dialogue_issues
            if action in ('anchor_recovery_qc', 'anchor_azure_qc', 'anchor_target_qc'):
                qc_content['source_qc_sha256'] = artifacts['anchor_qc']['sha256']
            if action in ('anchor_azure_qc', 'anchor_target_qc'):
                qc_content['retained_source_sha'] = digest(hold)
            if action == 'anchor_target_qc':
                qc_content['invalid_report_sha'] = artifacts['anchor_azure_qc_invalid']['sha256']
            if auto:
                qc_content['execution_route'] = rules['execution_route']
            output_key = {'final_recovery_qc': 'final_qc', 'anchor_azure_qc': 'anchor_recovery_qc',
                          'anchor_target_qc': 'anchor_recovery_qc'}.get(action, action)
            outputs = {output_key: qc_content}
            if target == 'story_draft':
                from cloudstory.evaluation.story_quality import decision
                if not passed and decision(report) in ('REVISE', 'RETHINK'):
                    return {'story_draft_qc': qc_content}, 'STORY_REVISION_PENDING'
                if directed and not passed:
                    return {'story_draft_qc': qc_content}, 'BLOCKED_CONTENT'
                outputs.update(story=raw_target['content'], story_lineage=artifacts['draft_lineage']['content'])
                if directed:
                    outputs['direction'] = direction
            elif action == 'story_revision_qc':
                outputs['story_qc'] = qc_content
            if directed and stage == 'panel':
                if not passed:
                    if action == 'image_revision_qc':
                        return outputs, 'BLOCKED_CONTENT'
                    failed_key = requested_action + '_draft_qc'
                    outputs = {failed_key: qc_content}
                    if 'image_repair_plan' not in artifacts and not dialogue_issues:
                        failed = {'content': qc_content, 'sha256': digest(qc_content)}
                        plan = repair_plan({**artifacts, failed_key: failed}, requested_action, frame)
                        if plan:
                            outputs['image_repair_plan'] = plan
                            return outputs, 'IMAGE_REVISION_PENDING'
                    return outputs, 'BLOCKED_CONTENT'
                # Canonical panel keys only appear together with their passing review.
                outputs.update({requested_action: raw_target['content'], requested_action + '_qc': qc_content})
                return outputs, 'AWAITING_ANCHOR_APPROVAL' if requested_action == 'anchor' else 'PANELS_IN_PROGRESS'
            if stage == 'final':
                manifest = dict(raw_target['content'])
                total = sum(float(op['cost_usd']) for op in repo.get(eid)['operations']) + result.cost_usd
                manifest['usage'] = {'reported_cost_usd': total, 'cost_unknown': False,
                                      'budget_usd': float(row['budget_usd']), 'budget_mode': rules['budget_mode']}
                if hold:
                    manifest['usage'].update(cost_unknown=True, retained_qc_usd=hold['reserved_usd'])
                if action == 'final_recovery_qc':
                    recovery = rules['final_qc_recovery']
                    manifest['usage'].update({'cost_unknown': True,
                        'unresolved_source_generation_id': recovery['generation_id'],
                        'source_http_status': 413, 'owner_accepted_unresolved_source_cost': True,
                        'known_cumulative_trial_cost_usd': str(money(recovery['trial_spent_before']) + money(result.cost_usd))})
                    qc_content['recovery'] = {'generation_id': recovery['generation_id'],
                                              'source_cost_status': 'UNRESOLVED'}
                if directed and passed:
                    from cloudstory.rendering.reader_pdf import reader_pdf
                    pdf = reader_pdf(manifest['panels'], images[1:])
                    reader = {'blob': store.put(eid, 'reader_pdf', pdf), 'pages': 5,
                              'render_sha256': raw_target['sha256']}
                    outputs['reader_pdf'] = manifest['reader_pdf'] = reader
                qc_content['input_target_sha256'] = raw_target['sha256']
                qc_content['target_sha256'] = digest(manifest)
                outputs['final'] = manifest
            next_status = ('BLOCKED_CONTENT' if not passed else 'AWAITING_STORY_APPROVAL' if stage == 'story'
                           else 'AWAITING_FINAL_APPROVAL' if stage == 'final'
                           else 'AWAITING_ANCHOR_APPROVAL' if target == 'anchor' else 'PANELS_IN_PROGRESS')
            return outputs, next_status
        if action in ('story', 'story_revision'):
            from cloudstory.story.story_writer import check_story_finish
            check_story_finish(result.finish_reason)
            if directed:
                from cloudstory.story.story_writer import read_package
                story, selection, plan = read_package(result.content, context)
                if action == 'story_revision':
                    from cloudstory.story.story_editor import verify_package_edit
                    verify_package_edit(before, targets, artifacts, story, selection, plan)
            elif action == 'story_revision' and targets:
                from cloudstory.story.story_editor import verify_revision
                story = verify_revision(before, result.content, targets).to_dict()
                selection = artifacts['draft_lineage']['content']['selection']
            elif normalized:
                from cloudstory.story.story_writer import read_selection
                draft, selection = read_selection(result.content, context['snapshot'])
                story = draft.to_dict()
            else:
                story = read_draft(result.content, context['snapshot']).to_dict()
            if not directed and action == 'story_revision' and story['panels'] == artifacts['story_draft']['content']['panels']:
                raise ValueError('Unchanged scenes do not justify another paid review')
            for panel in story['panels']:
                layout(copy_text(panel), settings.font_path)
            lineage = {'source': blob, 'model': binding['model'], 'context_sha256': context['sha256'], **inputs}
            if normalized:
                lineage['selection'] = selection
            if directed:
                lineage.update(story_sha256=digest(story), direction_sha256=digest(plan))
            if action == 'story_revision':
                lineage.update(original_sha256=artifacts['story_draft']['sha256'], edited_scenes=targets)
                outputs = {'story': story, 'story_revision': story, 'story_lineage': lineage}
            else:
                ref_blob = store.put(eid, 'reference', reference)
                outputs = {'reference': {'blob': ref_blob, 'note': 'Exact reference bytes require owner approval'},
                           'story_draft' if repair else 'story': story,
                           'draft_lineage' if repair else 'story_lineage': lineage}
            if directed:
                outputs['draft_direction' if action == 'story' else 'direction'] = plan
        else:
            image = png_image(result.content)
            if image.width * 3 != image.height * 2 or (directed and image.size != (1024, 1536)):
                raise ValueError('Provider image is not 2:3')
            if directed:
                # PNG metadata and compression may differ even when a provider returns the same drawing.
                previous_kinds = list(PANELS[:sequence-1])
                if correction:
                    previous_kinds.append(requested_action + '_draft')
                pixels = image.tobytes()
                for previous_kind in previous_kinds:
                    prior_blob = artifacts[previous_kind]['content']['blob']
                    if (prior_blob['sha256'] == blob['sha256']
                            or png_image(store.read(eid, prior_blob)).tobytes() == pixels):
                        raise ValueError('Duplicate pixels cannot trigger another image review')
            key = action + '_draft' if directed and action in PANELS else action
            outputs = {key: {'blob': blob, 'panel': sequence, 'model': IMAGE_MODEL, 'provider': row['provider'],
                               'dialogue_in_image': model_bubbles, 'request_id': result.request_id, **inputs}}
        if auto:
            for name, content in outputs.items():
                if creative and name in ('story', 'story_draft', 'story_revision', 'direction', 'draft_direction'):
                    continue  # execution metadata belongs to lineage, not the strict V2 draft
                content['execution_route'] = rules['execution_route']
        return outputs, action.upper() + '_QC_PENDING'

    try:
        outputs, next_status = project_response()
    except Exception as exc:
        # Response/charge are already durable. A bad contract is a content block, not a retry.
        outputs = {action + '_invalid': {'blob': blob, 'error_type': type(exc).__name__}}
        next_status = 'BLOCKED_CONTENT'
    # Projection failure must not be mistaken for malformed provider content or settled twice.
    return repo.settle(eid, action, outputs, result.cost_usd, result.request_id, next_status)


def verify_auto_bundle(raw, manifest, approved_sha, *, accepted_hold=None):
    import io
    import zipfile

    from cloudstory.rendering.renderer import png_image
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        expected = [f'panel_{n:02d}.png' for n in range(1, 6)] + [
            'manifest.json', 'story.json', 'usage.json', 'caption.txt', 'font-OFL.txt']
        if archive.namelist() != expected or archive.testzip() is not None:
            raise ValueError('Invalid auto ZIP contents/CRC')
        if sha256(archive.read('manifest.json')) != approved_sha or json.loads(archive.read('manifest.json')) != manifest:
            raise ValueError('Auto ZIP approval mismatch')
        if (json.loads(archive.read('story.json')) != manifest['story']
                or json.loads(archive.read('usage.json')) != manifest['usage']
                or manifest['publication'] != 'NOT_PUBLISHED'
                or manifest['usage']['cost_unknown'] is not bool(accepted_hold)
                or (accepted_hold and manifest['usage'].get('retained_qc_usd') != accepted_hold['reserved_usd'])):
            raise ValueError('Auto ZIP usage/story/publication mismatch')
        if len(manifest['panels']) != 5:
            raise ValueError('Five auto images required')
        for n, panel in enumerate(manifest['panels'], 1):
            image = archive.read(f'panel_{n:02d}.png')
            if (panel['sequence'] != n or sha256(image) != panel['rendered']['sha256']
                    or panel['rendered']['sha256'] != panel['raw']['sha256']
                    or panel['renderer_version'] != (
                        'silent/v2' if manifest['story'].get('schema_version') == 'may-story/v2'
                        and not panel['text'] else 'image-dialogue/v1')):
                raise ValueError('Auto export changed image bytes/order')
            size = png_image(image).size
            if size[0] * 3 != size[1] * 2:
                raise ValueError('Invalid auto image dimensions')


def auto_pipeline_step(eid, repo, settings, client=None):
    """No HTTP recursion or secondary orchestrator; at most one paid call per phase."""
    from dataclasses import replace

    status = repo.auto_guard(eid)
    if status in TERMINAL:
        return repo.finish_auto_step(eid, status)
    run = repo.auto_run(eid)
    row = repo.get(eid)
    directed = run['policy'].get('pipeline') == PIPELINE
    if directed and row['status'] == 'AWAITING_FINAL_APPROVAL':
        return repo.finish_auto_step(eid, _reader_step(eid, repo, settings, row, run))
    if directed and row['status'] == 'BUNDLE_IN_FLIGHT':
        return 'WAITING'
    reason = 'AUTO_PREFLIGHT_FAILED'
    try:
        context = repo.context(eid)
        if context['sha256'] != run['policy']['context_sha256']:
            reason = 'AUTO_CONTEXT_MISMATCH'
            raise ValueError('Auto context mismatch')
        mock = run['request']['mode'] == 'mock'
        if mock and (client is None or isinstance(client, OpenRouterClient)):
            raise ValueError('A mock run must use an offline provider')
        if directed and (context['snapshot'].get('writer') != WRITER_VERSION
                         or context['canon_sha256'] != run['policy']['canon_sha256']):
            raise ValueError('Invalid directed execution profile')
        if not mock and not settings.live_enabled:
            reason = 'AUTO_LIVE_DISABLED'
            raise ValueError('Live is disabled')
        rules = repo.live_grant(eid, row['revision'])
        if not rules:
            provider = client or OpenRouterClient(live=True)
            if mock:
                fingerprint = sha256(('auto-mock:' + eid).encode())
            elif client is None:
                fingerprint = provider.account_fingerprint
            else:
                fingerprint = settings.openrouter_key_fingerprint
            provider.verify_fingerprint(fingerprint)
            reason = 'AUTO_REFERENCE_MISSING'
            if sha256(Path(settings.reference_path).read_bytes()) != REFERENCE_SHA:
                reason = 'AUTO_REFERENCE_MISMATCH'
                raise ValueError('Auto reference mismatch')
            reason = 'AUTO_KEY_METADATA_FAILED'
            metadata = None if mock else provider.key_metadata()
            if metadata is not None:
                money(metadata.get('usage'))
            if not mock:
                reason = 'QC_ENDPOINT_UNAVAILABLE'
                provider.verify_qc_endpoint()
            reason = 'AUTO_PREFLIGHT_FAILED'
            repo.prepare_auto_grant(eid, fingerprint, mock=mock, key_metadata=metadata)
            repo.auto_stage(eid, 'GRANTED')
            return 'QUEUED'
    except (ValueError, OSError, OpenRouterError) as exc:
        if isinstance(exc, OpenRouterError) and exc.config_code in (
                'AUTO_KEY_MISSING', 'AUTO_KEY_FINGERPRINT_MISSING', 'AUTO_KEY_FINGERPRINT_MISMATCH'):
            reason = exc.config_code
        return repo.finish_auto_step(eid, repo.live_block(eid, 'BLOCKED_CONFIG', reason))
    artifacts = {a['kind']: a for a in row['artifacts'] if a['revision'] == row['revision']}
    approved = {a['kind'] for a in row['approvals'] if a['source'] == 'auto'
                and a['policy_version'] == run['policy_version'] and a['revision'] == row['revision']
                and a['kind'] in artifacts and a['sha256'] == artifacts[a['kind']]['sha256']}
    if run['policy_version'] == V2:
        if rules and rules.get('manual_reviews'):
            from cloudstory.evaluation.auto_policy import manual_anchor_matches
            if not all(manual_anchor_matches(row, rules, k) for k in rules['manual_reviews']):
                return repo.finish_auto_step(eid, repo.live_block(eid, 'BLOCKED_CONTENT', 'Manual panel mismatch'))
        if rules and rules.get('manual_anchor'):
            from cloudstory.evaluation.auto_policy import manual_anchor_matches
            if not manual_anchor_matches(row, rules):
                return repo.finish_auto_step(eid, repo.live_block(eid, 'BLOCKED_CONTENT', 'Manual approval mismatch'))
            approved.add('anchor')
        approved.discard('final')
        if any(a['kind'] == 'final' and a['revision'] == row['revision'] and a['source'] == 'manual'
               and a['actor'] == 'owner' and a['sha256'] == artifacts.get('final', {}).get('sha256')
               for a in row['approvals']):
            approved.add('final')
    phase, target = next_action(artifacts, approved, version=run['policy_version'])
    if rules and rules.get('anchor_recovery') and 'anchor_recovery_qc' not in artifacts:
        labeled = rules['anchor_recovery'].get('action') == 'REVIEW_LABELED_ANCHOR'
        if ((phase, target) != ('APPROVE', 'anchor')
                or {'anchor_recovery_qc_invalid','anchor_target_qc_invalid'} & artifacts.keys()
                or ('anchor_azure_qc_invalid' in artifacts) != labeled):
            return repo.finish_auto_step(eid, repo.live_block(eid, 'BLOCKED_CONTENT', 'Invalid recovery state'))
        phase = 'GENERATE'
    if phase == 'OWNER_REVIEW':
        if run['current_stage'] != phase:
            repo.auto_stage(eid, phase)
        return 'AWAITING_FINAL_APPROVAL'
    if target == 'anchor' and phase == 'GENERATE' and rules and rules.get('anchor_recovery'):
        phase_label = 'ANCHOR_AZURE_QC' if row.get('accepted_anchor_hold') else 'ANCHOR_RECOVERY_QC'
        if rules['anchor_recovery'].get('action') == 'REVIEW_LABELED_ANCHOR':
            phase_label = 'ANCHOR_TARGET_QC'
    elif directed and phase == 'GENERATE':
        action = directed_generation_step(artifacts, target)
        if not action:
            return repo.finish_auto_step(eid, repo.live_block(eid, 'BLOCKED_CONTENT', 'No eligible generation step'))
        phase_label = 'GENERATE:story' if action == 'story' else action.upper()
    elif target == 'story' and phase == 'GENERATE' and run['policy'].get('auto_repair'):
        if 'story_revision' in artifacts:
            phase_label = 'STORY_REVISION_QC'
        elif 'story_draft_qc' in artifacts:
            phase_label = 'STORY_REVISION'
        else:
            phase_label = 'STORY_QC' if 'story_draft' in artifacts else 'GENERATE:story'
    else:
        phase_label = f'{phase}:{target}' if target else phase
    repo.auto_stage(eid, phase_label)
    if phase == 'APPROVE':
        try:
            repo.auto_approve(eid, target, settings.media_root)
        except (ValueError, KeyError, OSError):
            return repo.finish_auto_step(eid, repo.live_block(eid, 'BLOCKED_CONTENT', 'AUTO_GATE_REFUSED'))
        return repo.get(eid)['status']
    if phase == 'RENDER':
        repo.mark_review_ready(eid)
    effective = replace(settings, live_enabled=True) if mock else settings
    try:
        result = live_pipeline_step(eid, repo, effective, client,
                                    requested_action=target if phase == 'GENERATE' else None)
    except (ValueError, KeyError, OSError):
        if not directed:
            raise
        # Never turn an in-flight or unprojected attempt into authorization to send again.
        if repo.get(eid)['status'].endswith('_IN_FLIGHT'):
            return repo.quarantine_auto_run(eid)
        result = repo.live_block(eid, 'BLOCKED_CONTENT', 'Invalid direction, references or QC binding')
    return repo.finish_auto_step(eid, result)
