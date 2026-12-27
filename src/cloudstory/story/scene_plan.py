"""A bounded direction sidecar. It cannot grant access, name files or replace dialogue."""
import json
import re
import unicodedata

from .contracts import ContractError
from .reference_planner import validate_references
from .series_pack import PLAN_VERSION
from .story_v2 import fields, lettering

AGES = {'MAY': {8: 8, 25: 25}, 'FATHER': {8: 35, 25: 52}, 'MOTHER': {8: 32, 25: 49}}
PLACES = ('LANE', 'PORCH', 'LIVING_ROOM', 'KITCHEN', 'WASH_YARD', 'CITY_ROOM', 'OTHER')


def _string(value, limit=240):
    if not isinstance(value, str) or not 0 < len(value.strip()) <= len(value) <= limit:
        raise ContractError('Expected concise direction')
    return value


def _list(value, low, high):
    if not isinstance(value, list) or not low <= len(value) <= high:
        raise ContractError('Unexpected number of direction entries')
    return value


def _index(value, expected):
    if type(value) is not int or value != expected:
        raise ContractError('Incorrect direction sequence')


def _comparable(value):
    return ' '.join(unicodedata.normalize('NFC', value).casefold().split())


def check_reveals(direction, sequence, text):
    """Check the entire projected scene, including guards belonging to other reveals."""
    current = _comparable(text)
    for rule in direction['reveal_rules']:
        if sequence < rule['sequence'] and _comparable(rule['detail']) in current:
            raise ContractError('Premature reveal in current scene')


def _protect_copy(direction, story):
    """Only the script carries lettering. Never give blind QC an answer embedded in the shot."""
    notes = _comparable(json.dumps(direction, ensure_ascii=False))
    scenes = [_comparable(panel[k]) for panel in story['panels'] for k in ('location', 'setting', 'action', 'emotion')]
    for panel in story['panels']:
        for line in lettering(panel):
            text = _comparable(line['text'])
            # A single everyday word may occur naturally in a prop or location description.
            if len(text.split()) >= 3 and (text in notes or any(text in scene for scene in scenes)):
                raise ContractError('Keep lettering out of direction and visual descriptions')


def _cast(frame, panel):
    cast = panel['characters']
    visibility = {}
    for member, name in zip(_list(frame['characters'], len(cast), len(cast)), cast):
        fields(member, ('id', 'age', 'visibility', 'wardrobe'))
        if member['id'] != name:
            raise ContractError('Cast does not match story order')
        _index(member['age'], AGES[name][panel['age']])
        visibility[name] = member['visibility']
        if member['visibility'] == 'VISIBLE':
            _string(member['wardrobe'], 140)
        elif member['visibility'] not in ('HAND_ONLY', 'OFFSCREEN') or member['wardrobe'] is not None:
            raise ContractError('Hidden cast cannot carry a full appearance')
    return visibility


def _positions(frame, panel, visibility):
    lines = lettering(panel)
    for index, item in enumerate(_list(frame['lettering_positions'], len(lines), len(lines)), 1):
        fields(item, ('line', 'position', 'tail'))
        _index(item['line'], index)
        _string(item['position'], 120)
        speaker = lines[index - 1]['speaker']
        tails = (('NONE',) if speaker not in visibility else ('SPEAKER',)
                 if visibility[speaker] == 'VISIBLE' else ('OFF_LEFT', 'OFF_RIGHT'))
        if item['tail'] not in tails:
            raise ContractError('Lettering tail conflicts with speaker visibility')


def _props(frame, visibility):
    seen = set()
    for prop in _list(frame['props'], 0, 6):
        fields(prop, ('id', 'state', 'quantity', 'holder'))
        ident = _string(prop['id'], 40)
        if (not re.fullmatch('[A-Z][A-Z0-9_]*', ident) or ident in seen
                or type(prop['quantity']) is not int or not 1 <= prop['quantity'] <= 20
                or (prop['holder'] != 'SCENE' and
                    visibility.get(_string(prop['holder'])) not in ('VISIBLE', 'HAND_ONLY'))):
            raise ContractError('Invalid prop, quantity or holder')
        _string(prop['state'])
        seen.add(ident)


def validate_direction(direction, story, assets):
    fields(direction, ('schema_version', 'reveal_rules', 'scenes'))
    if direction['schema_version'] != PLAN_VERSION:
        raise ContractError('Unsupported direction contract')
    _protect_copy(direction, story)
    for rule in _list(direction['reveal_rules'], 0, 3):
        fields(rule, ('sequence', 'detail', 'guard'))
        if type(rule['sequence']) is not int or not 2 <= rule['sequence'] <= 5:
            raise ContractError('Invalid reveal point')
        _string(rule['detail'])
        _string(rule['guard'])
    for n, frame in enumerate(_list(direction['scenes'], 5, 5), 1):
        panel = story['panels'][n - 1]
        fields(frame, ('sequence', 'place', 'shot', 'light', 'landmarks', 'characters', 'props',
                       'references', 'must_show', 'must_hide', 'lettering_positions'))
        _index(frame['sequence'], n)
        if frame['place'] not in PLACES:
            raise ContractError('Unknown place')
        for key in ('shot', 'light', 'landmarks'):
            _string(frame[key], 360)
        visibility = _cast(frame, panel)
        _positions(frame, panel, visibility)
        _props(frame, visibility)
        seen = set()
        for key in ('must_show', 'must_hide'):
            for condition in _list(frame[key], int(key == 'must_show'), 5):
                value = _string(condition).strip().casefold()
                if value in seen:
                    raise ContractError('Repeated or contradictory scene condition')
                seen.add(value)
        validate_references(frame['references'], n, assets)
        for ref in frame['references'][1:]:
            asset = assets.get(ref['id'])
            if asset and asset['subject'] != 'PORTRAIT':
                name, age = asset['subject'].rsplit('_', 1)
                if visibility.get(name) != 'VISIBLE' or age != str(panel['age']):
                    raise ContractError('Family reference is for the wrong subject or age')
        current = [direct_frame(direction, panel), panel['location'], panel['action'], panel['setting'],
                   panel['emotion'], lettering(panel)]
        check_reveals(direction, n, json.dumps(current, ensure_ascii=False))
    return direction


def direct_frame(direction, panel):
    """Project just this scene: guard earlier shots without naming the future reveal."""
    n = panel['sequence']
    frame = direction['scenes'][n - 1]
    if frame['sequence'] != n:
        raise ContractError('Direction and scene diverged')
    guards = [r['guard'] for r in direction['reveal_rules'] if n < r['sequence']]
    reveals = [r['detail'] for r in direction['reveal_rules'] if n == r['sequence']]
    return {**frame, 'must_show': [*frame['must_show'], *reveals], 'guards': guards}
