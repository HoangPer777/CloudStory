import json
import unittest

from cloudstory.evaluation.auto_policy import CANARY_ID, matches_snapshot, policy_snapshot, validate_request
from cloudstory.story.context_builder import creative_scope
from cloudstory.story.contracts import ContractError
from cloudstory.story.series_pack import PACK, PLAN_VERSION, WRITER_VERSION
from cloudstory.story.story_writer import (
    StoryTruncated, canary_response_format, check_story_finish, mock_package, read_package,
)


class CanaryWriterTests(unittest.TestCase):
    def test_only_terra_can_start_but_all_old_snapshots_still_verify(self):
        request = dict(mode='live', theme='Test', approval_mode='auto_until_final', pipeline='2.2',
                       creative_mode='AUTO', auto_repair=True, writer_vision=True, panel_references=True,
                       budget_mode='stop-between-calls', stop_usd='0.50', accept_soft_overrun=True,
                       confirm_paid=True, data_consent=True, canary_id=CANARY_ID)
        self.assertEqual(CANARY_ID, 'may-v22-live-canary-04-terra')
        validate_request(request)
        current = policy_snapshot(request, 'context', 'canon')
        self.assertEqual(current['writer_model'], 'openai/gpt-6.1-terra')
        self.assertEqual(current['writer_provider'], 'openai')
        self.assertEqual(current['max_ai_calls'], 17)
        self.assertFalse(current['auto_retry'])
        for suffix, model in [('01', None), ('02-sonnet', 'anthropic/claude-sonnet-5.6'),
                              ('03-haiku', 'anthropic/claude-haiku-4.5')]:
            old = dict(request, canary_id='may-v22-live-canary-' + suffix)
            with self.assertRaises(ValueError):
                validate_request(old)
            snapshot = policy_snapshot(old, 'context', 'canon')
            self.assertEqual(snapshot.get('writer_model'), model)
            self.assertEqual(snapshot.get('writer_provider'), 'anthropic' if model else None)
            self.assertTrue(matches_snapshot(old, snapshot))
            self.assertFalse(matches_snapshot(old, dict(snapshot, writer_model=current['writer_model'])))

    def test_length_is_not_a_generic_contract_failure(self):
        with self.assertRaises(StoryTruncated):
            check_story_finish('length')
        check_story_finish('stop')
        with self.assertRaises(ContractError):
            check_story_finish('content_filter')

    def test_terra_arrays_require_five_complete_scenes(self):
        context = {'snapshot': dict(creative_scope('AUTO'), writer=WRITER_VERSION,
                                    approval='auto_until_final', art_direction=PLAN_VERSION, series_pack=PACK),
                   'sources': {'series': {'assets': {}}}}
        data = mock_package('Test', 'CHILDHOOD')
        story, _, direction = read_package(json.dumps(data), context)
        self.assertEqual(len(story['panels']), 5)
        self.assertEqual(len(direction['scenes']), 5)
        data['direction']['scenes'] = direction['scenes'][:3]
        with self.assertRaises(ContractError):
            read_package(json.dumps(data), context)

    def test_numbered_wire_format_round_trip_and_incomplete_direction(self):
        context = {'snapshot': dict(creative_scope('AUTO'), writer=WRITER_VERSION,
                                    approval='auto_until_final', art_direction=PLAN_VERSION, series_pack=PACK),
                   'sources': {'series': {'assets': {}}}}
        data = mock_package('Test', 'CHILDHOOD')
        expected = read_package(json.dumps(data), context)
        schema = canary_response_format()['json_schema']['schema']
        for group, field in [('story', 'panels'), ('direction', 'scenes')]:
            slots = schema['properties'][group]['properties'][field]
            self.assertEqual(slots['required'], list('12345'))
            self.assertFalse(slots['additionalProperties'])
            data[group][field] = {str(p['sequence']): p for p in reversed(data[group][field])}
        self.assertEqual(read_package(json.dumps(data), context, numbered=True), expected)
        scenes = data['direction']['scenes']
        scenes['3']['sequence'] = 4
        with self.assertRaises(ContractError):
            read_package(json.dumps(data), context, numbered=True)
        scenes['3'] = {'sequence': 3, 'place': 'KITCHEN', 'sh': None}
        del scenes['4'], scenes['5']
        with self.assertRaisesRegex(ContractError, 'five numbered scenes'):
            read_package(json.dumps(data), context, numbered=True)
