import copy
import json
import unittest

from cloudstory.evaluation.auto_policy import VERSION, REFERENCE_SHA, checksum, gate_evidence, next_action, policy_snapshot
from cloudstory.workflows.activities import mock_story, AutoFixtureProvider
from cloudstory.evaluation.live_qc import MODEL


def artifact(kind, content):
    return {'kind': kind, 'content': content, 'sha256': checksum(content)}


class AutoPolicyTests(unittest.TestCase):
    def setUp(self):
        request = {'theme': 'Demo', 'mode': 'mock', 'approval_mode': 'auto', 'confirm_paid': False,
                   'data_consent': False, 'accept_soft_overrun': False, 'budget_mode': 'stop-between-calls', 'stop_usd': '.5'}
        self.policy = policy_snapshot(request, 'a' * 64, 'b' * 64)
        self.a = {'story': artifact('story', mock_story('Demo')),
                  'reference': artifact('reference', {'blob': {'sha256': REFERENCE_SHA}})}
        self.provider = AutoFixtureProvider()
        self.qc('story')

    def qc(self, kind):
        stage = 'story' if kind == 'story' else 'panel' if kind == 'anchor' else 'final'
        evidence = {'stage': stage, 'sequence': 1 if kind == 'anchor' else None, 'story': self.a['story']['content']}
        report = json.loads(self.provider.review('', json.dumps(evidence), []).content)
        content = {'model': MODEL, 'passed': True, 'report': report, 'target_sha256': self.a[kind]['sha256']}
        if kind == 'final':
            content['input_target_sha256'] = self.a['render_manifest']['sha256']
        self.a[kind + '_qc'] = artifact(kind + '_qc', content)

    def test_story_and_reference_bind_policy_hash_and_qc(self):
        for kind in ('story', 'reference'):
            evidence = gate_evidence(self.policy, kind, self.a)
            self.assertEqual(evidence['policy_version'], VERSION)
            self.assertEqual(evidence['artifact_sha256'], self.a[kind]['sha256'])

    def test_passed_flag_cannot_override_low_score_or_uncertainty(self):
        for change in ({'uncertain': True}, {'hard_fail': True}, {'scores': {k: 1 for k in self.a['story_qc']['content']['report']['scores']}}):
            changed = copy.deepcopy(self.a)
            changed['story_qc']['content']['report'].update(change)
            changed['story_qc']['sha256'] = checksum(changed['story_qc']['content'])
            with self.assertRaises(ValueError):
                gate_evidence(self.policy, 'story', changed)

    def test_reference_policy_and_artifact_tampering_fail_closed(self):
        for changed_policy in ({**self.policy, 'version': 'unknown'}, {**self.policy, 'reference_sha256': '0' * 64}):
            with self.assertRaises(ValueError):
                gate_evidence(changed_policy, 'reference', self.a)
        self.a['reference'] = artifact('reference', {'blob': {'sha256': '0' * 64}})
        with self.assertRaises(ValueError):
            gate_evidence(self.policy, 'reference', self.a)

    def test_wrong_age_or_incomplete_story_never_auto_approves(self):
        for panels in (self.a['story']['content']['panels'][:4], [{**p, 'age': 25} for p in self.a['story']['content']['panels']]):
            changed = copy.deepcopy(self.a)
            changed['story']['content']['panels'] = panels
            changed['story']['sha256'] = checksum(changed['story']['content'])
            changed['story_qc']['content']['target_sha256'] = changed['story']['sha256']
            changed['story_qc']['sha256'] = checksum(changed['story_qc']['content'])
            with self.assertRaises(ValueError):
                gate_evidence(self.policy, 'story', changed)

    def test_anchor_requires_exact_observed_dialogue(self):
        self.a['anchor'] = artifact('anchor', {'blob': {'sha256': 'c' * 64}})
        self.qc('anchor')
        gate_evidence(self.policy, 'anchor', self.a)
        self.a['anchor_qc']['content']['report']['transcriptions'][0]['text'] = 'Wrong text'
        self.a['anchor_qc']['sha256'] = checksum(self.a['anchor_qc']['content'])
        with self.assertRaises(ValueError):
            gate_evidence(self.policy, 'anchor', self.a)

    def test_final_binds_render_manifest_and_known_charges(self):
        self.a['render_manifest'] = artifact('render_manifest', {'fixture': True})
        self.a['final'] = artifact('final', {'usage': {'cost_unknown': False}})
        self.qc('final')
        gate_evidence(self.policy, 'final', self.a)
        self.a['final_qc']['content']['input_target_sha256'] = '0' * 64
        self.a['final_qc']['sha256'] = checksum(self.a['final_qc']['content'])
        with self.assertRaises(ValueError):
            gate_evidence(self.policy, 'final', self.a)

    def test_order_never_skips_gates(self):
        self.assertEqual(next_action({}, set()), ('GENERATE', 'story'))
        self.assertEqual(next_action(self.a, set()), ('APPROVE', 'story'))
        self.assertEqual(next_action(self.a, {'story'}), ('APPROVE', 'reference'))
        self.assertEqual(next_action(self.a, {'story', 'reference'}), ('GENERATE', 'anchor'))
