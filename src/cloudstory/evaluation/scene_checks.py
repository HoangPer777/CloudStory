"""Evidence required in addition to scores. A high score never cancels a broken beat."""
from cloudstory.story.story_v2 import lettering

OBSERVATION_EVIDENCE_LIMIT = 360

STORY_CHECKS = {
    'canon': 'Respect the frozen family, ages, geography and dated history. Drafts are not facts.',
    'novelty': 'Three distinct conflicts/turns/payoffs; no copied structure or ending from history.',
    'voice': 'Age-appropriate voices and agency; no dialogue explaining visible action.',
    'arc': 'Each scene changes the story. The ending is earned and works without external context.',
    'staging': 'Each shot is drawable, with plausible wardrobe, age, geography, time and prop transitions.',
    'reveal': 'The shots, visibility, loans and lettering preserve every planned reveal.',
}
FINAL_CHECKS = {
    'reading': 'Read the five images in order, without filling gaps from the script. Is the story clear?',
    'family': 'Same family across angles and ages; check each speaker, visible part and silhouette.',
    'place': 'Spatial orientation, time, costumes, lighting and moves between locations are plausible.',
    'props': 'Trace every recurring prop, count, handoff and historical depiction across images.',
    'payoff': 'Only the planned reveal point discloses each surprise. Does the visual ending still work?',
    'copy': 'Read balloons, tails and order in every target. No extra writing, repeats or obscured action.',
}


def panel_checks(scene, frame):
    checks = {
        'shot': 'Check framing, angle and visible action: ' + frame['shot'],
        'light': 'Check time of day, light direction and weather: ' + frame['light'],
        'landmarks': 'Check spatial orientation and landmarks: ' + frame['landmarks'],
    }
    for member in frame['characters']:
        name, view = member['id'], member['visibility']
        checks['cast:' + name] = {
            'HAND_ONLY': 'Exactly one hand; no face, head, hair, torso or other body parts.',
            'OFFSCREEN': 'No visible body part at all; off-frame voice only.',
            'VISIBLE': f"Visible, age {member['age']}, identity and outfit: {member['wardrobe']}.",
        }[view]
    for prop in frame['props']:
        checks['prop:' + prop['id']] = (
            f"Exactly {prop['quantity']}; held by {prop['holder']}; {prop['state']}")
    for key in ('must_show', 'must_hide', 'guards'):
        for i, value in enumerate(frame[key], 1):
            checks[f'{key}:{i}'] = ('Must NOT be visible: ' if key == 'must_hide' else 'Required: ') + value
    lines = lettering(scene)
    checks['lettering'] = ('Reading order, tail and placement: ' + '; '.join(
        f"{line['speaker']} {pos['tail']} {pos['position']}"
        for line, pos in zip(lines, frame['lettering_positions'])) if lines else 'Silent; no writing at all.')
    return checks


def validate_observations(report, checks):
    rows = report['observations']
    if not isinstance(rows, list) or not checks or len(rows) != len(checks):
        raise ValueError('Missing required scene observations')
    seen = set()
    for row in rows:
        if (not isinstance(row, dict) or set(row) != {'id', 'result', 'evidence'}
                or not isinstance(row['id'], str) or row['id'] not in checks or row['id'] in seen
                or row['result'] not in ('PASS', 'FAIL', 'UNCERTAIN')
                or not isinstance(row['evidence'], str) or not 0 < len(row['evidence'].strip())
                <= len(row['evidence']) <= OBSERVATION_EVIDENCE_LIMIT):
            raise ValueError('Invalid or repeated scene observation')
        seen.add(row['id'])
    if any(r['result'] == 'FAIL' for r in rows) and not report['targets']:
        raise ValueError('Failed condition without actionable feedback')


def repair_conditions(report, checks):
    """Never feed free-form reviewer text or a future reveal back into the illustrator."""
    from .story_quality import decision
    validate_observations(report, checks)
    if (report['stage'] != 'panel' or decision(report) != 'REVISE'
            or set(report['defects']) - {'SCENE_MISMATCH'}
            or not report['targets']):
        return []
    return [checks[row['id']] for row in report['observations'] if row['result'] == 'FAIL']
