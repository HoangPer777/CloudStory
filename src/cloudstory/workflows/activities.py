"""Foundation fixtures only: never use AI or TikTok APIs."""
from temporalio import activity

from cloudstory.story.contracts import StoryDraft


def mock_story(theme):
    value = {'schema_version': 'may-story/v1', 'status': 'DRAFT_UNAPPROVED',
             'title': 'MOCK — ' + theme, 'theme': theme,
             'summary': 'Fixture kiểm thử workflow; không phải nội dung AI hoặc canon.',
             'panels': [{'sequence': n, 'timeline': 'CHILDHOOD', 'age': 8,
                         'setting': 'Fixture', 'action': f'Mock panel {n}', 'emotion': 'Fixture',
                         'camera': 'Fixture', 'image_prompt': 'Fixture không sinh ảnh',
                         'dialogue': [{'speaker': 'may', 'text': 'Fixture.'}]} for n in range(1, 6)]}
    StoryDraft.from_dict(value)
    return value


@activity.defn
def advance_episode(eid: str) -> str:
    from cloudstory.config import Settings
    from cloudstory.persistence.repository import Repository
    settings = Settings.load()
    repo = Repository(settings.database_url)
    row = repo.get(eid)
    if repo.auto_run(eid):
        raise ValueError('Auto episodes require their dedicated orchestrator')
    if row['status'] == 'CANCELLED':
        return 'CANCELLED'
    if row['provider'] == 'mock':
        return repo.step(eid)
    return pipeline_step(eid, repo, settings)


@activity.defn
def advance_auto_episode(eid: str) -> str:
    from cloudstory.config import Settings
    from cloudstory.persistence.repository import Repository
    from cloudstory.story.series_pack import PIPELINE
    from cloudstory.workflows.live import auto_pipeline_step
    settings = Settings.load()
    repo = Repository(settings.database_url)
    run = repo.auto_run(eid)
    if not run:
        raise ValueError('Auto-run consent missing')
    directed = run['policy'].get('pipeline') == PIPELINE
    local_only = directed and run['current_stage'] in ('OWNER_REVIEW', 'BUNDLE', 'COMPLETE')
    client = AutoFixtureProvider(eid, run['request']) if run['request']['mode'] == 'mock' and not local_only else None
    status = auto_pipeline_step(eid, repo, settings, client)
    if directed and status == 'AWAITING_FINAL_APPROVAL':
        return 'READER_READY'
    return status


@activity.defn
def quarantine_auto_episode(eid: str) -> str:
    from cloudstory.config import Settings
    from cloudstory.persistence.repository import Repository
    return Repository(Settings.load().database_url).quarantine_auto_run(eid)


class AutoFixtureProvider:
    """Explicit zero-network mock. Reports/images are fixtures, NOT real model QC."""
    def __init__(self, eid=None, request=None):
        self.eid = eid
        self.request = request or {}

    def verify_fingerprint(self, expected):
        import hashlib
        if not self.eid or expected != hashlib.sha256(('auto-mock:' + self.eid).encode()).hexdigest():
            raise ValueError('Mock fingerprint mismatch')

    def generate_story(self, instruction, prompt, *, reference=None):
        import json
        from uuid import uuid4

        from cloudstory.providers.openrouter import ProviderResult
        from cloudstory.story.story_writer import mock_draft, mock_package
        if self.request.get('pipeline') == '2.2':
            if not reference:
                raise ValueError('Directed writer needs the frozen master')
            package = mock_package(self.request['theme'], self.request['creative_mode'],
                                   edit='"notes":' in prompt, rethink='"prior":' in prompt)
            return ProviderResult(json.dumps(package, ensure_ascii=False), None, 0.0,
                                  'mock-story-' + uuid4().hex, 'stop')
        draft = (mock_draft(self.request['theme'], self.request['creative_mode'])
                 if self.request.get('creative_mode') else mock_story('Auto fixture ' + uuid4().hex))
        from cloudstory.story.creative_prompts import DIRECTOR
        if self.request.get('auto_repair') and ('"notes":' in prompt or '"prior":' in prompt):
            draft['panels'][-1]['action'] = 'Mock revised panel 5'
        if DIRECTOR in prompt:
            ideas = [dict.fromkeys(('wish','conflict','turn','payoff','relationship'), f'Fixture {i}')
                     for i in range(3)]
            draft = {'ideas': ideas, 'chosen': 1, 'story': draft}
        return ProviderResult(json.dumps(draft, ensure_ascii=False),
                              None, 0.0, 'mock-story-' + uuid4().hex, 'stop')

    def generate_panel(self, prompt, reference_path, *, anchors=(), directed=False):
        import io
        from uuid import uuid4

        from PIL import Image

        from cloudstory.providers.openrouter import ProviderResult
        if directed:
            import json

            from cloudstory.config import Settings
            from cloudstory.rendering.renderer import mock_reader_panel
            frame = json.loads(prompt.split('CURRENT FRAME: ', 1)[1])
            if len(frame['references']) != len(anchors) + 1:
                raise ValueError('Incorrect mock reference count')
            raw = mock_reader_panel(frame, Settings.load().font_path)
            return ProviderResult(raw, 'image/png', 0.0, 'mock-image-' + uuid4().hex)
        stream = io.BytesIO()
        Image.new('RGB', (512, 768), '#EEDFC8').save(stream, format='PNG')
        return ProviderResult(stream.getvalue(), 'image/png', 0.0, 'mock-image-' + uuid4().hex)

    def review(self, instruction, evidence, images):
        import json
        from uuid import uuid4

        from cloudstory.evaluation.live_qc import (
            IMAGE_AXES,
            STORY_AXES,
            TEXT_VERSION,
            VERSION,
        )
        from cloudstory.providers.openrouter import ProviderResult
        data = json.loads(evidence)
        stage, sequence = data['stage'], data['sequence']
        report = {'schema_version': VERSION if stage == 'story' else TEXT_VERSION,
                  'stage': stage, 'sequence': sequence, 'hard_fail': False, 'uncertain': False,
                  'scores': {axis: 18 if stage == 'story' else 4 for axis in (STORY_AXES if stage == 'story' else IMAGE_AXES)},
                  'evidence': [{'sequence': n, 'note': 'MOCK fixture only; no model/pixel quality claim'}
                               for n in ([sequence] if stage == 'panel' else range(1, 6))], 'defects': []}
        if data.get('creative_qc'):
            from cloudstory.evaluation.live_qc import CREATIVE_VERSION
            from cloudstory.evaluation.story_quality import rubric
            report.update(schema_version=CREATIVE_VERSION, scores=rubric(stage))
            if data.get('normalized_qc'):
                from cloudstory.evaluation.story_quality import NORMALIZED
                report.update(schema_version=NORMALIZED, scores=dict.fromkeys(rubric(stage), 9),
                              reasons=dict.fromkeys(rubric(stage), 'Mock fixture'), targets=[])
                if 'checks' in data:
                    from cloudstory.evaluation.story_quality import DIRECTED
                    report.update(schema_version=DIRECTED, observations=[
                        {'id': k, 'result': 'PASS', 'evidence': 'Mô phỏng kiểm tra, không phải đánh giá hình thật.'}
                        for k in data['checks']])
        if stage != 'story':
            from cloudstory.story.story_v2 import copy_text
            panels = data['story']['panels'] if stage == 'final' else [data['story']['panels'][sequence-1]]
            report['transcriptions'] = [{'sequence': p['sequence'], 'text': copy_text(p)} for p in panels]
        return ProviderResult(json.dumps(report, ensure_ascii=False), None, 0.0, 'mock-qc-' + uuid4().hex, 'stop')


@activity.defn
def process_generation_request(request_id: str) -> str:
    from cloudstory.config import Settings
    from cloudstory.persistence.repository import Repository
    settings = Settings.load()
    repo = Repository(settings.database_url)
    request = repo.begin_generation_request(request_id)
    if request['status'] == 'COMPLETE':
        return 'COMPLETE'
    if request['status'] in ('UNKNOWN', 'CANCELLED'):
        return request['status']
    action = 'story' if request['kind'] == 'story' else (
        'anchor' if request['panel_sequence'] == 1 else f"panel_{request['panel_sequence']:02d}")
    include_dialogue = str(request.get('idempotency_key', '')).startswith('dialogue:')
    status = pipeline_step(str(request['episode_id']), repo, settings, requested_action=action,
                           dialogue_in_image=include_dialogue)
    row = repo.get(str(request['episode_id']))
    blocked = {'BLOCKED_COST', 'BLOCKED_CONTENT', 'BLOCKED_CONFIG', 'UNKNOWN', 'CANCELLED'}
    for outcome in (row['status'], status):
        if outcome in blocked:
            repo.set_generation_status(request_id, 'UNKNOWN', f'Generation stopped: {outcome}')
            return outcome
    wanted = 'story' if action == 'story' else action
    if any(a['kind'] == wanted and a['revision'] == row['revision'] for a in row['artifacts']):
        if row['provider'] == 'live' and not repo.live_qc_passed(row, wanted):
            return 'WAITING'
        if request['kind'] == 'panel' and all(
                any(a['kind'] == ('anchor' if n == 1 else f'panel_{n:02d}') and a['revision'] == row['revision']
                    for a in row['artifacts']) for n in range(1, 6)):
            outcome = repo.mark_review_ready(str(request['episode_id']))
            if outcome != 'REVIEW_READY':
                repo.set_generation_status(request_id, 'UNKNOWN', f'Review transition refused: {outcome}')
                return outcome if outcome in blocked else 'UNKNOWN'
        repo.set_generation_status(request_id, 'COMPLETE')
        return 'COMPLETE'
    return 'WAITING'


@activity.defn
def panel_batch_next_step(batch_request_id: str) -> dict:
    from cloudstory.config import Settings
    from cloudstory.persistence.repository import Repository
    settings = Settings.load()
    return Repository(settings.database_url).panel_batch_next_step(batch_request_id)


@activity.defn
def create_daily_story_request(day: str) -> dict:
    from cloudstory.config import Settings
    from cloudstory.persistence.repository import Repository
    settings = Settings.load()
    return Repository(settings.database_url).create_daily_generation(day, settings.canon_root)


@activity.defn
def create_daily_panel_request(day: str, eid: str, sequence: int) -> dict:
    from cloudstory.config import Settings
    from cloudstory.persistence.repository import Repository
    settings = Settings.load()
    repo = Repository(settings.database_url)
    gate = repo.daily_gate(day, eid, sequence)
    if gate != 'READY':
        return {'gate': gate, 'existing': False}
    return repo.create_daily_panel_generation(day, eid, sequence)


@activity.defn
def finish_daily_episode(eid: str) -> str:
    from cloudstory.config import Settings
    from cloudstory.persistence.repository import Repository
    settings = Settings.load()
    return Repository(settings.database_url).mark_review_ready(eid)


def run_mock_attempt(url, store, eid, revision, step, payload, binding, reserve, generate):
    """L2 fault-test boundary. Never registered as a live Temporal activity."""
    from cloudstory.persistence.control import claim, finish, money
    from cloudstory.persistence.repository import Conflict, digest
    from cloudstory.rendering.storage import sha256
    if not binding or binding.get('route') != 'mock' or binding.get('pack_sha') != sha256(payload['reference']):
        raise ValueError('Mock route and matching reference required')
    input_sha = digest({'prompt': payload['prompt'], 'binding': binding})
    attempt = claim(url, eid, revision, step, input_sha, reserve, binding=binding)
    if not attempt['claimed']:
        return attempt['state']
    intent, fence = attempt['intent'], attempt['fence']
    try:
        result = generate(payload)
        blob = store.put(eid, step, result.content)
        cost = money(result.cost_usd)
        if not result.request_id:
            raise ValueError('Missing request ID')
        store.receipt(eid, str(fence), {'intent': str(intent), 'fence': str(fence), 'revision': revision,
                                      'input_sha': input_sha, 'blob': blob, 'cost': str(cost),
                                      'request_id': result.request_id})
        _, checksum = store.attempt_receipt(eid, fence)
        evidence = {'receipt_sha': checksum, 'request_id': result.request_id, 'blob': blob}
        finish(url, eid, revision, intent, fence, 'SETTLED', evidence, cost)
    except Exception as exc:
        try:
            finish(url, eid, revision, intent, fence, 'UNKNOWN', {'error_type': type(exc).__name__})
        except Conflict:
            # A commit acknowledgement can be lost. Never overwrite a closed attempt.
            return 'UNKNOWN'
        return 'UNKNOWN'
    return 'SETTLED'


def pipeline_step(eid, repo, settings, client=None, requested_action=None, dialogue_in_image=False):
    import io
    import json
    import math
    from pathlib import Path
    from PIL import Image
    from cloudstory.persistence.repository import digest
    from cloudstory.rendering.storage import Storage, sha256
    from cloudstory.rendering.renderer import render, layout, png_image, caption_text
    from cloudstory.rendering.exporter import bundle
    from cloudstory.story.context_builder import mode_for
    from cloudstory.story.story_writer import writer_request, read_draft, mock_draft
    from cloudstory.story.story_v2 import lettering
    from cloudstory.story.storyboard import storyboard
    from cloudstory.story.prompts import episode_panel_prompt
    from cloudstory.providers.openrouter import TEXT_MODEL, IMAGE_MODEL
    from cloudstory.providers.openrouter import ProviderResult

    # Snapshot validation and live gate happen before reserving any operation.
    context = repo.context(eid)
    episode = repo.get(eid)
    if episode['provider'] == 'live' and not settings.live_enabled:
        return episode['status']
    if episode['provider'] == 'live':
        from cloudstory.workflows.live import live_pipeline_step
        return live_pipeline_step(eid, repo, settings, client, requested_action)
    task = repo.pipeline_action(eid, requested_action)
    if 'action' not in task:
        return task['status']
    action, ep = task['action'], task['episode']
    artifacts = task['artifacts']
    store = Storage(settings.media_root)
    result = None
    try:
        mode = mode_for(context['snapshot'])
        if action == 'story':
            system, prompt = writer_request(context, ep['theme']) if mode else ('', 'mock-story/v2')
            fixture = mock_draft(ep['theme'], mode) if mode else mock_story(ep['theme'])
            result = ProviderResult(json.dumps(fixture, ensure_ascii=False), None, 0.0, 'mock-story')
            raw = result.content.encode('utf-8')
            blob = store.put(eid, 'story', raw)
            store.receipt(eid, action, receipt(result, blob, prompt, context['sha256']))
            story = read_draft(result.content, context['snapshot']).to_dict()
            for panel in story['panels']:
                layout(caption_text(lettering(panel)), settings.font_path)
            ref = Path(settings.reference_path).read_bytes()
            if sha256(ref) != '53706314f591042017037e7848d688f58400ae7a67294c06f3d90de0b7354853':
                raise ValueError('Reference source changed; new approval needed')
            ref_blob = store.put(eid, 'reference', ref)
            lineage = {'source': blob, 'context_sha256': context['sha256'], 'model': TEXT_MODEL,
                       'prompt_sha256': sha256(prompt.encode()), 'system_sha256': sha256(system.encode()) if mode else None}
            if mode:
                lineage.update(model='mock', writer_version=context['snapshot']['writer'])
            return repo.settle(eid, action, {'story': story, 'story_lineage': lineage,
                'reference': {'blob': ref_blob, 'note': 'Concept sheet; approve exact bytes for this episode'}},
                result.cost_usd, result.request_id,
                'AWAITING_STORY_APPROVAL')

        if action == 'anchor' or action.startswith('panel_'):
            story = artifacts['story']['content']
            panel_number = 1 if action == 'anchor' else int(action[-2:])
            prompt = episode_panel_prompt(story, panel_number, bubbles=dialogue_in_image)
            ref_blob = artifacts['reference']['content']['blob']
            store.read(eid, ref_blob)  # Verify approved reference bytes before side effect.
            stream = io.BytesIO()
            Image.new('RGB', (512, 768), '#EEDFC8').save(stream, format='PNG')
            result = ProviderResult(stream.getvalue(), 'image/png', 0.0, f'mock-{action}')
            blob = store.put(eid, action, result.content)
            store.receipt(eid, action, receipt(result, blob, prompt, context['sha256']))
            png_image(result.content)
            content = {'blob': blob, 'panel': panel_number, 'model': IMAGE_MODEL, 'provider': ep['provider'],
                       'dialogue_in_image': dialogue_in_image,
                       'story_sha256': artifacts['story']['sha256'], 'reference_sha256': ref_blob['sha256'],
                       'prompt_sha256': sha256(prompt.encode()), 'context_sha256': context['sha256'],
                       'request_id': result.request_id}
            if mode:
                content['storyboard'] = storyboard(story)[panel_number-1]
            return repo.settle(eid, action, {action: content}, result.cost_usd, result.request_id,
                                ('AWAITING_ANCHOR_APPROVAL' if action == 'anchor' else
                                 'PANELS_IN_PROGRESS' if requested_action else 'GENERATING_PANELS'))

        if action == 'render':
            story = artifacts['story']['content']
            outputs, panels = {}, []
            for number, panel in enumerate(story['panels'], 1):
                source = artifacts['anchor' if number == 1 else f'panel_{number:02d}']['content']['blob']
                raw = store.read(eid, source)
                source_artifact = artifacts['anchor' if number == 1 else f'panel_{number:02d}']['content']
                rendered, metadata = render(raw, lettering(panel), settings.font_path, creative=bool(mode),
                                            dialogue_in_image=bool(source_artifact.get('dialogue_in_image')))
                blob = store.put(eid, f'render_{number:02d}', rendered)
                outputs[f'render_{number:02d}'] = {'blob': blob, 'raw': source, **metadata}
                panels.append({'sequence': number, 'raw': source, 'rendered': blob, 'text': metadata['text'],
                               'font_sha256': metadata['font_sha256'], 'renderer_version': metadata['renderer_version']})
            row = repo.get(eid)
            manifest = {'episode_id': str(eid), 'revision': ep['revision'], 'provider': ep['provider'],
                        'story': story, 'story_sha256': artifacts['story']['sha256'],
                        'reference': artifacts['reference']['content'],
                        'context_sha256': context['sha256'], 'canon_sha256': context['canon_sha256'],
                        'panels': panels, 'usage': {'reported_cost_usd': float(sum(op['cost_usd'] for op in row['operations'])),
                        'cost_unknown': any(op['cost_unknown'] for op in row['operations']), 'budget_usd': float(ep['budget_usd'])},
                        'caption': story['title'] + '\n' + story['summary'] + '\nẢnh tạo bằng AI; chờ owner duyệt.',
                        'publication': 'NOT_PUBLISHED'}
            outputs['final'] = manifest
            return repo.settle(eid, action, outputs, next_status='AWAITING_FINAL_APPROVAL')

        if action == 'bundle':
            manifest = artifacts['final']['content']
            images = [store.read(eid, panel['rendered']) for panel in manifest['panels']]
            license_text = Path(settings.font_path).with_name('OFL.txt').read_bytes()
            raw = bundle(manifest, images, license_text, artifacts['final']['sha256'])
            blob = store.put(eid, 'bundle', raw)
            return repo.settle(eid, action, {'bundle': {'blob': blob, 'final_sha256': artifacts['final']['sha256']}},
                               next_status='COMPLETE')
        raise ValueError('Unexpected pipeline operation')
    except Exception as exc:
        # Never repeat an uncertain send, even after a worker/activity restart.
        print('Pipeline quarantined:', action, type(exc).__name__, flush=True)
        repo.quarantine(eid, action, getattr(exc, 'status_code', None))
        return 'UNKNOWN'


def receipt(result, blob, prompt, context_hash):
    import math
    from cloudstory.rendering.storage import sha256
    cost = result.cost_usd
    valid = type(cost) in (int, float) and math.isfinite(cost) and cost >= 0
    return {'blob': blob, 'cost_usd': cost if valid else None, 'cost_unknown': not valid,
            'request_id': result.request_id, 'prompt_sha256': sha256(prompt.encode()), 'context_sha256': context_hash}
