"""Deterministic internal reader. No fonts, scripts, external links or lossy re-encoding."""
import io
import json
import zlib

from .renderer import png_image
from .storage import sha256


def read_reader_pdf(store, eid, artifacts):
    """Read the sealed copy only while its original QC records still match the projections."""
    from cloudstory.evaluation.auto_policy import PANELS, checksum, reader_evidence

    blob = reader_evidence(artifacts)
    for kind in ('story', *PANELS, 'final'):
        item = artifacts[kind + '_qc']
        qc = item['content']
        if (checksum(qc) != item['sha256'] or qc['passed'] is not True
                or qc['target_sha256'] != artifacts[kind]['sha256']
                or json.loads(store.read(eid, qc['blob'])) != qc['report']):
            raise ValueError('Reader QC source mismatch')
    return store.read(eid, blob)


def reader_pdf(panels, images):
    if len(images) != 5 or len(panels) != 5 or len({p['rendered']['sha256'] for p in panels}) != 5:
        raise ValueError('Exactly five rendered pages required')
    pdf = io.BytesIO()
    pdf.write(b'%PDF-1.4\n%\xe2\xe3\xcf\xd3\n')
    offsets = []

    def obj(data):
        offsets.append(pdf.tell())
        pdf.write(f'{len(offsets)} 0 obj\n'.encode() + data + b'\nendobj\n')

    def stream(header, data):
        obj(f'<< {header} /Length {len(data)} >>\nstream\n'.encode() + data + b'\nendstream')

    obj(b'<< /Type /Catalog /Pages 2 0 R >>')
    kids = ' '.join(f'{3 + 3 * i} 0 R' for i in range(5))
    obj(f'<< /Type /Pages /Count 5 /Kids [{kids}] >>'.encode())
    seen = set()
    for n, (panel, raw) in enumerate(zip(panels, images), 1):
        if panel['sequence'] != n or sha256(raw) != panel['rendered']['sha256']:
            raise ValueError('Reader page order or hash mismatch')
        image = png_image(raw)
        pixels = image.tobytes()
        fingerprint = sha256(pixels)
        if fingerprint in seen:
            raise ValueError('Duplicate reader pixels')
        seen.add(fingerprint)
        page = 3 * n
        obj((f'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 512 768] '
             f'/Resources << /XObject << /Panel {page + 1} 0 R >> >> '
             f'/Contents {page + 2} 0 R >>').encode())
        stream(f'/Type /XObject /Subtype /Image /Width {image.width} /Height {image.height} '
               '/BitsPerComponent 8 /ColorSpace /DeviceRGB /Filter /FlateDecode',
               zlib.compress(pixels))
        stream('', b'q 512 0 0 768 0 0 cm /Panel Do Q')
    start = pdf.tell()
    count = len(offsets) + 1
    pdf.write(f'xref\n0 {count}\n0000000000 65535 f \n'.encode())
    for offset in offsets:
        pdf.write(f'{offset:010d} 00000 n \n'.encode())
    pdf.write(f'trailer\n<< /Size {count} /Root 1 0 R >>\nstartxref\n{start}\n%%EOF\n'.encode())
    return pdf.getvalue()
