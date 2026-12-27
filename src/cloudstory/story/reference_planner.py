"""Explicit, ordered continuity loans. Panel numbers are not ages or file paths."""
from hashlib import sha256

from .contracts import ContractError
from .series_pack import MASTER_SHA, read_asset


def validate_references(refs, sequence, assets):
    if not isinstance(refs, list) or not 1 <= len(refs) <= 4:
        raise ContractError('Expected the master and at most three additional references')
    allowed = {'MASTER', *assets, *(f'P{n}' for n in range(1, sequence))}
    seen = set()
    for index, ref in enumerate(refs):
        if (not isinstance(ref, dict) or set(ref) != {'id', 'use', 'exclude'}
                or not all(isinstance(v, str) and 0 < len(v.strip()) <= len(v) <= 220 for v in ref.values())
                or ref['id'] not in allowed or ref['id'] in seen
                or (index == 0) != (ref['id'] == 'MASTER')):
            raise ContractError('Reference must be unique, available, ordered and purpose-bound')
        seen.add(ref['id'])


def resolve_references(frame, pack, root, master, prior):
    """The caller supplies only QC-accepted, hash-verified preceding panels."""
    validate_references(frame['references'], frame['sequence'], pack['assets'])
    if sha256(master).hexdigest() != MASTER_SHA:
        raise ValueError('Unexpected character reference')
    images, roles = [], []
    for ref in frame['references']:
        ident = ref['id']
        if ident == 'MASTER':
            raw = master
        elif ident.startswith('P'):
            raw = prior(int(ident[1:]))
        else:
            raw = read_asset(root, pack['assets'][ident])
        if not raw.startswith(b'\x89PNG\r\n\x1a\n'):
            raise ValueError('Expected standalone PNG reference')
        images.append(raw)
        roles.append({**ref, 'sha256': sha256(raw).hexdigest()})
    return images, roles
