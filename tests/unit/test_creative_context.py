import json
import unittest
from pathlib import Path
from unittest.mock import patch

from cloudstory.providers.openrouter import OpenRouterClient
from cloudstory.story.context_builder import creative_scope, load_sources, mode_for
from cloudstory.story.story_writer import mock_draft, read_draft, writer_request


def test_directed_writer_includes_only_pinned_text_and_authorized_context():
    from cloudstory.story.series_pack import (
        PACK,
        PLAN_VERSION,
        WRITER_VERSION,
        load_pack,
    )
    pack = load_pack('docs')
    snapshot = dict(creative_scope('AUTO'), writer=WRITER_VERSION, series_pack=PACK, art_direction=PLAN_VERSION,
                    approval='auto_until_final', series_memory={'avoid_repeating_only': ['Lặp kết lần trước']})
    context = {'snapshot': snapshot, 'sources': {**load_sources('docs'), 'series': pack}}
    system, prompt = writer_request(context, '')
    for value in pack['documents'].values():
        assert value in system
    assert 'Họa sĩ ơi!' in system and 'STORY_APPROVED' in system and 'ILLUSTRATED' in system
    assert 'may-direction/v1' in prompt and 'may-story/v2' in prompt
    assert 'Lặp kết lần trước' in prompt and 'Tự chọn' in prompt
    assert 'PENDING' not in prompt and '01_Me_va_May_8_trong_bep.png' not in prompt
    with unittest.TestCase().assertRaises(ValueError):
        mode_for(dict(snapshot, art_direction='storyboard/v2'))


def test_full_bibles_and_noncanonical_drafts():
    history = [{'title': 'A', 'summary': 'đã duyệt', 'stage': 'STORY_APPROVED'},
               {'title': 'B', 'summary': 'unconfirmed-new-fact', 'stage': 'DRAFT'}]
    context = {'snapshot': dict(creative_scope('AUTO'), history=history), 'sources': load_sources('docs')}
    instruction, prompt = writer_request(context, 'Cùng mẹ')
    for source in context['sources'].values():
        assert source['text'] in instruction
    assert 'Cùng mẹ' in prompt and 'đã duyệt' in prompt and 'unconfirmed-new-fact' not in prompt
    assert 'image_prompt' not in prompt and 'may-story/v2' in prompt
    assert 'Chỉ Mây 8 tuổi' not in prompt
    draft = read_draft(json.dumps(mock_draft('A', 'AUTO')), context['snapshot'])
    assert draft.panels[2].age == 25
    with unittest.TestCase().assertRaises(ValueError):
        mode_for(dict(context['snapshot'], approval='auto'))


def test_frozen_v1_context():
    system, prompt = writer_request({'snapshot': {'scope': 'may-8-only'}, 'sources': {}}, 'Chơi')
    assert 'may-story/v1' in prompt and 'Chỉ Mây 8 tuổi' in prompt
    assert 'image_prompt' in system


def test_vision_is_opt_in_and_keeps_model_route():
    client = OpenRouterClient(api_key='test-only')
    result = {'choices': [{'message': {'content': '{}'}, 'finish_reason': 'stop'}]}
    with patch.object(client, '_post_json', return_value=result) as post:
        client.generate_story('system', 'brief')
        legacy = post.call_args.args[1]
        assert legacy['messages'][1]['content'] == 'brief'
        client.generate_story('system', 'brief', reference=Path('assets/references/may-character-sheet.png').read_bytes())
        payload = post.call_args.args[1]
        assert payload['model'] == legacy['model']
        assert payload['messages'][1]['content'][1]['image_url']['url'].startswith('data:image/png;base64,')
        assert post.call_count == 2


def test_director_uses_frozen_patterns_and_rejects_duplicate_ideas():
    from cloudstory.story.creative_prompts import DIRECTOR_VERSION
    from cloudstory.story.story_writer import read_selection
    snap = dict(creative_scope('AUTO'), writer=DIRECTOR_VERSION, approval='auto_until_final',
                patterns=[{'turn':'previous-turn'}])
    _, prompt = writer_request(dict(snapshot=snap, sources=load_sources('docs')), 'Test')
    assert 'previous-turn' in prompt
    idea = dict.fromkeys(('wish','conflict','turn','payoff','relationship'), 'same')
    with unittest.TestCase().assertRaises(ValueError):
        read_selection(json.dumps(dict(ideas=[idea]*3, chosen=1, story=mock_draft('X','AUTO'))), snap)


def load_tests(loader, tests, pattern):
    for case in (test_directed_writer_includes_only_pinned_text_and_authorized_context,
                 test_full_bibles_and_noncanonical_drafts, test_frozen_v1_context,
                 test_vision_is_opt_in_and_keeps_model_route,
                 test_director_uses_frozen_patterns_and_rejects_duplicate_ideas):
        tests.addTest(unittest.FunctionTestCase(case))
    return tests
