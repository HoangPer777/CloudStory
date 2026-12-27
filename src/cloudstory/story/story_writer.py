"""One writer call at the existing accounted operation boundary."""
import json

from .context_builder import build_context, mode_for
from .contracts import ContractError, decode_story_response
from .prompts import STORY_SYSTEM_PROMPT, build_story_user_prompt
from .story_v2 import parse_story


def writer_request(context, theme):
    if mode_for(context['snapshot']):
        return build_context(context, theme)
    return ('\n'.join(s['text'] for s in context['sources'].values()) + '\n' + STORY_SYSTEM_PROMPT,
            build_story_user_prompt(theme) +
            '\nChỉ Mây 8 tuổi, không nhân vật phụ. Thoại ngắn, tiếng Việt tự nhiên để ghép caption band. '
            'Không tự thêm fact canon. Context snapshot:\n' + json.dumps(context['snapshot'], ensure_ascii=False))


def read_draft(raw, snapshot):
    return decode_story_response(raw, creative_mode=mode_for(snapshot))


def read_selection(raw, snapshot):
    return _selection(json.loads(raw), snapshot)


def _selection(data, snapshot):
    if (not isinstance(data, dict) or set(data) != {'ideas','chosen','story'}
            or type(data['chosen']) is not int or not 1 <= data['chosen'] <= 3
            or not isinstance(data['ideas'], list) or len(data['ideas']) != 3):
        raise ContractError('Expected three ideas and one selected story')
    structures = set()
    for idea in data['ideas']:
        if (not isinstance(idea, dict) or set(idea) != {'wish','conflict','turn','payoff','relationship'}
                or not all(isinstance(v, str) and v.strip() and len(v) <= 160 for v in idea.values())):
            raise ContractError('Invalid idea structure')
        structures.add(tuple(' '.join(idea[k].casefold().split()) for k in ('conflict','turn','payoff')))
    if len(structures) != 3:
        raise ContractError('Three distinct structures required')
    draft = parse_story(data['story'], mode_for(snapshot))
    return draft, {'ideas':data['ideas'], 'chosen':data['chosen'],
                   'pattern':data['ideas'][data['chosen']-1]}


class StoryTruncated(ContractError):
    """The receipt says the writer exhausted its output allowance."""


def check_story_finish(reason):
    if reason == 'length':
        raise StoryTruncated('Writer reached output token limit')
    if reason not in (None, 'stop'):
        raise ContractError('Writer did not complete the story')


CANARY_FORMAT_NOTE = (
    '\nQuy cách JSON cho lượt này thay thế cách biểu diễn hai mảng trong ví dụ: '
    'story.panels và direction.scenes mỗi phần là một object có đúng năm khóa "1" đến "5". '
    'Mỗi khóa chứa trọn một cảnh có sequence tương ứng. Giữ ideas là mảng ba ý tưởng. '
    'Viết ngắn gọn, đủ cả năm cảnh và chỉ dẫn đạo diễn, không lặp lại thoại trong chỉ dẫn.'
)
SCENE_KEYS = ('1', '2', '3', '4', '5')


def canary_response_format():
    """Enforce five slots without relying on provider support for array length bounds."""
    from .scene_plan import PLACES
    from .series_pack import PLAN_VERSION
    from .story_v2 import NAMES, VERSION

    def obj(**props):
        return {'type': 'object', 'properties': props, 'required': list(props), 'additionalProperties': False}

    def array(item):
        return {'type': 'array', 'items': item}

    def choices(*values):
        return {'type': 'string', 'enum': list(values)}

    def five(definition):
        return obj(**{key: {'$ref': '#/$defs/' + definition} for key in SCENE_KEYS})

    text = {'type': 'string'}
    nullable = {'type': ['string', 'null']}
    number = {'type': 'integer'}
    name = choices(*NAMES)
    idea = obj(wish=text, conflict=text, turn=text, payoff=text, relationship=text)
    panel = obj(sequence=number, timeline=choices('CHILDHOOD', 'ADULTHOOD'), age=number,
                characters=array(name), location=text, setting=text, action=text, emotion=text,
                emotional_purpose=text, narration=nullable, dialogue=array(obj(speaker=name, text=text)),
                in_scene_text=nullable)
    frame = obj(sequence=number, place=choices(*PLACES), shot=text, light=text, landmarks=text,
                characters=array(obj(id=name, age=number, visibility=choices('VISIBLE', 'HAND_ONLY', 'OFFSCREEN'),
                                     wardrobe=nullable)),
                props=array(obj(id=text, state=text, quantity=number, holder=choices('SCENE', *NAMES))),
                references=array(obj(id=text, use=text, exclude=text)), must_show=array(text), must_hide=array(text),
                lettering_positions=array(obj(line=number, position=text,
                                              tail=choices('NONE', 'SPEAKER', 'OFF_LEFT', 'OFF_RIGHT'))))
    story = obj(schema_version=choices(VERSION), status=choices('DRAFT_UNAPPROVED'), title=text, theme=text,
                premise=text, central_detail=text, summary=text,
                timeline_mode=choices('CHILDHOOD', 'ADULTHOOD', 'DUAL_TIMELINE'), panels=five('panel'))
    direction = obj(schema_version=choices(PLAN_VERSION),
                    reveal_rules=array(obj(sequence=number, detail=text, guard=text)), scenes=five('frame'))
    schema = obj(ideas=array(idea), chosen=number, story=story, direction=direction)
    schema['$defs'] = {'panel': panel, 'frame': frame}
    return {'type': 'json_schema', 'json_schema': {'name': 'may_canary_v22', 'strict': True, 'schema': schema}}


def read_package(raw, context, *, numbered=False):
    from .scene_plan import validate_direction
    from .series_pack import WRITER_VERSION
    data = json.loads(raw)
    snapshot = context['snapshot']
    if (snapshot.get('writer') != WRITER_VERSION or not isinstance(data, dict)
            or 'direction' not in data):
        raise ContractError('Missing versioned creative package')
    direction = data.pop('direction')
    if numbered:
        # Only adapt the wire representation. Never fill missing scenes or fix sequence numbers.
        for parent, key in ((data.get('story'), 'panels'), (direction, 'scenes')):
            slots = parent.get(key) if isinstance(parent, dict) else None
            if not isinstance(slots, dict) or set(slots) != set(SCENE_KEYS):
                raise ContractError(f'Expected five numbered {key}')
            parent[key] = [slots[n] for n in SCENE_KEYS]
    draft, selection = _selection(data, snapshot)
    story = json.loads(json.dumps(draft.to_dict(), ensure_ascii=False))
    validate_direction(direction, story, context['sources']['series']['assets'])
    return story, selection, direction


def mock_draft(theme, mode):
    """Exercise multiple speakers and silence, never pretend this is a generated episode."""
    panels = []
    for n in range(1, 6):
        child = mode == 'CHILDHOOD' or (mode != 'ADULTHOOD' and n <= 2)
        panels.append({
            'sequence': n, 'age': 8 if child else 25, 'timeline': 'CHILDHOOD' if child else 'ADULTHOOD',
            'characters': ['MAY', 'MOTHER'], 'location': 'Nhà', 'setting': 'Sáng', 'action': f'Mock panel {n}',
            'emotion': 'Fixture', 'emotional_purpose': 'Fixture', 'in_scene_text': None,
            'narration': 'Mười bảy năm sau…' if n == 3 and mode in ('AUTO', 'DUAL_TIMELINE') else None,
            'dialogue': [] if n == 4 else [{'speaker': 'MAY', 'text': 'Mẹ ơi!'}, {'speaker': 'MOTHER', 'text': 'Ơi!'}],
        })
    return {'schema_version': 'may-story/v2', 'status': 'DRAFT_UNAPPROVED', 'title': 'MOCK — ' + theme,
            'theme': theme, 'premise': 'Fixture', 'central_detail': 'Fixture', 'summary': 'Mock V2 — không phải canon.',
            'timeline_mode': 'DUAL_TIMELINE' if mode == 'AUTO' else mode, 'panels': panels}


def mock_package(theme, mode, *, edit=False, rethink=False):
    """Reproducible offline storyboard, never a new canon fact or an AI sample."""
    from .scene_plan import AGES
    from .series_pack import PLAN_VERSION
    from .story_v2 import lettering
    story = mock_draft(theme, mode)
    mixed = story['timeline_mode'] == 'DUAL_TIMELINE'
    ideas = [
        {'wish': 'Để mẹ được ngủ nướng', 'conflict': 'Mẹ dậy trước mặt trời',
         'turn': 'Mây phân ca cho mặt trời giấy', 'payoff': 'Mây nhận ca sáng', 'relationship': 'Mẹ con'},
        {'wish': 'Đón gió vào nhà', 'conflict': 'Chong chóng đứng im',
         'turn': 'Mẹ thử bước lùi', 'payoff': 'Hai mẹ con đua ngược', 'relationship': 'Mẹ cùng chơi'},
        {'wish': 'Đánh thức cả nhà thật êm', 'conflict': 'Chuông báo thức quá ồn',
         'turn': 'Mây thử dùng mùi bánh', 'payoff': 'Ba thức dậy trước cả lò', 'relationship': 'Ba làm giám khảo'},
    ]
    story.update(title='MOCK · Ca sáng của mặt trời', premise=ideas[0]['wish'],
                 central_detail='Mặt trời giấy có hai má hồng',
                 summary='Mây làm mặt trời giấy trực sáng cùng mẹ. Đến lượt mình, Mây cho mẹ ngủ nướng.')
    actions = [
        'Mây nhìn mẹ sửa soạn bữa sáng bên ô cửa còn tối.',
        'Mây dán lên cửa sổ một mặt trời giấy có hai má hồng.',
        'Mây đứng bên cửa sổ bếp, chạm vào mặt trời giấy.',
        'Một bàn tay từ bên trái đưa chiếc vá gỗ về phía Mây.',
        'Mây đeo tạp dề, giơ chiếc vá. Mẹ ôm chiếc đài nhỏ, cười tít mắt.',
    ]
    if edit:
        actions[-1] = 'Mây đeo tạp dề, giơ vá chào mặt trời giấy. Mẹ cười, ôm đài vào lòng.'
    if rethink:
        ideas[0] = dict(ideas[0], conflict='Mặt trời giấy không nấu được bữa sáng',
                        turn='Mẹ trao chiếc vá cho người trực thay')
        actions[-1] = 'Mây đeo tạp dề, dùng vá làm micro hát cùng chiếc đài trên tay mẹ.'
    speeches = [
        [('MAY', 'Mẹ dậy trước cả mặt trời hả mẹ?'), ('MOTHER', 'Ừ, nó hay ngủ nướng.')],
        [('MAY', 'Vậy con cho mặt trời trực ở đây!')], [],
        [('MOTHER', 'Mặt trời ơi, tới ca rồi!')],
        [('MAY', 'Mẹ ngủ nướng đi. Ca này con trực!')],
    ]
    shots = ['Eye-level two-shot by the window', 'Close overhead view of paper and hands',
             'Wide view of the familiar kitchen window', 'Close shot from mother, only her hand at left',
             'Medium two-shot, ladle and paper sun clearly visible']
    props = [[], [('PAPER_SUN', 'round, golden, two rosy cheeks', 'MAY')],
             [('PAPER_SUN', 'same paper sun on the window, slightly faded' if mixed else 'same sun on window', 'SCENE')],
             [('LADLE', 'small wooden ladle enters from left', 'MOTHER')],
             [('LADLE', 'same small wooden ladle', 'MAY'), ('RADIO', 'small portable radio', 'MOTHER'),
              ('PAPER_SUN', 'same paper sun on window', 'SCENE')]]
    loans = [[], [(1, 'kitchen and sleeves')], [(1, 'window'), (2, 'paper sun only')],
             [(3, 'face, shirt and morning light'), (1, 'paper grain only')],
             [(1, 'kitchen and mother’s familiar features'), (3, 'current Mây and paper sun'), (4, 'wooden ladle')]]
    frames = []
    for n, panel in enumerate(story['panels'], 1):
        age = panel['age']
        panel.update(characters=['MAY'] if n in (2, 3) else ['MAY', 'MOTHER'],
                     location='Bếp nhà', setting='Sáng sớm bên ô cửa sổ bếp', action=actions[n-1],
                     emotion=['Tò mò', 'Đắc ý', 'Mỉm cười', 'Ngạc nhiên', 'Cười rạng rỡ'][n-1],
                     emotional_purpose=['Mở chuyện', 'Lý lẽ của Mây', 'Nhận ra', 'Chờ câu đáp', 'Đổi vai'][n-1],
                     narration=('Mười bảy năm sau…' if mixed else 'Sáng hôm sau…') if n == 3 else None,
                     dialogue=[{'speaker': who, 'text': line} for who, line in speeches[n-1]])
        cast = []
        for who in panel['characters']:
            hidden = n == 4 and who == 'MOTHER'
            clothes = ('cream sleeves, moss overalls' if age == 8 else 'ivory shirt') if who == 'MAY' else (
                'cream blouse' if age == 8 else 'cream blouse with tiny terracotta flowers')
            if who == 'MAY' and n == 5:
                clothes += ', moss kitchen apron'
            cast.append({'id': who, 'age': AGES[who][age], 'visibility': 'HAND_ONLY' if hidden else 'VISIBLE',
                         'wardrobe': None if hidden else clothes})
        positions = [{'line': i, 'position': 'upper left' if i == 1 else 'lower right',
                      'tail': 'NONE' if line['speaker'] == 'NARRATION' else 'OFF_LEFT' if n == 4 else 'SPEAKER'}
                     for i, line in enumerate(lettering(panel), 1)]
        frames.append({
            'sequence': n, 'place': 'KITCHEN', 'shot': shots[n-1], 'light': 'Soft dawn light from left',
            'landmarks': 'Old wooden window and counter', 'characters': cast,
            'props': [{'id': ident, 'state': state, 'quantity': 1, 'holder': holder}
                      for ident, state, holder in props[n-1]],
            'references': [{'id': 'MASTER', 'use': f'Mây age {age} and texture', 'exclude': 'layout and lettering'},
                           *[{'id': f'P{k}', 'use': purpose, 'exclude': 'past age, other actors and writing'}
                             for k, purpose in loans[n-1]]],
            'must_show': [shots[n-1]], 'must_hide': ['Mother’s head and torso'] if n == 4 else [],
            'lettering_positions': positions,
        })
    direction = {'schema_version': PLAN_VERSION, 'scenes': frames, 'reveal_rules': [
        {'sequence': 5, 'detail': 'Mây wearing the kitchen apron', 'guard': 'Keep Mây in her ordinary clothes.'}]}
    return {'ideas': ideas, 'chosen': 1, 'story': story, 'direction': direction}
