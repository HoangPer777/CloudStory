import copy
import json
import unittest

from cloudstory.evaluation.auto_policy import (
    REFERENCE_SHA,
    VERSION,
    checksum,
    directed_generation_step,
    gate_evidence,
    next_action,
    policy_snapshot,
)
from cloudstory.evaluation.live_qc import MODEL
from cloudstory.workflows.activities import AutoFixtureProvider, mock_story


def artifact(kind, content):
    return {'kind': kind, 'content': content, 'sha256': checksum(content)}


class AutoPolicyTests(unittest.TestCase):
    def test_v22_draft_and_repair_transitions_do_not_reopen_closed_slots(self):
        state = {}
        self.assertEqual(directed_generation_step(state, 'story'), 'story')
        state['story_draft'] = {}
        self.assertEqual(directed_generation_step(state, 'story'), 'story_qc')
        state['story_draft_qc'] = {}
        self.assertEqual(directed_generation_step(state, 'story'), 'story_revision')
        state.update(story={}, story_revision={})
        self.assertEqual(directed_generation_step(state, 'story'), 'story_revision_qc')
        state['story_qc'] = {}
        self.assertIsNone(directed_generation_step(state, 'story'))
        self.assertEqual(directed_generation_step(state, 'panel_03'), 'panel_03')
        state['panel_03_draft'] = {}
        self.assertEqual(directed_generation_step(state, 'panel_03'), 'panel_03_qc')
        state['panel_03_draft_qc'] = {}
        self.assertIsNone(directed_generation_step(state, 'panel_03'))
        state['image_repair_plan'] = artifact('image_repair_plan', {'kind': 'panel_03'})
        self.assertEqual(directed_generation_step(state, 'panel_03'), 'image_revision')
        state['image_revision'] = {}
        self.assertEqual(directed_generation_step(state, 'panel_03'), 'image_revision_qc')
        state['image_revision_qc'] = {}
        self.assertIsNone(directed_generation_step(state, 'panel_03'))
        state.update(panel_03={}, panel_04_draft={}, panel_04_draft_qc={})
        for kind in ('panel_03', 'panel_04', 'image_revision', 'final', 'bundle'):
            self.assertIsNone(directed_generation_step(state, kind))

    def test_v22_profile_is_pinned_and_does_not_upgrade_a_previous_grant(self):
        from cloudstory.evaluation.auto_policy import matches_snapshot
        base = {'theme': 'Story', 'mode': 'mock', 'approval_mode': 'auto_until_final', 'confirm_paid': False,
                'data_consent': False, 'accept_soft_overrun': False, 'budget_mode': 'stop-between-calls',
                'stop_usd': '0.50', 'creative_mode': 'AUTO', 'writer_vision': True, 'panel_references': True}
        old = policy_snapshot(base, 'a'*64, 'b'*64)
        v21 = dict(base, auto_repair=True)
        v22 = dict(v21, pipeline='2.2')
        self.assertNotIn('pipeline', old)
        self.assertEqual(policy_snapshot(v21, 'a'*64, 'b'*64)['pipeline'], '2.1')
        policy = policy_snapshot(v22, 'a'*64, 'b'*64)
        self.assertTrue(matches_snapshot(v22, policy))
        self.assertFalse(matches_snapshot(v21, policy))
        self.assertFalse(matches_snapshot(base, policy))
        for change in ({'max_ai_calls': 18}, {'max_story_repairs': 2}, {'max_image_repairs': 2},
                       {'max_additional_references': 4}, {'direction': 'may-direction/v2'},
                       {'account_month_stop_usd': '0.50'}, {'final_approval': 'auto'}):
            self.assertFalse(matches_snapshot(v22, {**policy, **change}))
        for bad in (dict(v22, pipeline='2.3'), dict(v22, writer_vision=False), dict(v22, mode='live'),
                    dict(v22, auto_repair=False), dict(v22, max_ai_calls=25)):
            self.assertRaises(ValueError, policy_snapshot, bad, 'a'*64, 'b'*64)

    def test_manual_anchor_rejects_unsafe_uncertain_defective_or_stale_evidence(self):
        from cloudstory.evaluation.auto_policy import V2
        from cloudstory.story.story_writer import mock_draft
        policy = dict(self.policy, version=V2, pipeline='2.1', creative_mode='CHILDHOOD')
        story = artifact('story', mock_draft('Test', 'CHILDHOOD'))
        anchor = artifact('anchor', dict(panel=1, story_sha=story['sha256'], reference_sha=REFERENCE_SHA,
                                         dialogue_in_image=True))
        data = dict(stage='panel', sequence=1, story=story['content'], creative_qc=True, normalized_qc=True)
        report = json.loads(self.provider.review('', json.dumps(data), []).content)
        report['scores'] = dict.fromkeys(report['scores'], 8)
        report['targets'] = [dict(sequence=1, problem='Expression', suggestion='Smile')]
        report['transcriptions'][0]['text'] = 'Ba cũng no rồi.'
        def evidence(**changes):
            qc = artifact('anchor_qc', dict(model=MODEL, passed=False, report={**report,**changes},
                                             target_sha256=anchor['sha256']))
            return dict(story=story, anchor=anchor, anchor_qc=qc)
        self.assertEqual(gate_evidence(policy, 'anchor', evidence(), owner_anchor=True)['qc_step'], 'anchor_qc')
        with self.assertRaises(ValueError):
            gate_evidence(policy, 'anchor', evidence())
        for invalid in (evidence(hard_fail=True), evidence(uncertain=True), evidence(defects=['WRONG_SPEAKER']),
                        evidence(transcriptions=[]), dict(evidence(), panel_02={})):
            with self.assertRaises(ValueError):
                gate_evidence(policy, 'anchor', invalid, owner_anchor=True)

    def test_snapshot_preserves_legacy_consent_without_accepting_arbitrary_caps(self):
        from cloudstory.evaluation.auto_policy import matches_snapshot
        request = dict(theme='Test', mode='live', approval_mode='auto', confirm_paid=True,
                       data_consent=True, budget_mode='stop-between-calls', stop_usd='0.50',
                       accept_soft_overrun=True)
        current = policy_snapshot(request, 'a'*64, 'b'*64)
        self.assertEqual(current['account_month_stop_usd'], '1.00')
        self.assertEqual(current['stop_usd'], '0.50')
        legacy = dict(current, account_month_stop_usd='0.50')
        self.assertTrue(matches_snapshot(request, legacy))
        self.assertTrue(matches_snapshot(request, current))
        self.assertFalse(matches_snapshot(request, dict(legacy, stop_usd='1.00')))
        self.assertFalse(matches_snapshot(request, dict(current, account_month_stop_usd='1.01')))
        with self.assertRaises(ValueError):
            policy_snapshot(dict(request, account_month_stop_usd='2.00'), 'a'*64, 'b'*64)

    def test_budget_proposal_only_for_original_v21_episode_and_revision(self):
        from cloudstory.evaluation.auto_policy import V2, RECOVERY_TARGET, recovery_budget_proposal
        eid, rev = RECOVERY_TARGET
        policy = dict(self.policy, version=V2, pipeline='2.1', account_month_stop_usd='0.50')
        before = checksum(policy)
        proposal = recovery_budget_proposal(eid, rev, policy)
        self.assertEqual(proposal['month_cap'], '1.00')
        self.assertEqual(proposal['policy_sha256'], before)
        self.assertEqual(checksum(policy), before)
        self.assertIsNone(recovery_budget_proposal('other', rev, policy))
        self.assertIsNone(recovery_budget_proposal(eid, rev+1, policy))
        self.assertIsNone(recovery_budget_proposal(eid, rev, self.policy))

    def test_non_v21_policy_cannot_accept_recovery_evidence(self):
        self.a['anchor'] = artifact('anchor', {'blob': {'sha256': 'c' * 64}})
        self.qc('anchor')
        self.a['anchor_recovery_qc'] = self.a['anchor_qc']
        with self.assertRaises(ValueError):
            gate_evidence(self.policy, 'anchor', self.a)

    def test_owner_final_is_not_an_automatic_action_in_v2(self):
        from cloudstory.evaluation.auto_policy import V2
        artifacts = dict.fromkeys(('render_manifest', 'final', 'final_qc'))
        for kind in ('story','anchor','panel_02','panel_03','panel_04','panel_05'):
            artifacts[kind] = artifacts[kind+'_qc'] = {}
        approvals = {'story','reference','anchor'}
        self.assertEqual(next_action(artifacts, approvals, version=V2), ('OWNER_REVIEW', None))
        self.assertEqual(next_action(artifacts, approvals), ('APPROVE', 'final'))
        self.assertEqual(next_action(artifacts, approvals | {'final'}, version=V2), ('BUNDLE', None))
        with self.assertRaises(ValueError):
            gate_evidence(dict(self.policy, version=V2), 'final', {})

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
