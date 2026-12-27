"""Local, version-pinned writing sources. The archive inventory is not an upload grant."""
import hashlib
import json
import re
from pathlib import Path

PACK = 'may-family/v1'
PIPELINE = '2.2'
WRITER_VERSION = 'may-writer/v2.2'
PLAN_VERSION = 'may-direction/v1'
SERIES = 'may-family-auto-v22-mock'
MASTER_SHA = '53706314f591042017037e7848d688f58400ae7a67294c06f3d90de0b7354853'
DOCUMENTS = {
    'family': '9075bcfea028297f9ef5f3efbd4b59c928e5e1671e24ebcdf6158310efc2e25e',
    'world': 'c2793144cee21bb7b2e9146ce6be4021b34f4eb34aa8496f52a923ecf2b67cbc',
    'direction': '85c9d850fec45586f0b706d07eb94328e5bfbe258aaed69c55f35dc1a60fedd3',
    'continuity-seed': '101c3cf96536a1a2935f869ac027370e136f8fc5e1dd51a4b658a1870149b308',
}
MANIFEST_SHA = '3cfc6524dc1bdc3afffa7a6a319cac3ff7d0f6cd54671d14ecfac7692067bd57'


def _pinned(path, expected):
    # Normalize only checkout line endings; image digests always cover the raw bytes.
    text = path.read_text(encoding='utf-8')
    if hashlib.sha256(text.encode()).hexdigest() != expected:
        raise ValueError('Series source changed; pin a new approved version')
    return text


def asset_root(root):
    root = Path(root)
    mounted = root / 'may-family'
    return mounted if mounted.is_dir() else root.parent / 'assets/references/may-family/v1'


def approved_assets(manifest):
    result = {}
    for asset in manifest['assets']:
        if asset['approval'] == 'PENDING':
            continue
        if (asset['approval'] != 'APPROVED' or asset['id'] in result
                or not re.fullmatch(r'A0[1-8]', asset['id'])
                or not re.fullmatch(r'[a-zA-Z0-9_]+\.png', asset['file'])
                or not re.fullmatch(r'[a-f0-9]{64}', asset['sha256'] or '')
                or not {'use', 'edit', 'provider'} <= set(asset['rights'])):
            raise ValueError('Unverified family asset')
        result[asset['id']] = asset
    return result


def read_asset(root, asset):
    base = asset_root(root).resolve()
    path = (base / asset['file']).resolve()
    if path.parent != base:
        raise ValueError('Invalid family reference path')
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != asset['sha256'] or not raw.startswith(b'\x89PNG\r\n\x1a\n'):
        raise ValueError('Family reference bytes changed')
    return raw


def load_pack(root):
    folder = Path(root) / 'prompts/may/v1'
    docs = {key: _pinned(folder / (key + '.md'), sha) for key, sha in DOCUMENTS.items()}
    manifest = json.loads(_pinned(asset_root(root) / 'manifest.json', MANIFEST_SHA))
    if manifest['version'] != PACK or manifest['master']['sha256'] != MASTER_SHA:
        raise ValueError('Unexpected series master')
    assets = approved_assets(manifest)
    for asset in assets.values():
        read_asset(root, asset)
    # Freeze only usable IDs. Pending filenames and rights must not reach a provider.
    return {'version': PACK, 'documents': docs, 'manifest_sha256': MANIFEST_SHA, 'assets': assets}


def visual_lock(pack, document, key):
    """Select a single visual description, never the other age or the entire bible."""
    section = pack['documents'][document].partition('## ' + key + '\n')[2].split('\n## ', 1)[0]
    value = section.partition('\nVisual: ')[2].strip()
    if not value:
        raise ValueError('Missing age or place lock')
    return value
