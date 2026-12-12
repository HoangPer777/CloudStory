"""Only hash-verified, explicitly final-approved assets may be bundled."""
import io
import json
import zipfile
from cloudstory.rendering.storage import sha256


def bundle(manifest, images, license_text, approved_hash):
    canonical = json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()
    if sha256(canonical) != approved_hash or len(images) != 5:
        raise ValueError('Final manifest approval mismatch')
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
        def add(name, raw):
            info = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, raw)
        for i, raw in enumerate(images, 1):
            if sha256(raw) != manifest['panels'][i-1]['rendered']['sha256']:
                raise ValueError('Export image checksum mismatch')
            add(f'panel_{i:02d}.png', raw)
        add('manifest.json', canonical)
        add('story.json', json.dumps(manifest['story'], ensure_ascii=False, indent=2).encode())
        add('usage.json', json.dumps(manifest['usage'], ensure_ascii=False, indent=2).encode())
        add('caption.txt', manifest['caption'].encode())
        add('font-OFL.txt', license_text)
    return stream.getvalue()
