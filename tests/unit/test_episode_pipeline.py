import io
import tempfile
import unittest
import uuid
import zipfile
from pathlib import Path
from PIL import Image
from cloudstory.rendering.renderer import render, layout, png_image
from cloudstory.rendering.storage import Storage, sha256
from cloudstory.persistence.repository import digest, theme_key
from cloudstory.rendering.exporter import bundle


def fixture_png():
    stream = io.BytesIO()
    Image.new('RGB', (512, 768), 'white').save(stream, format='PNG')
    return stream.getvalue()


class PipelineUnitTests(unittest.TestCase):
    font = '/app/fonts/NotoSans.ttf'

    def test_theme_normalization(self):
        self.assertEqual(theme_key(' MÂY — vui!! '), theme_key('mây vui'))
        self.assertEqual(theme_key('Ma\u0302y'), theme_key('Mây'))

    def test_vietnamese_render_preserves_dialogue_and_ratio(self):
        dialogue = [{'speaker': 'may', 'text': 'Mây ơi, đừng vội! Ấm áp quá…'}]
        output, metadata = render(fixture_png(), dialogue, self.font)
        image = png_image(output)
        self.assertEqual(image.size, (1024,1536))
        self.assertEqual(metadata['dialogue'], dialogue)
        self.assertEqual(metadata['text'], dialogue[0]['text'])
        self.assertEqual(len(metadata['font_sha256']),64)

    def test_overflow_rejected_not_truncated(self):
        with self.assertRaises(ValueError):
            layout('Chữ dài quá ' * 200, self.font)

    def test_non_png_and_wrong_ratio_rejected(self):
        with self.assertRaises(Exception):
            png_image(b'invalid')
        stream=io.BytesIO()
        Image.new('RGB',(20,20)).save(stream,format='PNG')
        with self.assertRaises(ValueError):
            png_image(stream.getvalue())

    def test_storage_checksum_and_no_path_traversal(self):
        with tempfile.TemporaryDirectory() as tmp:
            store=Storage(tmp); eid=str(uuid.uuid4())
            ref=store.put(eid,'anchor',fixture_png())
            self.assertEqual(store.read(eid,ref),fixture_png())
            with self.assertRaises(ValueError):
                store.put(eid,'../bad',b'x')
            path=Path(tmp)/eid/f"anchor-{ref['sha256']}"
            path.write_bytes(b'corrupt')
            with self.assertRaises(ValueError):
                store.read(eid,ref)

    def test_bundle_approval_order_and_checksums(self):
        raw=fixture_png()
        manifest={'panels':[{'rendered':{'sha256':sha256(raw)}} for _ in range(5)],
                  'story':{'title':'Mây'}, 'usage':{'reported_cost_usd':0}, 'caption':'Mây ơi'}
        with self.assertRaises(ValueError):
            bundle(manifest,[raw]*5,b'OFL','0'*64)
        output=bundle(manifest,[raw]*5,b'OFL',digest(manifest))
        with zipfile.ZipFile(io.BytesIO(output)) as archive:
            self.assertEqual(sha256(archive.read('manifest.json')),digest(manifest))
            self.assertEqual(archive.namelist()[:5],[f'panel_{i:02d}.png' for i in range(1,6)])
            self.assertEqual(archive.read('caption.txt').decode(),'Mây ơi')
        with self.assertRaises(ValueError):
            bundle(manifest,[b'changed']*5,b'OFL',digest(manifest))
