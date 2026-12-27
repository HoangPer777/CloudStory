"""Narrative contract. No image prompts, provider flags or approval authority."""
from dataclasses import dataclass
from typing import Literal

from .contracts import ContractError, DialogueLine, StoryDraft, _required_text

VERSION = 'may-story/v2'
Mode = Literal['AUTO', 'CHILDHOOD', 'ADULTHOOD', 'DUAL_TIMELINE']
AGES = {'CHILDHOOD': 8, 'ADULTHOOD': 25}
NAMES = {'MAY': 'Mây', 'MOTHER': 'Mẹ', 'FATHER': 'Ba'}


@dataclass(frozen=True)
class Scene:
    sequence: int
    timeline: str
    age: int
    characters: tuple[str, ...]
    setting: str
    location: str
    action: str
    emotion: str
    emotional_purpose: str
    dialogue: tuple[DialogueLine, ...]
    narration: str | None
    in_scene_text: str | None


@dataclass(frozen=True)
class StoryV2(StoryDraft):
    timeline_mode: str
    premise: str
    central_detail: str


def fields(value, keys):
    if not isinstance(value, dict) or set(value) != set(keys):
        raise ContractError('Unexpected or missing V2 fields')


def text(value, key):
    return _required_text(value[key], key)


def parse_scene(p, index):
    fields(p, Scene.__annotations__)
    if type(p['sequence']) is not int or p['sequence'] != index:
        raise ContractError('Expected ordered scenes 1–5')
    timeline = text(p, 'timeline')
    if type(p['age']) is not int or AGES.get(timeline) != p['age']:
        raise ContractError('Mây must be 8 in childhood or 25 in adulthood')
    cast = p['characters']
    if (not isinstance(cast, list) or 'MAY' not in cast
            or not all(isinstance(c, str) and c in NAMES for c in cast)
            or len(set(cast)) != len(cast)):
        raise ContractError('Expected Mây and unique known family members')
    if not isinstance(p['dialogue'], list):
        raise ContractError('Expected an ordered dialogue list')
    lines = []
    for line in p['dialogue']:
        fields(line, ('speaker', 'text'))
        if line['speaker'] not in cast:
            raise ContractError('Speaker must be present in the scene')
        lines.append(DialogueLine(line['speaker'], text(line, 'text')))
    return Scene(index, timeline, p['age'], tuple(cast),
                 *(text(p, k) for k in ('setting', 'location', 'action', 'emotion', 'emotional_purpose')),
                 tuple(lines), *(None if p[k] is None else text(p, k) for k in ('narration', 'in_scene_text')))


def parse_story(value, requested='AUTO'):
    fields(value, ('schema_version', 'status', 'title', 'theme', 'summary', 'timeline_mode',
                   'premise', 'central_detail', 'panels'))
    if value['schema_version'] != VERSION or value['status'] != 'DRAFT_UNAPPROVED':
        raise ContractError('Expected unapproved V2 draft')
    if not isinstance(value['panels'], list) or len(value['panels']) != 5:
        raise ContractError('Expected five separate scenes')
    panels = tuple(parse_scene(p, n) for n, p in enumerate(value['panels'], 1))
    mode = 'DUAL_TIMELINE' if len({p.timeline for p in panels}) > 1 else panels[0].timeline
    if value['timeline_mode'] != mode or requested not in ('AUTO', mode):
        raise ContractError('Timeline does not match the requested scope')
    return StoryV2(VERSION, value['status'], text(value, 'title'), text(value, 'theme'),
                   text(value, 'summary'), panels, mode, text(value, 'premise'), text(value, 'central_detail'))


def lettering(panel):
    """Reading order shared by the renderer, illustrator and transcription QC."""
    lines = []
    if panel.get('narration'):
        lines.append({'speaker': 'NARRATION', 'text': panel['narration']})
    lines.extend(panel['dialogue'])
    if panel.get('in_scene_text'):
        lines.append({'speaker': 'IN_SCENE_TEXT', 'text': panel['in_scene_text']})
    return lines


def copy_text(panel):
    return '\n'.join(line['text'] for line in lettering(panel))
