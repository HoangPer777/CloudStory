from copy import deepcopy
import json
from pathlib import Path

from cloudstory.story.storyboard import storyboard
from cloudstory.story.prompts import episode_panel_prompt
from cloudstory.story.story_v2 import copy_text


def sample():
    path = Path(__file__).parents[1] / 'fixtures/story_quality/acceptance_cases.json'
    return json.loads(path.read_text(encoding='utf-8'))


def test_board_derived_without_mutating_approved_draft():
    story = sample()
    frozen = deepcopy(story)
    board = storyboard(story)
    assert [p['sequence'] for p in board] == [1, 2, 3, 4, 5]
    assert len({p['camera'] for p in board}) >= 4
    for n, scene in enumerate(story['panels'], 1):
        prompt = episode_panel_prompt(story, n, bubbles=True)
        assert '2:3' in prompt and scene['action'] in prompt
        assert ('ADULT vignette' in prompt) == (n > 2)
        assert ('CHILD views' in prompt) == (n <= 2)
        for text in copy_text(scene).splitlines():
            assert text in prompt
    assert 'silent panel' in episode_panel_prompt(story, 4, bubbles=True)
    assert 'Ghế của ba' not in episode_panel_prompt(story, 2)
    assert frozen == story


def test_multi_speaker_and_layer_order():
    story = sample()
    panel = story['panels'][0]
    panel.update(narration='Hôm ấy…', in_scene_text='Bán vé')
    assert copy_text(panel).splitlines() == ['Hôm ấy…', 'Vé coi đua xe bao nhiêu?',
                                             'Ba được ngồi miễn phí!', 'Bán vé']
    prompt = episode_panel_prompt(story, 1, bubbles=True)
    assert prompt.index('Hôm ấy…') < prompt.index('Vé coi') < prompt.index('Bán vé')
