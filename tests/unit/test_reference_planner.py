import json
import unittest
from copy import deepcopy
from hashlib import sha256
from pathlib import Path

from cloudstory.story.reference_planner import resolve_references, validate_references
from cloudstory.story.series_pack import approved_assets, load_pack, read_asset
from cloudstory.story.story_writer import mock_package


class PurposeBoundReferenceTests(unittest.TestCase):
    def setUp(self):
        self.pack = load_pack('docs')
        self.master = Path('assets/references/may-character-sheet.png').read_bytes()
        self.frame = mock_package('Mây', 'AUTO')['direction']['scenes'][4]

    def test_references_follow_purpose_not_a_same_age_filter(self):
        def prior(n):
            return b'\x89PNG\r\n\x1a\n' + bytes([n])
        images, roles = resolve_references(self.frame, self.pack, 'docs', self.master, prior)
        self.assertEqual(images, [self.master, prior(1), prior(3), prior(4)])
        self.assertEqual([r['sha256'] for r in roles], [sha256(r).hexdigest() for r in images])
        self.assertTrue(all(r['use'] and r['exclude'] for r in roles))
        with self.assertRaises(ValueError):
            resolve_references(self.frame, self.pack, 'docs', self.master + b'bad', prior)
        with self.assertRaises(ValueError):
            resolve_references(self.frame, self.pack, 'docs', self.master, lambda _: b'jpeg')

    def test_reference_set_and_timing_are_bounded(self):
        refs = self.frame['references']
        for invalid in ([], refs[1:], refs + [dict(refs[1], id='P2')], refs[::-1],
                        [refs[0], refs[1], refs[1]], [refs[0], dict(refs[1], id='P5')],
                        [refs[0], dict(refs[1], use=' ')], [refs[0], dict(refs[1], id='A01')],
                        [refs[0], dict(refs[1], id='../secret')]):
            with self.assertRaises(ValueError):
                validate_references(invalid, 5, self.pack['assets'])

    def test_pending_assets_cannot_be_used_and_no_path_escape(self):
        path = Path('assets/references/may-family/v1/manifest.json')
        manifest = json.loads(path.read_text(encoding='utf-8'))
        self.assertEqual(len(manifest['assets']), 9)
        self.assertEqual(self.pack['assets'], {})
        for change in ({}, {'rights': ['use']}, {'rights': ['use', 'provider']}, {'rights': ['use', 'edit']},
                       {'rights': ['use', 'edit', 'provider'], 'file': '../other.png'}):
            bad = deepcopy(manifest)
            bad['assets'][1].update(approval='APPROVED', sha256='a'*64, **change)
            with self.assertRaises(ValueError):
                approved_assets(bad)
        with self.assertRaises(ValueError):
            read_asset('docs', {'file': '../../may-character-sheet.png', 'sha256': sha256(self.master).hexdigest()})
