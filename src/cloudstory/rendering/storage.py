"""Local immutable content-addressed artifacts, independent of DB commit success."""
import hashlib
import json
import os
from pathlib import Path
from uuid import UUID


def sha256(raw):
    return hashlib.sha256(raw).hexdigest()


class Storage:
    def __init__(self, root):
        self.root = Path(root).resolve()

    def put(self, eid, name, raw):
        eid = str(UUID(str(eid)))
        if name not in {'story', 'reference', 'anchor', 'panel_02', 'panel_03', 'panel_04', 'panel_05',
                        'render_01', 'render_02', 'render_03', 'render_04', 'render_05', 'bundle',
                        'story_qc', 'anchor_qc', 'panel_02_qc', 'panel_03_qc', 'panel_04_qc', 'panel_05_qc', 'final_qc',
                        'ideas', 'embedding', 'idea_qc', 'novelty_qc', 'story_revision', 'story_revision_qc',
                        'image_revision', 'image_revision_qc', 'reader_pdf'}:
            raise ValueError('Invalid artifact name')
        digest = sha256(raw)
        folder = self.root / eid
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f'{name}-{digest}'
        try:
            with path.open('xb') as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
        except FileExistsError:
            if path.read_bytes() != raw:
                raise ValueError('Immutable artifact mismatch')
        return {'name': name, 'sha256': digest, 'size': len(raw)}

    def read(self, eid, artifact):
        eid = str(UUID(str(eid)))
        name, checksum = artifact['name'], artifact['sha256']
        if not name.replace('_', '').isalnum() or len(checksum) != 64 or any(c not in '0123456789abcdef' for c in checksum):
            raise ValueError('Invalid artifact reference')
        raw = (self.root / eid / f'{name}-{checksum}').read_bytes()
        if sha256(raw) != checksum:
            raise ValueError('Artifact checksum mismatch')
        return raw

    def receipt(self, eid, name, data):
        # A received response is preserved before touching the database again.
        folder = self.root / str(UUID(str(eid)))
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f'{name}-receipt.json'
        with path.open('x', encoding='utf-8') as stream:
            json.dump(data, stream, ensure_ascii=False, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())

    def attempt_receipt(self, eid, fence):
        path = self.root / str(UUID(str(eid))) / f'{UUID(str(fence))}-receipt.json'
        raw = path.read_bytes()
        data = json.loads(raw)
        if not isinstance(data, dict) or data.get('fence') != str(fence):
            raise ValueError('Attempt receipt mismatch')
        blob = data['blob']
        if len(self.read(eid, blob)) != blob['size']:
            raise ValueError('Receipt size mismatch')
        return data, sha256(raw)
