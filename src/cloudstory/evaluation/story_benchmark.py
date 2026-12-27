"""Offline paired comparison of existing drafts. No provider, writes or approvals."""
import json
import random
import unicodedata
from pathlib import Path

from cloudstory.story.contracts import StoryDraft
from cloudstory.story.story_v2 import NAMES, lettering


def reading_copy(raw):
    story = StoryDraft.from_dict(raw).to_dict()
    scenes = []
    for panel in story['panels']:
        lines = [(NAMES.get(line['speaker'], 'Mây' if line['speaker'] == 'may' else '') + ': '
                  if line['speaker'] not in ('NARRATION', 'IN_SCENE_TEXT') else '') + line['text']
                 for line in lettering(panel)]
        scenes.append([panel['setting'], panel['action'], panel['emotion'], *lines])
    return {'title': story['title'], 'scenes': scenes}


def blind_pair(left, right, *, seed):
    order = [0, 1]
    random.Random(seed).shuffle(order)
    return {label: reading_copy((left, right)[n]) for label, n in zip('AB', order)}, order.index(1)


def paired_briefs(briefs, baseline, candidate, *, seed):
    """Require one ChatGPT and one candidate draft per brief before a blind review."""
    from cloudstory.story.story_v2 import parse_story
    ids = {brief['id'] for brief in briefs}
    if not ids or len(ids) != len(briefs) or ids != set(baseline) or ids != set(candidate):
        raise ValueError('Incomplete or duplicate benchmark briefs')
    pairs, key = {}, {}
    for brief in briefs:
        ident = brief['id']
        drafts = [baseline[ident], candidate[ident]]
        for draft in drafts:
            parse_story(draft, brief['mode'])
        pairs[ident], index = blind_pair(*drafts, seed=f'{seed}:{ident}')
        key[ident] = 'AB'[index]
    return pairs, key


def metrics(rows):
    """One unblinded vote per matched brief; ties count in the denominator."""
    if not rows or len({r['id'] for r in rows}) != len(rows):
        raise ValueError('Expected unique matched briefs')
    if any(r['vote'] not in ('new', 'baseline', 'tie') or type(r['first_pass']) is not bool
           or type(r['canon_conflict']) is not bool for r in rows):
        raise ValueError('Incomplete comparison')
    wins = sum(r['vote'] == 'new' for r in rows) / len(rows)
    first = sum(r['first_pass'] for r in rows) / len(rows)
    conflicts = sum(r['canon_conflict'] for r in rows)
    return {'count': len(rows), 'preference': wins, 'first_pass': first, 'canon_conflicts': conflicts,
            'meets_story_targets': len(rows) >= 10 and wins >= .7 and first >= .8 and not conflicts}


BASELINES = ('v2.1', 'chatgpt')


def _normalized(value):
    return ' '.join(unicodedata.normalize('NFC', value).casefold().split())


def _scene_key(copy):
    return tuple(tuple(_normalized(text) for text in scene) for scene in copy['scenes'])


def _offline_examples():
    """A renamed or revised demo is still the same local fixture, not evidence of quality."""
    from cloudstory.story.story_writer import mock_package

    return {_scene_key(reading_copy(mock_package('Demo', mode, **variant)['story']))
            for mode in ('CHILDHOOD', 'DUAL_TIMELINE')
            for variant in ({}, {'edit': True}, {'rethink': True})}


def blind_study(briefs, baseline, candidate, *, seed):
    """Two disjoint fresh cohorts. Present only the brief and A/B reading copies to judges."""
    if (any(b.get('baseline') not in BASELINES or b.get('control')
            or not isinstance(b.get('theme'), str) or not b['theme'].strip()
            for b in briefs)
            or any(sum(b['baseline'] == group for b in briefs) < 10 for group in BASELINES)
            or len({_normalized(b['theme']) for b in briefs}) != len(briefs)):
        raise ValueError('Require at least ten fresh, unique briefs per baseline, excluding controls')
    pairs, key = paired_briefs(briefs, baseline, candidate, seed=seed)
    # Counterbalance left/right positions independently in each cohort.
    for group in BASELINES:
        ids = sorted(b['id'] for b in briefs if b['baseline'] == group)
        random.Random(f'{seed}:side:{group}').shuffle(ids)
        for index, ident in enumerate(ids):
            side = 'AB'[index % 2]
            if key[ident] != side:
                pairs[ident] = {'A': pairs[ident]['B'], 'B': pairs[ident]['A']}
                key[ident] = side
    seen = _offline_examples()
    for pair in pairs.values():
        for copy in pair.values():
            scenes = _scene_key(copy)
            if (_normalized(copy['title']).startswith('mock') or scenes in seen
                    or any('mock panel ' in scene[1] for scene in scenes)):
                raise ValueError('Mock or reused story is ineligible for a quality comparison')
            seen.add(scenes)
    order = list(briefs)
    random.Random(f'{seed}:order').shuffle(order)
    pages = {b['id']: {'theme': b['theme'], 'mode': b['mode'], **pairs[b['id']]} for b in order}
    answers = {b['id']: {'baseline': b['baseline'], 'candidate': key[b['id']]} for b in briefs}
    return pages, answers


def study_metrics(answers, votes, outcomes):
    """Unblind only once the human votes and separate first-pass/canon audit are complete."""
    if set(votes) != set(answers) or set(outcomes) != set(answers):
        raise ValueError('Votes and candidate audit must cover the same matched briefs')
    rows = {group: [] for group in BASELINES}
    for ident, key in answers.items():
        vote, audit = votes[ident], outcomes[ident]
        if (vote not in ('A', 'B', 'tie') or key['candidate'] not in ('A', 'B')
                or key['baseline'] not in rows or not isinstance(audit, dict)
                or set(audit) != {'first_pass', 'canon_conflict'}):
            raise ValueError('Expected one A/B/tie vote and two audit flags per brief')
        verdict = 'tie' if vote == 'tie' else 'new' if vote == key['candidate'] else 'baseline'
        rows[key['baseline']].append({'id': ident, 'vote': verdict, **audit})
    results = {group: metrics(batch) for group, batch in rows.items()}
    return {'groups': results, 'meets_story_targets': all(r['meets_story_targets'] for r in results.values())}


if __name__ == '__main__':
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('baseline', type=Path)
    parser.add_argument('candidate', type=Path)
    parser.add_argument('--seed', type=int, required=True, help='Private evaluator seed; vary by brief')
    parser.add_argument('--reveal', action='store_true')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--briefs', type=Path, help='Compare two JSON maps keyed by brief ID')
    mode.add_argument('--study', type=Path, help='V2.2 paired briefs with v2.1 and chatgpt cohorts')
    parser.add_argument('--votes', type=Path, help='JSON map: brief ID to A, B or tie')
    parser.add_argument('--outcomes', type=Path, help='JSON map: brief ID to first_pass and canon_conflict booleans')
    args = parser.parse_args()
    if (args.votes or args.outcomes) and not (args.study and args.votes and args.outcomes and not args.reveal):
        parser.error('Scoring needs --study, --votes and --outcomes together, without --reveal')
    inputs = [json.loads(p.read_text(encoding='utf-8')) for p in (args.baseline, args.candidate)]
    if args.study:
        pages, answers = blind_study(json.loads(args.study.read_text(encoding='utf-8')), *inputs, seed=args.seed)
        result = answers if args.reveal else pages
        if args.votes:
            result = study_metrics(answers, json.loads(args.votes.read_text(encoding='utf-8')),
                                   json.loads(args.outcomes.read_text(encoding='utf-8')))
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif args.briefs:
        pair, key = paired_briefs(json.loads(args.briefs.read_text(encoding='utf-8')), *inputs, seed=args.seed)
        print(json.dumps(key if args.reveal else pair, ensure_ascii=False, indent=2))
    else:
        pair, index = blind_pair(*inputs, seed=args.seed)
        print('AB'[index] if args.reveal else json.dumps(pair, ensure_ascii=False, indent=2))
