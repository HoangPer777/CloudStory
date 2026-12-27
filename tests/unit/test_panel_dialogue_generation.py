import io
import unittest
from pathlib import Path

from PIL import Image

from cloudstory.rendering.renderer import render, png_image
from cloudstory.story.prompts import build_panel_image_prompt


class PanelDialogueGenerationTests(unittest.TestCase):
    def setUp(self):
        stream = io.BytesIO()
        Image.new('RGB', (512, 768), '#EEDFC8').save(stream, format='PNG')
        self.png = stream.getvalue()
        self.panel = {
            'setting': 'Sân nhà', 'action': 'Mây nhìn vũng nước', 'emotion': 'Ngạc nhiên',
            'camera': 'Góc trung cảnh', 'image_prompt': 'Ánh nắng cuối chiều',
            'dialogue': [{'speaker': 'may', 'text': 'Ủa, mây cũng xuống chơi hả?'}],
        }

    def test_prompt_contains_exact_approved_dialogue_only_in_opt_in_mode(self):
        ordinary = build_panel_image_prompt('Một ngày mây', self.panel)
        with_dialogue = build_panel_image_prompt('Một ngày mây', self.panel, dialogue_in_image=True)

        self.assertIn('dialogue is rendered separately', ordinary)
        self.assertNotIn('Ủa, mây cũng xuống chơi hả?', ordinary)
        self.assertIn('Ủa, mây cũng xuống chơi hả?', with_dialogue)
        self.assertIn('preserve every accent and punctuation', with_dialogue)
        self.assertNotIn('dialogue is rendered separately', with_dialogue)

    def test_dialogue_mode_requires_dialogue(self):
        silent = {**self.panel, 'dialogue': []}
        with self.assertRaises(ValueError):
            build_panel_image_prompt('Một ngày mây', silent, dialogue_in_image=True)

    def test_legacy_no_text_scene_data_cannot_override_model_bubbles_policy(self):
        panel = {**self.panel, 'image_prompt': 'Giữ ánh nắng ấm. Không chữ, không bong bóng thoại.'}
        prompt = build_panel_image_prompt('Một ngày mây', panel, dialogue_in_image=True)
        self.assertGreater(prompt.index('FINAL LETTERING POLICY'), prompt.index('Không chữ'))
        self.assertIn('Those directions are superseded', prompt)
        self.assertIn(panel['dialogue'][0]['text'], prompt)

    def test_renderer_preserves_model_text_without_adding_caption_band(self):
        dialogue = self.panel['dialogue']
        output, metadata = render(self.png, dialogue, Path('assets/fonts/NotoSans.ttf'),
                                  dialogue_in_image=True)

        self.assertEqual(output, self.png)
        self.assertEqual(png_image(output).size, (512, 768))
        self.assertEqual(metadata['renderer_version'], 'image-dialogue/v1')
        self.assertEqual(metadata['text'], dialogue[0]['text'])


if __name__ == '__main__':
    unittest.main()
