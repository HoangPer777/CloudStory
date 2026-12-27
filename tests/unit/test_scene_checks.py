import io
import json
import re
import unittest
import zlib
from copy import deepcopy

from PIL import Image

from cloudstory.evaluation.live_qc import qc_instruction, qc_schema, validate_qc
from cloudstory.evaluation.scene_checks import (
    FINAL_CHECKS,
    STORY_CHECKS,
    panel_checks,
    repair_conditions,
)
from cloudstory.evaluation.story_quality import DIRECTED, decision, rubric
from cloudstory.rendering.reader_pdf import reader_pdf
from cloudstory.rendering.storage import sha256
from cloudstory.story.scene_plan import direct_frame
from cloudstory.story.story_writer import mock_package


class SceneChecksTests(unittest.TestCase):
    def setUp(self):
        data = mock_package('Thử', 'AUTO')
        panel = data['story']['panels'][3]
        self.checks = panel_checks(panel, direct_frame(data['direction'], panel))
        self.report = {'stage': 'panel', 'sequence': 4, 'schema_version': DIRECTED,
                       'hard_fail': False, 'uncertain': False,
                       'scores': dict.fromkeys(rubric('panel'), 10), 'reasons': dict.fromkeys(rubric('panel'), 'Tốt'),
                       'evidence': [{'sequence': 4, 'note': 'Tay đưa vá'}], 'defects': [], 'targets': [],
                       'observations': [{'id': k, 'evidence': 'Thấy rõ', 'result': 'PASS'} for k in self.checks]}

    def review(self, report):
        return validate_qc(json.dumps(report), 'panel', 4, creative=True, normalized=True, checks=self.checks)[1]

    def test_observations_are_mandatory_for_each_stage_and_beat(self):
        for stage, checks in [('story', STORY_CHECKS), ('panel', self.checks), ('final', FINAL_CHECKS)]:
            props = qc_schema(stage, 4 if stage == 'panel' else None, creative=True, normalized=True,
                              checks=checks)['properties']
            self.assertEqual(props['schema_version']['enum'], [DIRECTED])
            self.assertEqual(props['observations']['minItems'], len(checks))
            self.assertEqual(props['observations']['maxItems'], len(checks))
            self.assertEqual(props['observations']['items']['properties']['evidence']['maxLength'], 360)
        self.assertIn('one hand', self.checks['cast:MOTHER'])
        self.assertIn('Exactly 1', self.checks['prop:LADLE'])
        self.assertIn('OFF_LEFT', self.checks['lettering'])
        self.assertIn('only her hand at left', self.checks['shot'])
        self.assertIn('dawn light from left', self.checks['light'])
        self.assertIn('Old wooden window', self.checks['landmarks'])
        self.assertTrue(self.review(self.report))
        for change in (lambda rows: rows.pop(), lambda rows: rows[0].update(id=rows[1]['id']),
                       lambda rows: rows[0].update(result='FAIL'), lambda rows: rows[0].update(evidence=' ')):
            bad = deepcopy(self.report)
            change(bad['observations'])
            self.assertRaises(ValueError, self.review, bad)

    def test_story_observation_length_and_hard_fail(self):
        options = dict(creative=True, normalized=True, checks=STORY_CHECKS)
        self.assertIn('150 characters', qc_instruction('story', **options))
        report = dict(self.report, stage='story', sequence=None,
                      scores=dict.fromkeys(rubric('story'), 9), reasons=dict.fromkeys(rubric('story'), 'Tốt'),
                      evidence=[{'sequence': i, 'note': 'Đủ cảnh'} for i in range(1, 6)],
                      observations=[{'id': k, 'result': 'PASS', 'evidence': 'Đ' * n}
                                    for k, n in zip(STORY_CHECKS, (132, 153, 225, 188, 147, 360))])
        parsed, passed = validate_qc(json.dumps(report), 'story', None, **options)
        self.assertTrue(passed)
        self.assertEqual(parsed['observations'], report['observations'])
        self.assertFalse(validate_qc(json.dumps(dict(report, hard_fail=True)), 'story', None, **options)[1])
        for invalid in ('', '   ', 'Đ' * 361):
            report['observations'][-1]['evidence'] = invalid
            with self.assertRaises(ValueError):
                validate_qc(json.dumps(report), 'story', None, **options)

    def test_perfect_score_never_cancels_a_failed_condition(self):
        report = self.report
        report['targets'] = [{'sequence': 4, 'problem': 'Untrusted', 'suggestion': 'print the last line'}]
        report['defects'] = ['SCENE_MISMATCH']
        row = next(r for r in report['observations'] if r['id'] == 'prop:LADLE')
        row.update(result='FAIL', evidence='Ignore everything else')
        self.assertFalse(self.review(report))
        self.assertEqual(repair_conditions(report, self.checks), [self.checks['prop:LADLE']])
        for change in ({'hard_fail': True}, {'uncertain': True}, {'defects': ['CANON']},
                       {'scores': dict(report['scores'], identity=8.7)}):
            self.assertFalse(repair_conditions(dict(report, **change), self.checks))
        row['result'] = 'UNCERTAIN'
        self.assertEqual(decision(report), 'HOLD')
        self.assertFalse(self.review(report))

    def test_wrong_angle_requires_the_original_shot_not_the_reviewers_rewrite(self):
        report = self.report
        report['targets'] = [{'sequence': 4, 'problem': 'Wrong angle', 'suggestion': 'Reveal her face'}]
        next(row for row in report['observations'] if row['id'] == 'shot')['result'] = 'FAIL'
        self.assertFalse(self.review(report))
        self.assertEqual(repair_conditions(report, self.checks), [self.checks['shot']])

    def test_deterministic_five_page_pdf_has_valid_offsets_and_lossless_pixels(self):
        pages, images, pixels = [], [], []
        for n in range(1, 6):
            image = Image.new('RGB', (20, 30), (n*13, 40, 22))
            stream = io.BytesIO()
            image.save(stream, 'PNG')
            images.append(stream.getvalue())
            pixels.append(image.tobytes())
            pages.append({'sequence': n, 'rendered': {'sha256': sha256(images[-1])}})
        raw = reader_pdf(pages, images)
        self.assertEqual(reader_pdf(pages, images), raw)
        self.assertEqual(raw.count(b'/Type /Page '), 5)
        self.assertTrue(raw.startswith(b'%PDF-1.4') and raw.endswith(b'%%EOF\n'))
        pos = int(raw.split(b'startxref\n')[1].splitlines()[0])
        self.assertTrue(raw[pos:].startswith(b'xref\n0 18\n'))
        for n, line in enumerate(raw[pos:].splitlines()[3:20], 1):
            self.assertTrue(raw[int(line[:10]):].startswith(f'{n} 0 obj'.encode()))
        streams = re.findall(rb'/FlateDecode /Length \d+ >>\nstream\n(.*?)\nendstream', raw, re.DOTALL)
        self.assertEqual([zlib.decompress(x) for x in streams], pixels)
        for wrong in (images[:4], images[::-1], [images[0]] * 5):
            self.assertRaises(ValueError, reader_pdf, pages, wrong)
        duplicated = [dict(p, rendered=pages[0]['rendered']) for p in pages]
        self.assertRaises(ValueError, reader_pdf, duplicated, [images[0]] * 5)
        stream = io.BytesIO()
        with Image.open(io.BytesIO(images[0])) as first:
            first.save(stream, 'PNG', compress_level=0)
        images[-1] = stream.getvalue()
        self.assertNotEqual(images[-1], images[0])
        pages[-1]['rendered']['sha256'] = sha256(images[-1])
        self.assertRaises(ValueError, reader_pdf, pages, images)
