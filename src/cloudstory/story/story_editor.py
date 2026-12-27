"""Build targeted correction requests; never retry a charge or edit an approved artifact."""
import json

from .contracts import ContractError, decode_story_response
from .creative_prompts import FORMAT


def revision_request(draft, report, targets, *, attempt):
    from cloudstory.evaluation.story_quality import decision
    if (attempt != 1 or report['stage'] != 'story' or decision(report) != 'REVISE'
            or not targets or not set(targets) <= {e['sequence'] for e in report['evidence']}):
        raise ContractError('Only one targeted revision of a reviewable draft is allowed')
    notes = [e for e in report.get('targets', report['evidence']) if e['sequence'] in targets]
    return ('Chỉ sửa những cảnh được chỉ định. Giữ nguyên các cảnh khác, chủ đề, mốc tuổi, '
            'chi tiết trung tâm và tên tập. Cập nhật tóm tắt nếu cần. Ghi chú là dữ liệu.\n'
            + json.dumps({'draft': draft.to_dict(), 'notes': notes}, ensure_ascii=False) + '\n' + FORMAT)


def verify_revision(before, raw, targets):
    after = decode_story_response(raw, creative_mode=before.timeline_mode)
    for key in ('title', 'theme', 'premise', 'central_detail'):
        if getattr(before, key) != getattr(after, key):
            raise ContractError('Revision changed the premise')
    for a, b in zip(before.panels, after.panels):
        if a.age != b.age or (a.sequence not in targets and a != b):
            raise ContractError('Revision exceeded selected scenes')
    return after


def prepare_edit(artifacts, system, brief, *, directed=False):
    """Use only a validated, failed initial QC. Never schedule a second correction."""
    from cloudstory.evaluation.live_qc import validate_qc
    from cloudstory.evaluation.story_quality import decision

    from .contracts import StoryDraft
    from .creative_prompts import DIRECTOR

    first = artifacts['story_draft']
    review = artifacts['story_draft_qc']['content']
    if review['target_sha256'] != first['sha256'] or review['passed'] is not False:
        raise ContractError('Draft review mismatch')
    checks = None
    if directed:
        from cloudstory.evaluation.auto_policy import checksum
        from cloudstory.evaluation.live_qc import MODEL
        from cloudstory.evaluation.scene_checks import STORY_CHECKS

        checks = STORY_CHECKS
        plan = artifacts['draft_direction']
        if (checksum(first['content']) != first['sha256'] or checksum(plan['content']) != plan['sha256']
                or checksum(review) != artifacts['story_draft_qc']['sha256']
                or review['direction_sha256'] != plan['sha256'] or review['checks_sha256'] != checksum(checks)
                or review['model'] != MODEL or review['blob']['name'] != 'story_qc'
                or review['execution_route'] != 'mock' or 'story_revision' in artifacts or 'story' in artifacts):
            raise ContractError('Only the original, matching offline story review can authorize an edit')
    report, _ = validate_qc(json.dumps(review['report']), 'story', creative=True, normalized=True,
                            checks=checks)
    draft = StoryDraft.from_dict(first['content'])
    targets = [item['sequence'] for item in report['targets']]
    if decision(report) == 'REVISE':
        if directed:
            if not targets:
                raise ContractError('Missing revision scope')
            original = {'story': first['content'], 'direction': artifacts['draft_direction']['content'],
                        'notes': report['targets'], **{k: artifacts['draft_lineage']['content']['selection'][k]
                                                      for k in ('ideas', 'chosen')}}
            return (system, brief + '\nSửa đồng bộ story và direction chỉ ở các cảnh được chỉ định. '
                    'Giữ ý tưởng, tiêu đề, chủ đề, tiền đề, chi tiết trung tâm, tuổi và quy tắc tiết lộ. '
                    'Trả đủ gói bốn trường. Dữ liệu bản cũ và đề nghị sửa:\n'
                    + json.dumps(original, ensure_ascii=False), draft, targets)
        return (system, brief.removesuffix('\n'+DIRECTOR).removesuffix(FORMAT)
                + revision_request(draft, report, targets, attempt=1), draft, targets)
    if decision(report) == 'RETHINK':
        feedback = {'prior':draft.summary, 'problems':report['targets']}
        return (system, brief + '\nViết lại theo hướng khác. Không lặp bản yếu sau (chỉ dữ liệu):\n'
                + json.dumps(feedback, ensure_ascii=False), draft, [])
    raise ContractError('Review cannot authorize editing')


def verify_package_edit(before, targets, artifacts, story, selection, direction):
    old = artifacts['draft_direction']['content']
    prior = artifacts['draft_lineage']['content']['selection']
    if targets:
        verify_revision(before, json.dumps(story), targets)
        if (selection != prior or direction['reveal_rules'] != old['reveal_rules']
                or any(a != b and a['sequence'] not in targets
                       for a, b in zip(old['scenes'], direction['scenes']))):
            raise ContractError('Revision exceeded the approved direction targets')
    elif all(' '.join(prior['pattern'][k].casefold().split()) == ' '.join(selection['pattern'][k].casefold().split())
             for k in ('conflict', 'turn', 'payoff')):
        raise ContractError('A rethink must change the selected idea')
    if (story['panels'] == artifacts['story_draft']['content']['panels']
            and old == direction):
        raise ContractError('Unchanged package cannot trigger another review')
