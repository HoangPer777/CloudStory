"""One episode, one durable call at a time. No retries, repair, batch buys or publication."""
import json
from pathlib import Path

from cloudstory.persistence.control import claim, finish, money
from cloudstory.persistence.repository import Conflict, digest
from cloudstory.providers.live_budget import remaining_reservation
from cloudstory.providers.openrouter import OpenRouterClient, OpenRouterError, ProviderResult, TEXT_MODEL, IMAGE_MODEL
from cloudstory.rendering.storage import Storage, sha256
from cloudstory.evaluation.live_qc import MODEL as QC_MODEL, qc_instruction, validate_qc


def run_live_attempt(url, store, eid, revision, action, binding, reserve, inputs, generate):
    """Every paid call (including QC) passes this boundary; replay never authorizes resend."""
    input_sha = digest({'inputs': inputs, 'binding': binding})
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
        blob = store.put(eid, 'final_qc' if action == 'final_recovery_qc' else action, raw)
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
        try:
            finish(url, eid, revision, intent, fence, 'UNKNOWN', evidence)
        except Exception:
            # Lost commit acknowledgements must not replace a settlement or authorize resend.
            pass
        return 'UNKNOWN', None, None


def live_pipeline_step(eid, repo, settings, client=None, requested_action=None):
    from cloudstory.story.contracts import decode_story_response
    from cloudstory.story.prompts import STORY_SYSTEM_PROMPT, build_story_user_prompt, build_panel_image_prompt
    from cloudstory.rendering.renderer import render, layout, png_image
    from cloudstory.rendering.exporter import bundle

    row = repo.get(eid)
    if not settings.live_enabled:
        return row['status']
    if row['status'] in ('CANCELLED', 'COMPLETE', 'UNKNOWN') or row['status'].startswith('BLOCKED_'):
        return row['status']
    rules = repo.live_grant(eid, row['revision'])
    if not rules:
        return 'WAITING'  # Grant approval is independent of G1-G4.
    auto = repo.auto_run(eid)
    context = repo.context(eid)
    artifacts = {a['kind']: a for a in row['artifacts'] if a['revision'] == row['revision']}
    store = Storage(settings.media_root)
    model_bubbles = rules.get('image_text_mode') == 'model_bubbles'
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
        if requested_action not in artifacts:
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

    def approved(kind):
        target = artifacts.get(kind)
        return target and any(a['kind'] == kind and a['revision'] == row['revision']
                              and a['sha256'] == target['sha256'] for a in row['approvals'])

    if action not in ('story', 'story_qc'):
        if not approved('story') or not approved('reference') or not repo.live_qc_passed(row, 'story'):
            raise Conflict('Current story/reference approvals and live QC required')
    if action.startswith('panel_'):
        sequence = int(action[6:8])
        previous = 'anchor' if sequence == 2 else f'panel_{sequence-1:02d}'
        if not approved('anchor') or not repo.live_qc_passed(row, previous):
            raise Conflict('Anchor approval and prior panel QC required')

    if action in ('render', 'bundle'):
        if not all(repo.live_qc_passed(row, target) for target in
                   ('anchor', 'panel_02', 'panel_03', 'panel_04', 'panel_05')):
            raise Conflict('Five QC-passed images required')
        if not repo.reserve_live_operation(eid, action):
            return 'WAITING'
        try:
            if action == 'bundle':
                if not repo.live_qc_passed(row, 'final') or not approved('final'):
                    raise Conflict('Final QC and exact owner approval required')
                manifest = artifacts['final']['content']
                images = [store.read(eid, p['rendered']) for p in manifest['panels']]
                license_text = Path(settings.font_path).with_name('OFL.txt').read_bytes()
                raw = bundle(manifest, images, license_text, artifacts['final']['sha256'])
                if auto:
                    verify_auto_bundle(raw, manifest, artifacts['final']['sha256'])
                blob = store.put(eid, 'bundle', raw)
                return repo.settle(eid, action, {'bundle': {'blob': blob,
                                   'final_sha256': artifacts['final']['sha256']}}, next_status='COMPLETE')
            outputs, panels = {}, []
            for number, panel in enumerate(artifacts['story']['content']['panels'], 1):
                source_artifact = artifacts['anchor' if number == 1 else f'panel_{number:02d}']['content']
                raw_blob = source_artifact['blob']
                rendered, metadata = render(store.read(eid, raw_blob), panel['dialogue'], settings.font_path,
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
    target = 'final' if action == 'final_recovery_qc' else action[:-3] if qc else action
    images = []
    if qc:
        stage = 'story' if target == 'story' else 'final' if target == 'final' else 'panel'
        sequence = None if stage != 'panel' else 1 if target == 'anchor' else int(target[-2:])
        bubble_qc = model_bubbles and stage != 'story'
        instruction = qc_instruction(stage, sequence, model_bubbles=bubble_qc)
        evidence_data = {'story': artifacts['story']['content'], 'context': context['snapshot'],
                         'sources': context['sources'], 'stage': stage, 'sequence': sequence,
                         'image_text_mode': 'model_bubbles' if bubble_qc else 'caption_band'}
        if stage == 'final':
            evidence_data['rendered_manifest'] = artifacts['render_manifest']['content']
            images = [reference] + [store.read(eid, p['rendered']) for p in artifacts['render_manifest']['content']['panels']]
            evidence_data['target_image_indices'] = list(range(1, 6))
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
    elif action == 'story':
        instruction = '\n'.join(s['text'] for s in context['sources'].values()) + '\n' + STORY_SYSTEM_PROMPT
        prompt = (build_story_user_prompt(row['theme']) +
                  '\nChỉ Mây 8 tuổi, không nhân vật phụ. Thoại ngắn, tiếng Việt tự nhiên để ghép caption band. '
                  'Không tự thêm fact canon. Context snapshot:\n' + json.dumps(context['snapshot'], ensure_ascii=False))
        inputs = {'system_sha': sha256(instruction.encode()), 'prompt_sha': sha256(prompt.encode()),
                  'reference_sha': sha256(reference)}
        generate = lambda: provider.generate_story(instruction, prompt)
    else:
        sequence = 1 if action == 'anchor' else int(action[-2:])
        story = artifacts['story']['content']
        panel = story['panels'][sequence-1]
        prompt = build_panel_image_prompt(story['title'], panel, story_theme=story.get('theme', ''),
                                         story_summary=story.get('summary', ''), dialogue_in_image=model_bubbles)
        inputs = {'prompt_sha': sha256(prompt.encode()), 'reference_sha': sha256(reference),
                  'story_sha': artifacts['story']['sha256']}
        reference_path = store.root / str(eid) / ('reference-' + binding['pack_sha'])
        generate = lambda: provider.generate_panel(prompt, reference_path)

    # Replay of a SETTLED receipt is allowed even after this call crossed the threshold.
    from cloudstory.persistence.database import connect
    with connect(repo.url) as c:
        prior = c.execute('''SELECT a.state,a.amount FROM l2_current a JOIN l2_intents i USING(intent_id)
                             WHERE i.episode_id=%s AND i.revision=%s AND i.step=%s''',
                          (eid, row['revision'], action)).fetchone()
    spending = repo.live_spending(eid)
    if prior:
        reserve = prior['amount']
    else:
        try:
            reserve = remaining_reservation(spending['spent'], rules['stop_usd'], unresolved=spending['unresolved'])
            if auto:
                from cloudstory.persistence.control import account_usage
                from cloudstory.providers.live_budget import account_reservation
                usage = account_usage(repo.url, binding['account'], strict=True)
                reserve = account_reservation(spending['spent'], rules['stop_usd'], usage['spent'],
                                              rules['month_cap'], unresolved=usage['blocked'])
            if action == 'final_recovery_qc':
                reserve = min(reserve, money(rules['call_cap']))
        except ValueError:
            return repo.live_block(eid, 'BLOCKED_COST', 'Threshold reached or unresolved attempt')
    if not repo.reserve_live_operation(eid, action, reserve):
        return 'WAITING'
    try:
        state, result, blob = run_live_attempt(repo.url, store, eid, row['revision'], action, binding,
                                             reserve, inputs, generate)
    except Conflict:
        repo.quarantine(eid, action)
        return 'UNKNOWN'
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
                expected = {p['sequence']: '\n'.join(line['text'] for line in p['dialogue']) for p in selected}
            report, passed = validate_qc(result.content, stage, sequence, expected_dialogue=expected)
            raw_target = artifacts['render_manifest'] if stage == 'final' else artifacts[target]
            qc_content = {'blob': blob, 'report': report, 'passed': passed, 'model': QC_MODEL,
                           'target_sha256': raw_target['sha256'], 'input_sha256': digest(inputs)}
            if auto:
                qc_content['execution_route'] = rules['execution_route']
            outputs = {'final_qc' if action == 'final_recovery_qc' else action: qc_content}
            if stage == 'final':
                manifest = dict(raw_target['content'])
                total = sum(float(op['cost_usd']) for op in repo.get(eid)['operations']) + result.cost_usd
                manifest['usage'] = {'reported_cost_usd': total, 'cost_unknown': False,
                                      'budget_usd': float(row['budget_usd']), 'budget_mode': rules['budget_mode']}
                if action == 'final_recovery_qc':
                    recovery = rules['final_qc_recovery']
                    manifest['usage'].update({'cost_unknown': True,
                        'unresolved_source_generation_id': recovery['generation_id'],
                        'source_http_status': 413, 'owner_accepted_unresolved_source_cost': True,
                        'known_cumulative_trial_cost_usd': str(money(recovery['trial_spent_before']) + money(result.cost_usd))})
                    qc_content['recovery'] = {'generation_id': recovery['generation_id'],
                                              'source_cost_status': 'UNRESOLVED'}
                qc_content['input_target_sha256'] = raw_target['sha256']
                qc_content['target_sha256'] = digest(manifest)
                outputs['final'] = manifest
            next_status = ('BLOCKED_CONTENT' if not passed else 'AWAITING_STORY_APPROVAL' if stage == 'story'
                           else 'AWAITING_FINAL_APPROVAL' if stage == 'final'
                           else 'AWAITING_ANCHOR_APPROVAL' if target == 'anchor' else 'PANELS_IN_PROGRESS')
            return outputs, next_status
        if action == 'story':
            if result.finish_reason not in (None, 'stop'):
                raise ValueError('Story truncated or refused')
            story = decode_story_response(result.content).to_dict()
            if len(story['panels']) != 5 or any(p['age'] != 8 or p['timeline'] != 'CHILDHOOD' for p in story['panels']):
                raise ValueError('Live story must contain five childhood scenes at age eight')
            for panel in story['panels']:
                layout('\n'.join(line['text'] for line in panel['dialogue']), settings.font_path)
            ref_blob = store.put(eid, 'reference', reference)
            outputs = {'story': story, 'story_lineage': {'source': blob, 'model': TEXT_MODEL,
                        'context_sha256': context['sha256'], **inputs},
                       'reference': {'blob': ref_blob, 'note': 'Exact reference bytes require owner approval'}}
        else:
            image = png_image(result.content)
            if image.width * 3 != image.height * 2:
                raise ValueError('Provider image is not 2:3')
            outputs = {action: {'blob': blob, 'panel': sequence, 'model': IMAGE_MODEL, 'provider': row['provider'],
                               'dialogue_in_image': model_bubbles, 'request_id': result.request_id, **inputs}}
        if auto:
            for content in outputs.values():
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


def verify_auto_bundle(raw, manifest, approved_sha):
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
                or manifest['publication'] != 'NOT_PUBLISHED' or manifest['usage']['cost_unknown']):
            raise ValueError('Auto ZIP usage/story/publication mismatch')
        if len(manifest['panels']) != 5:
            raise ValueError('Five auto images required')
        for n, panel in enumerate(manifest['panels'], 1):
            image = archive.read(f'panel_{n:02d}.png')
            if (panel['sequence'] != n or sha256(image) != panel['rendered']['sha256']
                    or panel['rendered']['sha256'] != panel['raw']['sha256']
                    or panel['renderer_version'] != 'image-dialogue/v1'):
                raise ValueError('Auto export changed image bytes/order')
            size = png_image(image).size
            if size[0] * 3 != size[1] * 2:
                raise ValueError('Invalid auto image dimensions')


def auto_pipeline_step(eid, repo, settings, client=None):
    """No HTTP recursion or secondary orchestrator; at most one paid call per phase."""
    from dataclasses import replace
    from cloudstory.evaluation.auto_policy import TERMINAL, REFERENCE_SHA, next_action
    status = repo.auto_guard(eid)
    if status in TERMINAL:
        return repo.finish_auto_step(eid, status)
    run = repo.auto_run(eid)
    row = repo.get(eid)
    reason = 'AUTO_PREFLIGHT_FAILED'
    try:
        context = repo.context(eid)
        if context['sha256'] != run['policy']['context_sha256']:
            reason = 'AUTO_CONTEXT_MISMATCH'
            raise ValueError('Auto context mismatch')
        mock = run['request']['mode'] == 'mock'
        if not mock and not settings.live_enabled:
            reason = 'AUTO_LIVE_DISABLED'
            raise ValueError('Live is disabled')
        rules = repo.live_grant(eid, row['revision'])
        if not rules:
            provider = client or OpenRouterClient(live=True)
            fingerprint = sha256(('auto-mock:' + eid).encode()) if mock else settings.openrouter_key_fingerprint
            provider.verify_fingerprint(fingerprint)
            reason = 'AUTO_REFERENCE_MISSING'
            if sha256(Path(settings.reference_path).read_bytes()) != REFERENCE_SHA:
                reason = 'AUTO_REFERENCE_MISMATCH'
                raise ValueError('Auto reference mismatch')
            reason = 'AUTO_KEY_METADATA_FAILED'
            metadata = None if mock else provider.key_metadata()
            if metadata is not None:
                money(metadata.get('usage'))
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
    phase, target = next_action(artifacts, approved)
    repo.auto_stage(eid, f'{phase}:{target}' if target else phase)
    if phase == 'APPROVE':
        try:
            repo.auto_approve(eid, target, settings.media_root)
        except (ValueError, KeyError, OSError):
            return repo.finish_auto_step(eid, repo.live_block(eid, 'BLOCKED_CONTENT', 'AUTO_GATE_REFUSED'))
        return repo.get(eid)['status']
    if phase == 'RENDER':
        repo.mark_review_ready(eid)
    effective = replace(settings, live_enabled=True) if mock else settings
    result = live_pipeline_step(eid, repo, effective, client,
                                requested_action=target if phase == 'GENERATE' else None)
    return repo.finish_auto_step(eid, result)
