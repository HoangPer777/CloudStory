import base64
import io
import json
from pathlib import Path
from unittest.mock import patch

from PIL import Image
from cloudstory.evaluation.live_qc import CREATIVE_VERSION, validate_qc
from cloudstory.evaluation.story_quality import VISUAL
from cloudstory.providers.openrouter import OpenRouterClient
from cloudstory.rendering.renderer import render
from cloudstory.story.continuity import reference_order
from cloudstory.story.storyboard import storyboard
from cloudstory.story.story_writer import mock_draft


def png():
    stream = io.BytesIO()
    Image.new('RGB', (128, 192), 'white').save(stream, 'PNG')
    return stream.getvalue()


def test_only_related_same_age_anchors():
    board = storyboard(mock_draft('Test', 'DUAL_TIMELINE'))
    assert [reference_order(p['continuity']) for p in board] == [[], [1], [], [3], [4, 3]]


def test_provider_orders_master_first_and_sends_once(tmp_path):
    master = tmp_path / 'sheet.png'
    master.write_bytes(png())
    raw = png()
    result = {'data': [{'media_type': 'image/png', 'b64_json': base64.b64encode(raw).decode()}]}
    client = OpenRouterClient(api_key='test-only')
    with patch.object(client, '_post_json', return_value=result) as call:
        assert client.generate_panel('test', master, anchors=[raw, raw]).content == raw
        payload = call.call_args.args[1]
        assert len(payload['input_references']) == 3
        assert payload['n'] == 1 and payload['aspect_ratio'] == '2:3' and call.call_count == 1


def test_silence_preserves_pixels_and_qc_rejects_invented_text():
    raw = png()
    for bubbles in (False, True):
        output, meta = render(raw, [], None, creative=True, dialogue_in_image=bubbles)
        assert output == raw and meta['text'] == ''
    report = dict(schema_version=CREATIVE_VERSION, stage='panel', sequence=4,
                  scores=dict(VISUAL), evidence=[dict(sequence=4, note='Không thoại')], defects=[],
                  hard_fail=False, uncertain=False, transcriptions=[dict(sequence=4, text='')])
    for text, passed in [('', True), ('Thêm chữ', False)]:
        report['transcriptions'][0]['text'] = text
        assert validate_qc(json.dumps(report), 'panel', 4, creative=True, expected_dialogue={4: ''})[1] == passed


def test_caption_band_labels_speakers_without_altering_dialogue():
    lines = mock_draft('Test', 'AUTO')['panels'][0]['dialogue']
    _, metadata = render(png(), lines, Path('assets/fonts/NotoSans.ttf'), creative=True)
    assert metadata['text'] == 'Mây: Mẹ ơi!\nMẹ: Ơi!'
    assert metadata['dialogue'] == lines
