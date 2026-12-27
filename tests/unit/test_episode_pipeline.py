import io
import tempfile
import unittest
import uuid
import zipfile
from pathlib import Path
from PIL import Image
from cloudstory.rendering.renderer import render, layout, png_image
from cloudstory.rendering.storage import Storage, sha256
from cloudstory.persistence.repository import digest, theme_key
from cloudstory.rendering.exporter import bundle


def fixture_png():
    stream = io.BytesIO()
    Image.new('RGB', (512, 768), 'white').save(stream, format='PNG')
    return stream.getvalue()


class PipelineUnitTests(unittest.TestCase):
    font = (Path('/app/fonts/NotoSans.ttf') if Path('/app/fonts/NotoSans.ttf').is_file()
            else Path(__file__).resolve().parents[2] / 'assets/fonts/NotoSans.ttf')

    def test_creative_projection_through_all_gates_offline(self):
        import json
        from types import SimpleNamespace
        from unittest.mock import Mock, patch
        from cloudstory.evaluation.live_qc import CREATIVE_VERSION
        from cloudstory.evaluation.story_quality import rubric
        from cloudstory.persistence.repository import Repository, Conflict
        from cloudstory.providers.openrouter import ProviderResult
        from cloudstory.story.context_builder import creative_scope, load_sources
        from cloudstory.story.story_v2 import copy_text
        from cloudstory.workflows.live import live_pipeline_step

        with tempfile.TemporaryDirectory() as root:
            reference = Path('assets/references/may-character-sheet.png')
            settings = SimpleNamespace(live_enabled=True, media_root=root, reference_path=reference, font_path=self.font)
            eid = str(uuid.uuid4())
            row = dict(revision=1, status='QUEUED', theme='Chỗ ngồi', artifacts=[], approvals=[],
                       provider='live', operations=[], budget_usd=.5)
            snapshot = dict(creative_scope('AUTO'), writer_vision=True, panel_references=True)
            repo = Mock(url='offline')
            repo.get.return_value = row
            repo.context.return_value = dict(snapshot=snapshot, sources=load_sources('docs'),
                                             sha256=digest(snapshot), canon_sha256='fixture')
            repo.live_spending.return_value = {'spent': 0, 'unresolved': False}
            repo.auto_run.return_value = None
            repo.live_qc_passed = Repository.live_qc_passed
            binding = dict(context_sha=digest(snapshot), pack_sha=sha256(reference.read_bytes()), account='fixture')
            steps = ['story', 'anchor', 'panel_02', 'panel_03', 'panel_04', 'panel_05']
            repo.live_grant.return_value = dict(image_text_mode='model_bubbles', stop_usd='.5', budget_mode='fixture',
                steps={s: binding for s in steps + [s+'_qc' for s in steps] + ['final_qc']})
            fixture = Path(__file__).parents[1] / 'fixtures/story_quality/acceptance_cases.json'
            provider = Mock()
            provider.generate_story.return_value = ProviderResult(fixture.read_text(encoding='utf-8'), None, 0., 'draft')
            provider.generate_panel.return_value = ProviderResult(fixture_png(), 'image/png', 0., 'png')
            def review(instruction, evidence, images):
                data = json.loads(evidence)
                stage, sequence = data['stage'], data['sequence']
                selected = data['story']['panels']
                if sequence:
                    selected = selected[sequence-1:sequence]
                report = dict(stage=stage, sequence=sequence, schema_version=CREATIVE_VERSION,
                              hard_fail=False, uncertain=False, defects=[], scores=rubric(stage),
                              evidence=[dict(sequence=p['sequence'], note='fixture') for p in selected])
                if stage != 'story':
                    report['transcriptions'] = [dict(sequence=p['sequence'], text=copy_text(p)) for p in selected]
                return ProviderResult(json.dumps(report), None, 0., 'qc')
            provider.review.side_effect = review
            def settle(eid, action, outputs, *args, **kwargs):
                for kind, content in outputs.items():
                    row['artifacts'].append(dict(kind=kind, revision=1, content=content, sha256=digest(content)))
                row['status'] = args[-1] if args else kwargs['next_status']
                return row['status']
            repo.settle.side_effect = settle
            def attempt(url, store, eid, rev, action, binding, reserve, inputs, generate):
                result = generate()
                raw = result.content if isinstance(result.content, bytes) else result.content.encode()
                return 'SETTLED', result, store.put(eid, action, raw)
            def run(action=None):
                return live_pipeline_step(eid, repo, settings, provider, action)
            def approve(kind):
                artifact = next(a for a in row['artifacts'] if a['kind'] == kind)
                row['approvals'].append(dict(revision=1, kind=kind, sha256=artifact['sha256']))
            with patch('cloudstory.persistence.database.connect') as connect, \
                 patch('cloudstory.workflows.live.run_live_attempt', side_effect=attempt):
                connect.return_value.__enter__.return_value.execute.return_value.fetchone.return_value = None
                self.assertEqual(run('story'), 'STORY_QC_PENDING')
                self.assertEqual(run('story'), 'AWAITING_STORY_APPROVAL')
                self.assertIn('reference', provider.generate_story.call_args.kwargs)
                with self.assertRaises(Conflict):
                    run('anchor')
                approve('story')
                approve('reference')
                for step in steps[1:]:
                    self.assertEqual(run(step), step.upper()+'_QC_PENDING')
                    self.assertEqual(run(step), 'AWAITING_ANCHOR_APPROVAL' if step == 'anchor' else 'PANELS_IN_PROGRESS')
                    if step == 'anchor':
                        with self.assertRaises(Conflict):
                            run('panel_02')
                        approve('anchor')
                self.assertEqual([len(c.kwargs.get('anchors', [])) for c in provider.generate_panel.call_args_list],
                                 [0, 1, 0, 1, 2])
                row['status'] = 'REVIEW_READY'
                self.assertEqual(run(), 'FINAL_QC_PENDING')
                self.assertEqual(run(), 'AWAITING_FINAL_APPROVAL')
                self.assertEqual(run(), 'AWAITING_FINAL_APPROVAL')
                approve('final')
                self.assertEqual(run(), 'COMPLETE')
                self.assertEqual(row['artifacts'][-1]['kind'], 'bundle')

    def test_theme_normalization(self):
        self.assertEqual(theme_key(' MÂY — vui!! '), theme_key('mây vui'))
        self.assertEqual(theme_key('Ma\u0302y'), theme_key('Mây'))

    def test_vietnamese_render_preserves_dialogue_and_ratio(self):
        dialogue = [{'speaker': 'may', 'text': 'Mây ơi, đừng vội! Ấm áp quá…'}]
        output, metadata = render(fixture_png(), dialogue, self.font)
        image = png_image(output)
        self.assertEqual(image.size, (1024,1536))
        self.assertEqual(metadata['dialogue'], dialogue)
        self.assertEqual(metadata['text'], dialogue[0]['text'])
        self.assertEqual(len(metadata['font_sha256']),64)

    def test_overflow_rejected_not_truncated(self):
        with self.assertRaises(ValueError):
            layout('Chữ dài quá ' * 200, self.font)

    def test_non_png_and_wrong_ratio_rejected(self):
        with self.assertRaises(Exception):
            png_image(b'invalid')
        stream=io.BytesIO()
        Image.new('RGB',(20,20)).save(stream,format='PNG')
        with self.assertRaises(ValueError):
            png_image(stream.getvalue())

    def test_storage_checksum_and_no_path_traversal(self):
        with tempfile.TemporaryDirectory() as tmp:
            store=Storage(tmp); eid=str(uuid.uuid4())
            ref=store.put(eid,'anchor',fixture_png())
            self.assertEqual(store.read(eid,ref),fixture_png())
            with self.assertRaises(ValueError):
                store.put(eid,'../bad',b'x')
            path=Path(tmp)/eid/f"anchor-{ref['sha256']}"
            path.write_bytes(b'corrupt')
            with self.assertRaises(ValueError):
                store.read(eid,ref)

    def test_bundle_approval_order_and_checksums(self):
        raw=fixture_png()
        manifest={'panels':[{'rendered':{'sha256':sha256(raw)}} for _ in range(5)],
                  'story':{'title':'Mây'}, 'usage':{'reported_cost_usd':0}, 'caption':'Mây ơi'}
        with self.assertRaises(ValueError):
            bundle(manifest,[raw]*5,b'OFL','0'*64)
        output=bundle(manifest,[raw]*5,b'OFL',digest(manifest))
        with zipfile.ZipFile(io.BytesIO(output)) as archive:
            self.assertEqual(sha256(archive.read('manifest.json')),digest(manifest))
            self.assertEqual(archive.namelist()[:5],[f'panel_{i:02d}.png' for i in range(1,6)])
            self.assertEqual(archive.read('caption.txt').decode(),'Mây ơi')
        with self.assertRaises(ValueError):
            bundle(manifest,[b'changed']*5,b'OFL',digest(manifest))
