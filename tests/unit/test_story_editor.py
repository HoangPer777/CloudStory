import json
import unittest
from copy import deepcopy

from cloudstory.evaluation.auto_policy import checksum
from cloudstory.evaluation.live_qc import (
    CREATIVE_VERSION,
    MODEL,
    qc_instruction,
    qc_schema,
    validate_qc,
)
from cloudstory.evaluation.scene_checks import STORY_CHECKS
from cloudstory.evaluation.story_quality import DIRECTED, STORY, decision
from cloudstory.story.contracts import StoryDraft
from cloudstory.story.story_editor import (
    prepare_edit,
    revision_request,
    verify_package_edit,
    verify_revision,
)
from cloudstory.story.story_writer import mock_draft, mock_package


def report(**changes):
    value = {'schema_version': CREATIVE_VERSION, 'stage': 'story', 'sequence': None,
             'scores': dict(STORY), 'hard_fail': False, 'uncertain': False, 'defects': [],
             'evidence': [{'sequence': i, 'note': 'Hành động cụ thể'} for i in range(1, 6)]}
    return {**value, **changes}


def test_editor_uses_new_contract_only_when_requested():
    instruction = qc_instruction('story', creative=True)
    assert 'eight years old' not in instruction and '25' in instruction
    assert set(qc_schema('story', creative=True)['properties']['scores']['properties']) == set(STORY)
    assert validate_qc(json.dumps(report()), 'story', creative=True)[1]
    with unittest.TestCase().assertRaises(ValueError):
        validate_qc(json.dumps(report()), 'story')
    with unittest.TestCase().assertRaises(ValueError):
        validate_qc(json.dumps(report(scores=dict(STORY, hook=11))), 'story', creative=True)
    for change in ({'hard_fail': True}, {'uncertain': True}, {'defects': ['Canon']},
                   {'scores': dict(STORY, hook=0, logic=0)}):
        assert not validate_qc(json.dumps(report(**change)), 'story', creative=True)[1]


def test_editor_cannot_change_unselected_scenes_or_repeat():
    partial = report(scores=dict(STORY, hook=0, logic=0))
    assert decision(partial) == 'REVISE'
    raw = mock_draft('Tập', 'AUTO')
    draft = StoryDraft.from_dict(raw)
    assert 'Hành động cụ thể' in revision_request(draft, partial, [2], attempt=1)
    with unittest.TestCase().assertRaises(ValueError):
        revision_request(draft, partial, [2], attempt=2)
    raw['panels'][1]['action'] = 'Mây vẫy tay'
    assert verify_revision(draft, json.dumps(raw), [2]).panels[1].action == 'Mây vẫy tay'
    with unittest.TestCase().assertRaises(ValueError):
        verify_revision(draft, json.dumps(raw), [3])


class DirectedEditorTests(unittest.TestCase):
    def setUp(self):
        package = mock_package('Mặt trời', 'AUTO')
        self.story = package['story']
        self.plan = package['direction']
        self.selection = {'ideas': package['ideas'], 'chosen': 1, 'pattern': package['ideas'][0]}
        self.review = report(schema_version=DIRECTED, scores=dict.fromkeys(STORY, 7.5),
                             reasons=dict.fromkeys(STORY, 'Thiếu một hành động'),
                             targets=[{'sequence': 5, 'problem': 'Kết yếu', 'suggestion': 'Cho Mây tự làm'}],
                             observations=[{'id': k, 'result': 'PASS', 'evidence': 'Đã đối chiếu'}
                                           for k in STORY_CHECKS])
        self.artifacts = {
            'story_draft': {'content': self.story, 'sha256': checksum(self.story)},
            'draft_direction': {'content': self.plan, 'sha256': checksum(self.plan)},
            'draft_lineage': {'content': {'selection': self.selection}},
        }

    def edit(self, **changes):
        qc = {'target_sha256': checksum(self.story), 'direction_sha256': checksum(self.plan),
              'checks_sha256': checksum(STORY_CHECKS), 'execution_route': 'mock', 'model': MODEL,
              'blob': {'name': 'story_qc'}, 'passed': False, 'report': self.review, **changes}
        self.artifacts['story_draft_qc'] = {'content': qc, 'sha256': checksum(qc)}
        return prepare_edit(self.artifacts, 'system', 'brief', directed=True)

    def test_directed_revision_changes_only_the_targeted_story_and_direction(self):
        _, prompt, draft, targets = self.edit()
        self.assertIn('Cho Mây tự làm', prompt)
        self.assertEqual(targets, [5])
        revised = deepcopy(self.story)
        revised['panels'][-1]['action'] = 'Mây đeo tạp dề và đưa đài cho mẹ.'
        plan = deepcopy(self.plan)
        plan['scenes'][-1]['shot'] = 'Close shot of the handoff'
        verify_package_edit(draft, targets, self.artifacts, revised, self.selection, plan)
        for invalid in (self.plan, plan):
            other = deepcopy(invalid)
            other['scenes'][2]['shot'] = 'Replace a scene outside the target'
            self.assertRaises(ValueError, verify_package_edit, draft, targets, self.artifacts,
                              revised, self.selection, other)
        self.assertRaises(ValueError, verify_package_edit, draft, targets, self.artifacts,
                          self.story, self.selection, self.plan)
        plan['reveal_rules'][0]['guard'] = 'New guard'
        self.assertRaises(ValueError, verify_package_edit, draft, targets, self.artifacts,
                          revised, self.selection, plan)

    def test_directed_rethink_requires_a_different_structure_not_just_a_new_wish(self):
        self.review['scores'] = dict.fromkeys(STORY, 7.49)
        _, _, draft, targets = self.edit()
        self.assertEqual(targets, [])
        revised = deepcopy(self.story)
        revised['panels'][-1]['action'] = 'Mây đặt chiếc vá xuống.'
        selected = deepcopy(self.selection)
        selected['pattern']['wish'] = 'Đổi câu chữ'
        selected['pattern']['payoff'] = selected['pattern']['payoff'].upper()
        self.assertRaises(ValueError, verify_package_edit, draft, targets, self.artifacts,
                          revised, selected, self.plan)
        selected['pattern']['payoff'] = 'Mẹ và Mây cùng nghe đài'
        verify_package_edit(draft, targets, self.artifacts, revised, selected, self.plan)

    def test_directed_edit_refuses_a_stale_review_another_repair_or_uncertainty(self):
        for invalid in ({'direction_sha256': '0'*64}, {'target_sha256': '0'*64},
                        {'checks_sha256': '0'*64}, {'model': 'other'}, {'execution_route': 'live'},
                        {'blob': {'name': 'story_revision_qc'}}, {'passed': True}):
            with self.subTest(invalid=invalid):
                self.assertRaises(ValueError, self.edit, **invalid)
        for invalid in ({'hard_fail': True}, {'uncertain': True}, {'defects': ['CANON']},
                        {'observations': self.review['observations'][1:]},
                        {'scores': dict.fromkeys(STORY, 8.5)}):
            self.assertRaises(ValueError, self.edit, report={**self.review, **invalid})
        self.artifacts['story_revision'] = self.artifacts['story_draft']
        self.assertRaises(ValueError, self.edit)


class BenchmarkTests(unittest.TestCase):
    def test_offline_blind_batch_with_synthetic_drafts(self):
        from pathlib import Path

        from cloudstory.evaluation.story_benchmark import paired_briefs
        briefs = json.loads((Path(__file__).parents[1] / 'fixtures/story_quality/benchmark_briefs.json').read_text(encoding='utf-8'))
        left = {b['id']:mock_draft('A', b['mode']) for b in briefs}
        right = {b['id']:mock_draft('B', b['mode']) for b in briefs}
        pairs, key = paired_briefs(briefs, left, right, seed=91)
        self.assertEqual(len(pairs), 10)
        for ident, options in pairs.items():
            self.assertEqual(options[key[ident]]['title'], right[ident]['title'])
        with self.assertRaises(ValueError):
            paired_briefs(briefs, left, {}, seed=91)


def load_tests(loader, tests, pattern):
    for case in (test_editor_uses_new_contract_only_when_requested,
                 test_editor_cannot_change_unselected_scenes_or_repeat):
        tests.addTest(unittest.FunctionTestCase(case))
    return tests
