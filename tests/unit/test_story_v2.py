import json
import unicodedata
from copy import deepcopy
from pathlib import Path

import pytest

from cloudstory.evaluation.story_benchmark import (
    BASELINES,
    blind_pair,
    blind_study,
    metrics,
    study_metrics,
)
from cloudstory.story.contracts import ContractError, StoryDraft, decode_story_response
from cloudstory.story.story_writer import mock_draft, mock_package

FIXTURES = Path(__file__).resolve().parents[1] / 'fixtures' / 'story_quality'


@pytest.fixture
def sample():
    return json.loads((FIXTURES / 'acceptance_cases.json').read_text(encoding='utf-8'))


def test_dual_round_trip_and_no_legacy_upgrade(sample):
    raw = json.dumps(sample)
    draft = decode_story_response(raw, creative_mode='DUAL_TIMELINE')
    assert not draft.panels[3].dialogue
    assert draft.panels[0].dialogue[0].speaker == 'FATHER'
    assert json.loads(json.dumps(draft.to_dict())) == sample
    assert StoryDraft.from_dict(sample).content_sha256 == draft.content_sha256
    with pytest.raises(ContractError):
        decode_story_response(raw)
    with pytest.raises(ContractError):
        decode_story_response(raw, creative_mode='ADULTHOOD')


@pytest.mark.parametrize('mode', ['CHILDHOOD', 'ADULTHOOD', 'DUAL_TIMELINE', 'AUTO'])
def test_mock_exercises_same_contract(mode):
    draft = decode_story_response(json.dumps(mock_draft('Mây', mode)), creative_mode=mode)
    assert draft.panels[1].dialogue[1].speaker == 'MOTHER'
    assert len(draft.panels) == 5 and draft.status == 'DRAFT_UNAPPROVED'


@pytest.mark.parametrize('bad', [
    {'age': 25}, {'age': 8.0}, {'sequence': True}, {'characters': ['MAY']},
    {'characters': ['MAY', 'FATHER', 'FATHER']}, {'characters': ['MAY', 'FRIEND']},
    {'timeline': 'ADULTHOOD'}, {'image_prompt': 'not yet'}, {'dialogue': None},
    {'dialogue': [{'speaker': 'FATHER', 'text': ''}]}, {'narration': 1},
])
def test_scene_rejected(sample, bad):
    sample['panels'][0].update(bad)
    with pytest.raises(ContractError):
        StoryDraft.from_dict(sample)


def test_count_and_status(sample):
    with pytest.raises(ContractError):
        StoryDraft.from_dict(dict(sample, status='APPROVED'))
    with pytest.raises(ContractError):
        StoryDraft.from_dict(dict(sample, panels=sample['panels'][:4]))


def test_blind_comparison_and_scoring(sample):
    briefs = json.loads((FIXTURES / 'benchmark_briefs.json').read_text(encoding='utf-8'))
    pair, answer = blind_pair(sample, dict(sample, title='Bản mới'), seed=36)
    assert pair['AB'[answer]]['title'] == 'Bản mới'
    assert 'schema_version' not in json.dumps(pair)
    rows = [{'id': b['id'], 'vote': 'new' if i < 7 else 'tie', 'first_pass': i < 8, 'canon_conflict': False}
            for i, b in enumerate(briefs)]
    assert metrics(rows)['meets_story_targets']
    rows[0]['canon_conflict'] = True
    assert not metrics(rows)['meets_story_targets']


@pytest.fixture
def synthetic_study():
    """Only the experiment mechanics are under test, never story quality."""
    briefs = json.loads((FIXTURES / 'benchmark_v22.json').read_text(encoding='utf-8'))

    def batch(label):
        drafts = {}
        for b in briefs:
            draft = mock_draft(b['theme'] or 'Thử tự chọn', b['mode'])
            draft['title'] = label + b['id']
            for p in draft['panels']:
                p['action'] = f"Kiểm thử {draft['title']} cảnh {p['sequence']}"
            drafts[b['id']] = draft
        return drafts

    return briefs, batch('Trái'), batch('Phải')


def test_v22_study_is_blind_balanced_and_not_pooled(synthetic_study):
    briefs, baseline, candidate = synthetic_study
    old = json.loads((FIXTURES / 'benchmark_briefs.json').read_text(encoding='utf-8'))
    assert {b['theme'] for b in briefs}.isdisjoint(b['theme'] for b in old)
    pages, answers = blind_study(briefs, baseline, candidate, seed=19)
    assert len(pages) == 20
    assert (pages, answers) == blind_study(briefs, baseline, candidate, seed=19)
    assert list(pages) != list(blind_study(briefs, baseline, candidate, seed=85)[0])
    votes, audit = {}, {}
    for group in BASELINES:
        ids = [ident for ident, entry in answers.items() if entry['baseline'] == group]
        assert len(ids) == 10
        assert sum(answers[i]['candidate'] == 'A' for i in ids) == 5
        for n, ident in enumerate(ids):
            page = pages[ident]
            assert set(page) == {'theme', 'mode', 'A', 'B'}
            side = answers[ident]['candidate']
            assert page[side]['title'] == candidate[ident]['title']
            assert len(page[side]['scenes']) == 5
            votes[ident] = side if n < 7 else 'tie'
            audit[ident] = {'first_pass': n < 8, 'canon_conflict': False}
    assert study_metrics(answers, votes, audit)['meets_story_targets']
    audit['Q01']['canon_conflict'] = True
    results = study_metrics(answers, votes, audit)
    assert results['groups']['chatgpt']['meets_story_targets']
    assert not results['meets_story_targets']
    audit['Q01']['canon_conflict'] = False
    votes['Q01'] = 'tie'
    assert not study_metrics(answers, votes, audit)['meets_story_targets']
    with pytest.raises(ValueError):
        study_metrics(answers, dict(votes, Q02='new'), audit)
    del audit['Q02']
    with pytest.raises(ValueError):
        study_metrics(answers, votes, audit)


def test_v22_study_excludes_controls_duplicates_and_known_mocks(synthetic_study):
    briefs, baseline, candidate = synthetic_study
    repeated = unicodedata.normalize('NFD', briefs[1]['theme'].upper().replace(' ', '  '))
    for invalid in (briefs[:-1], [dict(briefs[0], control=True), *briefs[1:]],
                    [dict(briefs[0], theme=' \t'), *briefs[1:]],
                    [dict(briefs[0], theme=repeated), *briefs[1:]]):
        with pytest.raises(ValueError):
            blind_study(invalid, baseline, candidate, seed=9)
    renamed = mock_package('Test', 'CHILDHOOD', edit=True)['story']
    renamed['title'] = 'Đề mới'
    duplicate = deepcopy(baseline['Q01'])
    duplicate['panels'][0]['action'] = duplicate['panels'][0]['action'].upper().replace(' ', '  ')
    for invalid_draft in (mock_draft('Test', 'CHILDHOOD'), renamed, baseline['Q01'], duplicate):
        with pytest.raises(ValueError):
            blind_study(briefs, baseline, dict(candidate, Q01=invalid_draft), seed=9)
