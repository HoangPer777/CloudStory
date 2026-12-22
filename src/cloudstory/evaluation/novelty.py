"""Bounded planning contracts; model judgments are advisory, never budget authority."""
import json

FIELDS = ('title', 'wish', 'setting', 'prop', 'conflict', 'turn', 'payoff', 'mood')
VERSION = 'daily-auto/v1'


def obj(properties):
    return {'type': 'object', 'properties': properties, 'required': list(properties), 'additionalProperties': False}


def idea_schema():
    return obj({'ideas': {'type': 'array', 'minItems': 1, 'maxItems': 5,
                         'items': obj({k: {'type': 'string', 'minLength': 1, 'maxLength': 400} for k in FIELDS})}})


def parse_ideas(raw):
    value = json.loads(raw)
    if not isinstance(value, dict) or set(value) != {'ideas'} or not isinstance(value['ideas'], list) or not 1 <= len(value['ideas']) <= 5:
        raise ValueError('Invalid ideas contract')
    for item in value['ideas']:
        if (not isinstance(item, dict) or set(item) != set(FIELDS)
                or any(not isinstance(v, str) or not v.strip() or len(v) > 400 for v in item.values())):
            raise ValueError('Invalid idea fields')
    return value['ideas']


def review_schema():
    return obj({'decisions': {'type': 'array', 'minItems': 1, 'maxItems': 5, 'items': obj({
        'id': {'type': 'string'}, 'novel': {'type': 'boolean'}, 'uncertain': {'type': 'boolean'},
        'canon_ok': {'type': 'boolean'}, 'duplicate_of': {'type': 'array', 'maxItems': 30, 'items': {'type': 'string'}},
        'reason': {'type': 'string', 'enum': ['DIFFERENT','SAME_PLOT','CANON','UNCERTAIN']}})}})


def validate_review(raw, expected_ids, reference_ids):
    value = json.loads(raw)
    if not isinstance(value, dict) or set(value) != {'decisions'} or not isinstance(value['decisions'], list):
        raise ValueError('Invalid novelty contract')
    result = {}
    for item in value['decisions']:
        if (not isinstance(item, dict) or set(item) != {'id','novel','uncertain','canon_ok','duplicate_of','reason'}
                or not isinstance(item['id'], str) or item['id'] not in expected_ids or item['id'] in result
                or any(type(item[k]) is not bool for k in ('novel','uncertain','canon_ok'))
                or item['reason'] not in ('DIFFERENT','SAME_PLOT','CANON','UNCERTAIN')
                or not isinstance(item['duplicate_of'], list) or len(item['duplicate_of']) > 30
                or any(not isinstance(x, str) or x not in reference_ids or x == item['id'] for x in item['duplicate_of'])):
            raise ValueError('Invalid novelty evidence')
        result[item['id']] = (item['novel'] and item['canon_ok'] and not item['uncertain']
                              and not item['duplicate_of'] and item['reason'] == 'DIFFERENT')
    if set(result) != set(expected_ids):
        raise ValueError('Incomplete novelty review')
    return result
