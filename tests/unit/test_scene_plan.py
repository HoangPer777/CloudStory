"""Regression for the staging of Họa sĩ ơi!, without importing any sample pixels."""
import json
import unittest
from copy import deepcopy

from cloudstory.story.context_builder import creative_scope
from cloudstory.story.prompts import episode_panel_prompt
from cloudstory.story.scene_plan import validate_direction
from cloudstory.story.series_pack import PACK, PLAN_VERSION, WRITER_VERSION, load_pack
from cloudstory.story.story_v2 import parse_story
from cloudstory.story.story_writer import mock_package, read_package
from cloudstory.story.storyboard import storyboard


def artist():
    package = mock_package('Vẽ ba', 'DUAL_TIMELINE')
    story, direction = package['story'], package['direction']
    story.update(title='Họa sĩ ơi!', central_detail='Tóc ba', premise='Mây tính tiền vẽ tranh bằng kem.',
                 summary='Bức tranh cũ, một cây kem và lời đáp bất ngờ của ba.')
    direction['reveal_rules'] = [{'sequence': 5, 'detail': 'bald crown', 'guard': 'Keep older father out of view.'}]
    beats = [
        ('Ba chỉnh kính nhìn Mây ngồi trước tờ giấy.', 'FATHER', 'Họa sĩ ơi, vẽ ba giá bao nhiêu?',
         'Two-shot, father leans in from the left.'),
        ('Mây chỉ mái tóc xù trong tranh.', 'MAY', 'Hai cây kem. Riêng tô tóc ba hết một cây rồi!',
         'Overhead close-up of drawing and pointing finger.'),
        ('Mây lớn nhìn bức vẽ tóc xù đã đóng khung.', None, None,
         'Wide establishing shot from inside, cabinet on screen right.'),
        ('Một bàn tay đưa đúng một cây kem.', 'FATHER', 'Họa sĩ ơi!',
         'Only one hand from left, offering one ice cream.'),
        ('Ba chỉ đỉnh đầu. Mây cười, cầm bút vẽ thêm tóc.', 'FATHER', 'Ba trừ tiền tóc rồi!',
         'High enough to see the top of his head and Mây laughing.'),
    ]
    for n, (panel, frame, beat) in enumerate(zip(story['panels'], direction['scenes'], beats), 1):
        place = 'LIVING_ROOM' if n == 3 else 'PORCH'
        action, speaker, text, shot = beat
        panel.update(action=action, setting='Buổi sáng', location='Gian giữa' if n == 3 else 'Hiên nhà',
                     dialogue=[{'speaker': speaker, 'text': text}] if speaker else [])
        frame.update(shot=shot, place=place, must_show=[shot], must_hide=[], props=[],
                     landmarks='Green shutters, cabinet to right' if n == 3 else 'Two steps and red tiles')
        if 'MOTHER' in panel['characters']:
            panel['characters'][1] = 'FATHER'
            father = frame['characters'][1]
            father.update(id='FATHER', age=35 if n == 1 else 52, wardrobe=None if n == 4 else 'blue shirt')
        frame['characters'][0]['wardrobe'] = 'cream' if n < 3 else 'ivory'
        frame['lettering_positions'] = frame['lettering_positions'][:1]
        for ref in frame['references'][1:]:
            ref.update(use='porch and old frames', exclude='lettering, age and wardrobe')
    direction['scenes'][2]['references'][2]['use'] = 'childhood portrait only'
    direction['scenes'][2]['props'] = [{'id': 'PORTRAIT', 'holder': 'SCENE', 'state': 'young father, black curls',
                                        'quantity': 1}]
    direction['scenes'][3].update(props=[{'id': 'ICE_CREAM', 'holder': 'FATHER', 'state': 'one cone', 'quantity': 1}],
                                  must_hide=['Face and head of the speaker'])
    direction['scenes'][4]['references'][1].update(use='glasses, moustache, porch', exclude='young hair')
    return package


class ScenePlanTests(unittest.TestCase):
    def setUp(self):
        self.pack = load_pack('docs')
        self.context = {'sources': {'series': self.pack}, 'snapshot': dict(
            creative_scope('AUTO'), writer=WRITER_VERSION, series_pack=PACK, art_direction=PLAN_VERSION,
            approval='auto_until_final')}

    def test_artist_shots_have_ordered_loans_and_no_premature_reveal(self):
        package = artist()
        story, direction = package['story'], package['direction']
        parse_story(story)
        before = deepcopy((story, direction))
        validate_direction(direction, story, {})
        board = storyboard(story, direction=direction)
        self.assertEqual([[r['id'] for r in s['references']] for s in board],
                         [['MASTER'], ['MASTER', 'P1'], ['MASTER', 'P1', 'P2'],
                          ['MASTER', 'P3', 'P1'], ['MASTER', 'P1', 'P3', 'P4']])
        prompts = [episode_panel_prompt(story, n, bubbles=True, direction=direction, pack=self.pack)
                   for n in range(1, 6)]
        self.assertIn('black curls', prompts[0])
        self.assertIn('Wide establishing', prompts[2])
        self.assertIn('screen RIGHT', prompts[2])
        self.assertIn('HAND_ONLY', prompts[3])
        self.assertIn('OFF_LEFT', prompts[3])
        self.assertIn('ICE_CREAM', prompts[3])
        for hidden in ('bald crown', 'Ba trừ tiền tóc rồi!', 'salt-and-pepper', 'top of his head'):
            self.assertNotIn(hidden, '\n'.join(prompts[:4]))
            self.assertIn(hidden, prompts[4])
        self.assertNotIn('about 52', prompts[3])
        self.assertIn('glasses, moustache, porch', prompts[4])
        self.assertIn('young hair', prompts[4])
        self.assertEqual(before, (story, direction))

    def test_writer_package_is_exact_and_scoped(self):
        for mode in ('CHILDHOOD', 'ADULTHOOD', 'DUAL_TIMELINE', 'AUTO'):
            value = mock_package('Tập kiểm thử', mode)
            story, selection, plan = read_package(json.dumps(value), self.context)
            self.assertEqual(story, value['story'])
            self.assertEqual(plan, value['direction'])
            self.assertEqual(selection['pattern'], value['ideas'][0])
            self.assertEqual(len(selection['ideas']), 3)
        for key in ('story', 'direction', 'ideas', 'chosen'):
            bad = artist()
            del bad[key]
            with self.assertRaises(ValueError):
                read_package(json.dumps(bad), self.context)

    def test_bad_cast_reveal_copy_and_props_fail_before_illustration(self):
        for change in (
            lambda f: f.update(sequence=3), lambda f: f.update(place='MOON'),
            lambda f: f.update(shot='bald crown'), lambda f: f.update(must_show=[]),
            lambda f: f.update(must_hide=f['must_show']), lambda f: f.update(approval=True),
            lambda f: f['characters'][1].update(age=35),
            lambda f: f['characters'][1].update(wardrobe='blue shirt'),
            lambda f: f['characters'][1].update(visibility='OFFSCREEN'),
            lambda f: f['props'][0].update(quantity=True),
            lambda f: f['props'].extend(f['props']), lambda f: f['props'][0].update(holder='MOTHER'),
            lambda f: f['lettering_positions'][0].update(tail='SPEAKER'),
            lambda f: f['lettering_positions'][0].update(text='new copy'),
            lambda f: f['references'][1].update(id='P5'),
        ):
            data = artist()
            change(data['direction']['scenes'][3])
            with self.assertRaises(ValueError):
                read_package(json.dumps(data), self.context)

    def test_silent_frame_preserves_no_text_and_no_future_repair_notes(self):
        data = mock_package('Tập', 'AUTO')
        panel = data['story']['panels'][2]
        panel['narration'] = None
        data['direction']['scenes'][2]['lettering_positions'] = []
        validate_direction(data['direction'], data['story'], {})
        def prompt(notes):
            return episode_panel_prompt(data['story'], 3, bubbles=True, direction=data['direction'],
                                        pack=self.pack, corrections=notes)
        self.assertIn('SILENT PANEL', prompt([]))
        with self.assertRaises(ValueError):
            prompt([data['direction']['reveal_rules'][0]['detail']])

    def test_later_copy_is_not_a_hidden_instruction_or_a_transcription_hint(self):
        for place in ('action', 'shot', 'guard', 'location'):
            data = artist()
            line = data['story']['panels'][4]['dialogue'][0]['text']
            if place == 'action':
                data['story']['panels'][0]['action'] = 'Viết: ' + line
            elif place == 'shot':
                data['direction']['scenes'][4]['shot'] += ' ' + line
            elif place == 'guard':
                data['direction']['reveal_rules'][0]['guard'] = line.upper().replace(' ', '   ')
            else:
                data['story']['panels'][2]['location'] = 'BALD   CROWN'
            with self.assertRaises(ValueError):
                read_package(json.dumps(data), self.context)

    def test_another_reveal_or_repair_cannot_leak_the_payoff(self):
        for field in ('guard', 'detail'):
            data = artist()
            earlier = {'sequence': 3, 'guard': 'Show the window.', 'detail': 'Framed portrait on the cabinet'}
            earlier[field] = 'Keep the BALD   CROWN just out of view'
            data['direction']['reveal_rules'].append(earlier)
            with self.assertRaises(ValueError):
                read_package(json.dumps(data), self.context)
        data = artist()
        with self.assertRaises(ValueError):
            episode_panel_prompt(data['story'], 4, bubbles=True, direction=data['direction'],
                                 pack=self.pack, corrections=['Hide the BALD    CROWN.'])
