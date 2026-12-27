"""One frozen creative brief, independent of provider and presentation."""
import hashlib
import json
from pathlib import Path
from typing import get_args

from .creative_prompts import DIRECTOR, DIRECTOR_VERSION, FORMAT, VERSION, WRITER
from .series_pack import DOCUMENTS, PACK, PLAN_VERSION, WRITER_VERSION
from .story_v2 import Mode

SOURCES = {'Cot_truyen.md': '4ed1d45e655813f936090a171ff6c83fb1d3614b27c9f392c2ee5679ecec8824',
           'story_style.md': '92fdd4f0bfa4eef203e7cf84f59fdfde16793c2ed240b3d4763cfc6022ef2e85'}


def load_sources(root):
    result = {}
    for name, expected in SOURCES.items():
        raw = (Path(root) / name).read_bytes()
        if hashlib.sha256(raw).hexdigest() != expected:
            raise ValueError('Canon source changed; approval required')
        result[name] = {'sha256': expected, 'text': raw.decode('utf-8')}
    return result


def creative_scope(mode):
    if mode not in get_args(Mode):
        raise ValueError('Unknown creative mode')
    return {'scope': 'may-family/v2', 'timeline_mode': mode, 'writer': VERSION,
            'approval': 'manual', 'art_direction': 'storyboard/v2'}


def mode_for(snapshot):
    if snapshot.get('scope') != 'may-family/v2':
        return None
    mode = snapshot.get('timeline_mode')
    scope = creative_scope(mode)
    if snapshot.get('writer') == DIRECTOR_VERSION:
        scope.update(writer=DIRECTOR_VERSION, approval='auto_until_final')
    elif snapshot.get('writer') == WRITER_VERSION:
        scope.update(writer=WRITER_VERSION, approval='auto_until_final',
                     art_direction=PLAN_VERSION, series_pack=PACK)
    if any(snapshot.get(k) != v for k, v in scope.items()):
        raise ValueError('Unknown creative snapshot version or approval policy')
    return mode


def build_context(context, theme):
    snapshot = context['snapshot']
    mode = mode_for(snapshot)
    if mode is None:
        raise ValueError('Explicit creative scope required')
    sources = context['sources']
    canon = '\n\n'.join(f'=== {name} ===\n{sources[name]["text"]}' for name in SOURCES)
    history = snapshot.get('history', [])
    brief = {
        'chủ_đề': theme.strip() or 'Tự chọn một tình huống mới cho Mây',
        'phạm_vi': mode, 'chưa_xác_lập': snapshot.get('unresolved', []),
        'tập_đã_duyệt_chỉ_để_đối_chiếu': [
            {k: h[k] for k in ('title', 'summary')} for h in history
            if h['stage'] in ('STORY_APPROVED', 'COMPLETE')][:12],
        'tên_nháp_chỉ_để_tránh_lặp': [h['title'] for h in history if h['stage'] == 'DRAFT'][:12],
    }
    writer = snapshot.get('writer')
    if writer in (DIRECTOR_VERSION, WRITER_VERSION):
        brief['cấu_trúc_đã_dùng_chỉ_để_tránh_lặp'] = snapshot.get('patterns', [])
    if writer == WRITER_VERSION:
        from .creative_prompts import DIRECTED_WRITER, PACKAGE_FORMAT
        pack = sources['series']
        if pack['version'] != PACK:
            raise ValueError('Mismatched series pack')
        docs = '\n\n'.join(pack['documents'][name] for name in DOCUMENTS)
        brief['sổ_liên_tục'] = snapshot['series_memory']
        brief['mẫu_được_phép'] = [
            {k: asset[k] for k in ('id', 'subject', 'usage', 'exclude')}
            for asset in pack['assets'].values()]
        return (canon + '\n\n' + docs + '\n\n' + DIRECTED_WRITER,
                'AUTO: tự chọn cách kể phù hợp nhất.\n' + json.dumps(brief, ensure_ascii=False)
                + '\n' + PACKAGE_FORMAT)
    return (canon + '\n\n' + WRITER,
            'Sáng tác một tập độc lập. AUTO: tự chọn cách kể phù hợp nhất.\n'
            + json.dumps(brief, ensure_ascii=False) + '\n' + FORMAT + ('\n' + DIRECTOR if writer == DIRECTOR_VERSION else ''))
