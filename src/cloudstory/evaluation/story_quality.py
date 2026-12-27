"""V2 maxima double as weights for the explicitly versioned 0–10 scale."""
from decimal import Decimal

NORMALIZED = 'may-creative-qc/v2.1'
DIRECTED = 'may-creative-qc/v2.2'
STORY = {'hook': 10, 'character': 15, 'dialogue': 15, 'logic': 10, 'resonance': 15,
         'payoff': 15, 'visual_storytelling': 10, 'originality': 10}
VISUAL = {'identity': 25, 'style': 20, 'story': 20, 'continuity': 15, 'composition': 10, 'expression': 10}


def rubric(stage):
    return STORY if stage == 'story' else VISUAL


def total_score(report):
    if report['schema_version'] not in (NORMALIZED, DIRECTED):
        return sum(report['scores'].values())
    return float(sum(Decimal(str(report['scores'][key])) * weight
                     for key, weight in rubric(report['stage']).items()) / 10)


def decision(report):
    if report['hard_fail'] or report['uncertain']:
        return 'HOLD'
    directed = report.get('schema_version') == DIRECTED
    if directed:
        # A contradictory, incomplete or unrecognized defect never grants a revision.
        allowed = {'STORY_WEAKNESS'} if report['stage'] == 'story' else {'SCENE_MISMATCH'}
        if (not report.get('observations') or set(report['defects']) - allowed
                or any(row['result'] == 'UNCERTAIN' or (row['id'] == 'canon' and row['result'] != 'PASS')
                       for row in report['observations'])):
            return 'HOLD'
    scores = report['scores']
    normalized = directed or report.get('schema_version') == NORMALIZED
    if report['stage'] != 'story' and (scores['identity'] < (8.8 if normalized else 22)
                                       or scores['style'] < (8.75 if normalized else 17.5)):
        return 'HOLD'
    total = total_score(report)
    if total < 75:
        return 'RETHINK'
    broken = directed and any(row['result'] == 'FAIL' for row in report['observations'])
    return 'REVISE' if total < 85 or report['defects'] or broken else 'OWNER_REVIEW'
